"""Read a newly published, matching RGB/depth pair without moving the robot.

The gateway's clock is recorded for auditing, never compared with this host's
clock. A capture requires a sequence newer than the initial camera status.
"""

from datetime import datetime, timezone
import math
import re
import time

import requests


class CameraError(RuntimeError):
    """The camera could not supply a usable observation."""


class TransientCameraError(CameraError):
    """A temporary read failure; a later capture must obtain a new valid pair."""


# Keep imports by older adapters working while exposing the retryable contract.
_TransientCameraError = TransientCameraError


class NoNewCameraFrame(_TransientCameraError):
    """A connected camera kept returning the same valid pair until timeout."""


def _integer(value, name, *, positive=False):
    if isinstance(value, bool) or not (
        isinstance(value, int)
        or isinstance(value, str) and re.fullmatch(r"[0-9]+", value)
    ):
        raise CameraError(f"Invalid {name}: expected a non-negative integer")
    number = int(value)
    if number < 0 or positive and number == 0:
        raise CameraError(f"Invalid {name}: expected {'a positive' if positive else 'a non-negative'} integer")
    return number


class CameraClient:
    def __init__(self, api, headers, session=None, *, max_dimensions=None):
        self.max_dimensions = max_dimensions
        self.api = api.rstrip("/")
        self.headers = {key: value for key, value in headers.items() if key.lower() != "connection"}
        # Each request owns its response. Do not retain an idle server socket
        # after a read, including when a disconnected owner abandons a stream.
        self.headers["Connection"] = "close"
        # Injection keeps tests offline; construction never makes a request.
        self.session = requests if session is None else session

    def get(self, path, stream=False, timeout_s=15):
        """Return a response owned by the caller; errors are always CameraError."""
        response = None
        try:
            response = self.session.get(
                self.api + path,
                headers=self.headers,
                stream=stream,
                timeout=timeout_s,
            )
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            status = response.status_code if response is not None else None
            if response is not None:
                response.close()
            detail = f"HTTP {status}" if status is not None else type(error).__name__
            message = f"Camera gateway request {path} failed ({detail})"
            if status is None or status in (408, 429) or status >= 500:
                raise _TransientCameraError(message) from error
            raise CameraError(message) from error

    def intrinsics(self):
        response = self.get("/camera/intrinsics")
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("expected an object")
            for name in ("fx", "fy", "cx", "cy"):
                value = data.get(name)
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ValueError(f"invalid {name}")
                if name in ("fx", "fy") and value <= 0:
                    raise ValueError(f"invalid {name}")
            return data
        except (ValueError, TypeError) as error:
            raise CameraError(f"Invalid camera intrinsics: {error}") from error
        finally:
            response.close()

    @staticmethod
    def _remaining(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _TransientCameraError("Camera capture deadline expired")
        return remaining

    def _get_before(self, path, deadline, *, stream=False):
        # A short per-read timeout also bounds a stalled streamed payload. The
        # deadline is checked between chunks; a blocked socket can overrun it by
        # at most its current read timeout (up to two seconds).
        return self.get(path, stream=stream, timeout_s=min(2.0, self._remaining(deadline)))

    def _status_sequence(self, deadline):
        response = self._get_before("/camera/status", deadline)
        try:
            try:
                status = response.json()
            except (ValueError, TypeError) as error:
                raise CameraError("Camera status is not valid JSON") from error
            if not isinstance(status, dict) or status.get("connected") is not True:
                raise CameraError("Gateway camera is not connected")
            return _integer(status.get("sequence"), "camera status sequence")
        finally:
            response.close()

    @staticmethod
    def _frame_headers(response, expected_format):
        headers = response.headers
        sequence = _integer(headers.get("X-Frame-Sequence"), "frame sequence")
        width = _integer(headers.get("X-Frame-Width"), "frame width", positive=True)
        height = _integer(headers.get("X-Frame-Height"), "frame height", positive=True)
        if width * height > 8_400_000:
            raise CameraError("Camera frame exceeds the supported 8.4 megapixel limit")
        if headers.get("X-Pixel-Format") != expected_format:
            raise CameraError(f"Unsupported camera format; expected {expected_format}")
        timestamp = headers.get("X-Frame-Timestamp")
        if not isinstance(timestamp, str) or not timestamp.strip():
            raise CameraError("Missing camera frame timestamp")
        return sequence, width, height, timestamp

    def _payload(self, response, expected_bytes, deadline):
        payload = bytearray()
        try:
            for chunk in response.iter_content(chunk_size=65536):
                self._remaining(deadline)
                if chunk:
                    payload.extend(chunk)
                    if len(payload) > expected_bytes:
                        raise CameraError("Camera payload is larger than its declared dimensions")
        except requests.RequestException as error:
            raise _TransientCameraError("Camera payload download failed") from error
        self._remaining(deadline)
        if len(payload) != expected_bytes:
            raise CameraError(
                f"Camera payload has {len(payload)} bytes; expected {expected_bytes}"
            )
        return payload

    def capture_raw(self, timeout_s=10, *, fresh=True, after_sequence=None):
        """Return ``(bgr_image, uint16_depth_mm, metadata)`` for one new frame.

        Both streamed GETs are opened before either body is downloaded. This
        avoids downloading a large RGB image before requesting its depth peer.
        ``observation_started_monotonic`` includes network and inference age;
        ``received_monotonic`` marks completion of reception and decoding.
        ``observed_at`` is this host's UTC time at the start of the capture.
        The age starts before the baseline read, so retries never make an old
        observation appear younger. A caller extending a fresh burst can supply
        its last sequence to accept a newer frame already published during work.
        """
        return self._capture_channels(timeout_s, fresh=fresh, include_rgb=True, after_sequence=after_sequence)

    def capture_depth_raw(self, timeout_s=10, *, after_sequence=None):
        """Read one fresh RAW16 depth frame without downloading its RGB image."""
        _, depth, frame = self._capture_channels(timeout_s, fresh=True, include_rgb=False, after_sequence=after_sequence)
        return depth, frame

    def _capture_channels(self, timeout_s, *, fresh, include_rgb, after_sequence):
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise CameraError("Capture timeout must be a positive, finite number")
        observation_started = time.monotonic()
        observed_at = datetime.now(timezone.utc).isoformat()
        deadline = observation_started + timeout_s
        if after_sequence is not None and (not fresh or type(after_sequence) is not int or after_sequence < 0):
            raise CameraError("A previous sequence must be a non-negative integer for a fresh capture")
        baseline = after_sequence
        channels = "matching RGB + depth pair" if include_rgb else "depth frame"
        last_error = CameraError(f"No newer {channels} was available")

        while time.monotonic() < deadline:
            rgb_response = depth_response = None
            try:
                if fresh:
                    if baseline is None:
                        baseline = self._status_sequence(deadline)
                    # Wait on the small status response instead of repeatedly
                    # asking the gateway to send two large, stale images that
                    # would be discarded after inspecting only their headers.
                    # Recheck after a pair race too; the original baseline and
                    # deadline still govern the entire observation.
                    if self._status_sequence(deadline) <= baseline:
                        raise NoNewCameraFrame("Camera has not published a newer frame (possibly frozen)")

                if include_rgb:
                    rgb_response = self._get_before("/camera/rgb", deadline, stream=True)
                depth_response = self._get_before("/camera/depth", deadline, stream=True)
                sequence, width, height, timestamp = self._frame_headers(depth_response, "RAW16")
                if self.max_dimensions is not None and (width > self.max_dimensions[0] or height > self.max_dimensions[1]):
                    raise CameraError("Camera frame exceeds this runtime's configured dimension limit")
                rgb_bytes = None
                if include_rgb:
                    rgb_sequence, rgb_width, rgb_height, rgb_timestamp = self._frame_headers(rgb_response, "BGR888p")
                    if rgb_sequence != sequence:
                        raise _TransientCameraError("RGB and depth frame sequences did not match")
                    if (rgb_width, rgb_height) != (width, height):
                        raise CameraError("RGB and aligned depth dimensions do not match")
                    if rgb_timestamp != timestamp:
                        raise CameraError("Matching RGB and depth have different timestamps")
                if fresh and sequence <= baseline:
                    raise NoNewCameraFrame("Camera has not published a newer frame (possibly frozen)")
                if include_rgb:
                    rgb_bytes = self._payload(rgb_response, width * height * 3, deadline)
                depth_bytes = self._payload(depth_response, width * height * 2, deadline)
                self._remaining(deadline)
                return rgb_bytes, depth_bytes, {
                    "width": width, "height": height,
                    "sequence": sequence,
                    "timestamp": timestamp,
                    "observed_at": observed_at,
                    "received_monotonic": time.monotonic(),
                    "observation_started_monotonic": observation_started,
                }
            except _TransientCameraError as error:
                last_error = error
            finally:
                for response in (rgb_response, depth_response):
                    if response is not None:
                        response.close()

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.05, remaining))

        error_type = NoNewCameraFrame if isinstance(last_error, NoNewCameraFrame) else TransientCameraError
        raise error_type(f"Could not capture a fresh {channels}: {last_error}") from last_error

    def capture_latest_raw(self, timeout_s=10):
        """V4 scan entry point: use the latest matched pair without a baseline wait."""
        return self.capture_raw(timeout_s=timeout_s, fresh=False)

    def capture(self, timeout_s=10, *, fresh=True):
        """Legacy NumPy adapter; raw clients never import the array runtime."""
        import numpy as np
        rgb_bytes, depth_bytes, frame = self.capture_raw(timeout_s, fresh=fresh)
        width, height = frame.pop("width"), frame.pop("height")
        rgb = np.frombuffer(rgb_bytes, dtype=np.uint8).reshape(3, height, width).transpose(1, 2, 0).copy()
        depth = np.frombuffer(depth_bytes, dtype="<u2").reshape(height, width).astype(np.uint16, copy=True)
        return rgb, depth, frame

    def capture_latest(self, timeout_s=10):
        return self.capture(timeout_s=timeout_s, fresh=False)
