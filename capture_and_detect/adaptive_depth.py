"""One RGB observation and three to five depth samples for a between-cup scan."""

import time

from camera_client import CameraError
from cup_inventory import finite_number
from placement_records import exclude_placed_cups


AGREEMENT_MM = 3.0
INITIAL_COUNT = 3
EXTRA_COUNT = 2


def needs_more_depth(objects, locations=(), cell_size=80.0, offset=(0, 0, 0)):
    """Test temporal agreement at each source cup base, including unlocated bases."""
    for obj in objects:
        if obj.get("class") != "CUP BASE":
            continue
        base = {"x": obj.get("robot_x_mm"), "y": obj.get("robot_y_mm")}
        exclude_placed_cups([base], locations, cell_size, offset)
        if base.get("placement_location_ids"):
            continue
        depths = obj.get("z_frames_mm")
        if not isinstance(depths, (tuple, list)) or len(depths) != INITIAL_COUNT:
            return True
        if any(not finite_number(z) or z <= 0 for z in depths):
            return True
        if max(depths) > min(depths) + AGREEMENT_MM:
            return True
    return False


def _check_sample(depth, frame, previous=None):
    sequence = frame.get("sequence")
    width, height = frame.get("width"), frame.get("height")
    if type(sequence) is not int or sequence < 0:
        raise CameraError("Invalid depth sample sequence")
    if (type(width) is not int or type(height) is not int or min(width, height) <= 0
            or width * height > 8_400_000 or len(depth) != width * height * 2):
        raise CameraError("Invalid depth sample dimensions or payload size")
    if previous is not None:
        if sequence <= previous["sequence"]:
            raise CameraError("Depth sample sequences did not advance")
        if (width, height) != (previous["width"], previous["height"]):
            raise CameraError("Depth sample dimensions changed during scan")


def _timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CameraError("Depth sample collection timed out")
    return min(remaining, 2.0)


def capture_initial_raw(camera):
    """Acquire depth, depth, then one matched RGB/depth pair after motion."""
    deadline = time.monotonic() + 10.0
    first, a = camera.capture_depth_raw(timeout_s=10.0)
    _check_sample(first, a)
    second, b = camera.capture_depth_raw(timeout_s=_timeout(deadline), after_sequence=a["sequence"])
    _check_sample(second, b, a)
    rgb, matched, c = camera.capture_raw(timeout_s=_timeout(deadline), after_sequence=b["sequence"])
    _check_sample(matched, c, b)
    if len(rgb) != c["width"] * c["height"] * 3:
        raise CameraError("Invalid matched RGB payload size")
    frame = dict(c)
    frame["observation_started_monotonic"] = a["observation_started_monotonic"]
    frame["depth_sampling"] = {
        "count": INITIAL_COUNT, "method": "mean_of_available_central_mask_depths",
        "core_fraction": 0.5, "sequences": [x["sequence"] for x in (a, b, c)],
        "timestamps": [x["timestamp"] for x in (a, b, c)],
        "grid_evidence": "latest_raw_aligned_frame", "rgb_sequence": c["sequence"],
        "agreement_mm": AGREEMENT_MM, "extra_depth_samples": 0,
    }
    return rgb, matched, frame, [first, second, matched]


def capture_extra_raw(camera, frame):
    """Extend one complete burst exactly once, preserving its aligned evidence."""
    sampling = frame["depth_sampling"]
    if sampling["count"] != INITIAL_COUNT or sampling["sequences"][-1] != frame["sequence"]:
        raise CameraError("Only a completed three-depth observation can be extended")
    deadline = time.monotonic() + 4.0
    extras, frames = [], []
    previous = frame
    for _ in range(EXTRA_COUNT):
        depth, next_frame = camera.capture_depth_raw(timeout_s=_timeout(deadline), after_sequence=previous["sequence"])
        _check_sample(depth, next_frame, previous)
        extras.append(depth)
        frames.append(next_frame)
        previous = next_frame
    sampling.update(count=INITIAL_COUNT + EXTRA_COUNT, extra_depth_samples=EXTRA_COUNT,
                    sequences=sampling["sequences"] + [x["sequence"] for x in frames],
                    timestamps=sampling["timestamps"] + [x["timestamp"] for x in frames])
    return extras
