"""Offline sampling contracts shared by the Python and native picker runtimes."""

import copy

import pytest

from adaptive_depth import capture_extra_raw, capture_initial_raw, needs_more_depth
from camera_client import CameraError
from picker_depth import capture_adaptive_samples, extend_adaptive_samples


class Camera:
    def __init__(self, sequences, dimensions=None):
        self.sequences = iter(sequences)
        self.dimensions = iter(dimensions) if dimensions else None
        self.calls = []
        self.baselines = []

    def next(self, channels):
        self.calls.append(channels)
        seq = next(self.sequences)
        width, height = next(self.dimensions) if self.dimensions else (2, 1)
        depth = seq.to_bytes(2, "little") * (width * height)
        meta = {"sequence": seq, "width": width, "height": height,
                "timestamp": str(seq), "observed_at": str(seq),
                "observation_started_monotonic": seq * 0.25}
        return depth, meta

    def capture_raw(self, *, timeout_s, after_sequence=None):
        self.baselines.append(after_sequence)
        depth, meta = self.next("pair")
        return bytes([1, 2, 3, 4, 5, 6]), depth, meta

    def capture_depth_raw(self, *, timeout_s, after_sequence=None):
        self.baselines.append(after_sequence)
        return self.next("depth")


def test_numpy_adapter_preserves_alignment_on_fallback():
    camera = Camera([10, 12, 14, 21, 22])
    rgb, matched, frame, initial = capture_adaptive_samples(camera)
    assert camera.calls == ["depth", "depth", "pair"]
    assert matched is initial[-1]
    assert rgb.tolist() == [[[1, 3, 5], [2, 4, 6]]]
    assert frame["depth_sampling"]["count"] == 3
    samples = extend_adaptive_samples(camera, frame, initial)
    assert camera.calls == ["depth", "depth", "pair", "depth", "depth"]
    assert camera.baselines == [None, 10, 12, 14, 21]
    assert [int(s[0, 0]) for s in samples] == [10, 12, 14, 21, 22]
    assert all(x is y for x, y in zip(initial, samples))
    assert int(matched[0, 0]) == frame["sequence"] == frame["depth_sampling"]["rgb_sequence"] == 14
    assert frame["observed_at"] == "14"
    assert frame["observation_started_monotonic"] == 2.5
    assert frame["depth_sampling"]["count"] == 5
    assert frame["depth_sampling"]["sequences"] == [10, 12, 14, 21, 22]
    with pytest.raises(CameraError):
        capture_extra_raw(camera, frame)


@pytest.mark.parametrize("sequences,dimensions", [
    ([1, 2, 3, 3, 4], None), ([1, 2, 3, 4, 2], None),
    ([1, 2, 3, 4, 5], [(2, 1)] * 4 + [(1, 2)]),
])
def test_bad_fallback_does_not_publish_partial_samples(sequences, dimensions):
    camera = Camera(sequences, dimensions)
    _, _, frame, _ = capture_initial_raw(camera)
    before = copy.deepcopy(frame)
    with pytest.raises(CameraError):
        capture_extra_raw(camera, frame)
    assert frame == before


@pytest.mark.parametrize("samples,retry", [
    ([600, 603, 600], False), ([510.7, 513.7, 512], False), ([600, 603.1, 600], True),
    ([600, None, 601], True), ([600, 0, 601], True), ([True, 1, 1], True),
    ([600, float("nan"), 600], True), ([600, 600], True),
])
def test_disagreement_is_per_source_base_not_across_objects(samples, retry):
    first = {"class": "CUP BASE", "z_frames_mm": [810, 810, 810]}
    second = {"class": "CUP BASE", "z_frames_mm": samples}
    assert needs_more_depth([first, second]) is retry


def test_only_confirmed_grid_bases_are_excluded():
    locations = [{"x": 400, "y": 10, "id": 2}]
    placed = {"class": "CUP BASE", "robot_x_mm": 380, "robot_y_mm": 10,
              "z_frames_mm": [100, None, 200]}
    assert not needs_more_depth([placed, {"class": "CUP"}], locations, 20, (20, 0, 0))
    assert needs_more_depth([placed], locations, 20)
    assert needs_more_depth([dict(placed, robot_x_mm=None)], locations, 20, (20, 0, 0))
    assert not needs_more_depth([])
