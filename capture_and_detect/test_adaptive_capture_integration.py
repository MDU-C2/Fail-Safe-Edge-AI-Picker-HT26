"""Between-cup sampling reuses one segmentation and keeps raw grid evidence."""

from contextlib import nullcontext, redirect_stdout
import copy
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from camera_client import CameraError, NoNewCameraFrame
from inference_integration import ProviderDetector
from inference_protocol import make_response, make_settings
from picker_depth import mask_depth
from picker_workflow import CaptureService, Detector, mark_cup_bases


class AdaptiveCaptureIntegrationTests(unittest.TestCase):
    def setUp(self):
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.events = []
        self.K = {"width": 31, "height": 31, "fx": 100, "fy": 110, "cx": 15, "cy": 14}
        self.calibration = SimpleNamespace(
            to_robot=lambda x, y, z: (500 + x, 100 + y, 900 - z),
            offset=(0, 0, 0), digest="offline")
        self.detections = []
        for name, box in (("CUP", [5, 6, 24, 26]), ("CUP BASE", [9, 10, 21, 22]),
                          ("CUP HANDLE", [23, 12, 29, 19])):
            x0, y0, x1, y1 = box
            mask = np.zeros((31, 31), dtype=bool)
            mask[y0:y1, x0:x1] = True
            mask[y0, x0] = False  # Exact centroid differs from its rounded pixel coordinate.
            self.detections.append({"class_name": name, "confidence": .91,
                                    "bbox_xyxy": box, "mask": mask})

        def predict(request):
            self.events.append("infer")
            response = make_response(request, self.detections, inference_ms=12)
            response["_inference"] = {"provider": "pi", "receipt": "original"}
            return response

        self.supervisor = SimpleNamespace(predict=Mock(side_effect=predict), generation=0,
                                          observation_group=lambda: nullcontext())
        self.detector = ProviderDetector(self.supervisor, "a" * 64, make_settings(), self.calibration, self.K)
        self.camera = SimpleNamespace(api="http://offline.invalid/api/v1")
        self.store = SimpleNamespace(folder=Path(folder.name), save_capture=Mock())
        self.service = CaptureService(self.camera, self.detector, self.store, "offline.pt", depth_frames=5,
                                      scan_observations=3)

    def raw_camera(self, values, *, missing_last_extra=False):
        self.depths = [np.full((31, 31), value, dtype="<u2") for value in values]
        self.rgb = np.full((31, 31, 3), 33, dtype=np.uint8)

        def metadata(sequence):
            return {"sequence": sequence, "width": 31, "height": 31,
                    "timestamp": f"sample-{sequence}", "observed_at": f"observed-{sequence}",
                    "observation_started_monotonic": float(sequence), "received_monotonic": sequence + .1}

        self.metadata = [metadata(sequence) for sequence in range(1, len(values) + 1)]
        samples = [(self.depths[i].tobytes(), self.metadata[i]) for i in (0, 1, *range(3, len(values)))]
        if missing_last_extra:
            samples[-1] = NoNewCameraFrame("No final depth")
        iterator = iter(samples)

        def depth_raw(**kwargs):
            self.events.append("depth")
            sample = next(iterator)
            if isinstance(sample, Exception):
                raise sample
            return sample

        def pair_raw(**kwargs):
            self.events.append("rgb_depth")
            return self.rgb.transpose(2, 0, 1).tobytes(), self.depths[2].tobytes(), self.metadata[2]

        self.camera.capture_depth_raw = Mock(side_effect=depth_raw)
        self.camera.capture_raw = Mock(side_effect=pair_raw)
        self.camera.capture_latest = Mock(side_effect=AssertionError("Cached image reused"))

    def expected_objects(self, samples):
        direct = SimpleNamespace(K=self.K, calibration=self.calibration, _depth_samples=samples)
        objects, boxes = [], []
        for index, detection in enumerate(self.detections):
            obj = Detector.describe(direct, detection["class_name"], detection["confidence"],
                                    detection["mask"], samples[2])
            obj.update(detection_id=index, bbox_xyxy=detection["bbox_xyxy"])
            objects.append(obj)
            boxes.append(detection["bbox_xyxy"])
        mark_cup_bases(objects, boxes)
        return objects

    def test_agreeing_three_samples_fetch_one_rgb_and_infer_once(self):
        self.raw_camera([800, 801, 800])
        rgb, depth, frame, started, objects, _, _ = self.service._observe(adaptive=True)
        self.assertEqual(self.events, ["depth", "depth", "rgb_depth", "infer"])
        self.supervisor.predict.assert_called_once()
        self.camera.capture_latest.assert_not_called()
        self.assertEqual(frame["depth_sampling"]["count"], 3)
        self.assertEqual(frame["depth_sampling"]["extra_depth_samples"], 0)
        self.assertEqual(started, 1)
        np.testing.assert_array_equal(rgb, self.rgb)
        np.testing.assert_array_equal(depth, self.depths[2])
        self.assertEqual(objects, self.expected_objects(self.depths))
        self.assertEqual(self.detector._depth_samples, ())

    def test_disagreement_extends_only_depth_and_remeasures_all_parts(self):
        self.raw_camera([800, 810, 802, 806, 804])
        result, _ = self.service.capture("between_cups_grid")
        self.assertEqual(self.events, ["depth", "depth", "rgb_depth", "infer", "depth", "depth"])
        self.supervisor.predict.assert_called_once()
        self.camera.capture_raw.assert_called_once()
        self.assertEqual(self.camera.capture_depth_raw.call_count, 4)
        self.store.save_capture.assert_called_once()
        _, rgb, depth, _, objects, _, _ = self.store.save_capture.call_args.args
        self.assertEqual(objects, self.expected_objects(self.depths))
        self.assertEqual([len(obj["z_frames_mm"]) for obj in objects], [5, 5, 5])
        self.assertEqual(result["model"]["inference"], {"provider": "pi", "receipt": "original"})
        self.assertEqual(len(result["model"]["observation_results"]), 1)
        self.assertEqual(result["frame"]["sequence"], 3)
        self.assertEqual(result["frame"]["observed_at"], "observed-3")
        self.assertEqual(result["frame"]["depth_sampling"]["rgb_sequence"], 3)
        self.assertEqual(result["frame"]["depth_sampling"]["sequences"], [1, 2, 3, 4, 5])
        np.testing.assert_array_equal(rgb, self.rgb)
        np.testing.assert_array_equal(depth, self.depths[2])
        self.assertEqual(self.detector._depth_samples, ())

    def test_zero_matched_depth_stays_zero_grid_evidence_after_valid_extra_samples(self):
        self.raw_camera([800, 801, 0, 802, 803])
        _, depth, frame, _, objects, _, _ = self.service._observe(adaptive=True)
        self.assertFalse(depth.any())
        self.assertEqual(frame["sequence"], 3)
        self.assertEqual(objects, self.expected_objects(self.depths))
        self.assertTrue(all(obj["z_frames_mm"] == [800, 801, None, 802, 803] for obj in objects))
        self.assertTrue(all(obj["z_mm"] == 801.5 for obj in objects))

    def test_missing_extra_frame_aborts_without_partial_save_or_second_inference(self):
        self.raw_camera([800, 810, 802, 806, 804], missing_last_extra=True)
        with self.assertRaisesRegex(NoNewCameraFrame, "No final depth"):
            self.service.capture("between_cups_grid")
        self.supervisor.predict.assert_called_once()
        self.store.save_capture.assert_not_called()
        self.assertEqual(self.detector._depth_samples, ())

    def test_placed_base_disagreement_does_not_trigger_source_retry(self):
        self.raw_camera([800, 810, 802])
        expected = self.expected_objects(self.depths)[1]
        self.service._source_grid_geometry = {"locations": [{"id": 7, "x": expected["robot_x_mm"],
                                                              "y": expected["robot_y_mm"]}],
                                              "cell_size_mm": 90}
        self.service.capture("between_cups")
        self.assertEqual(self.events, ["depth", "depth", "rgb_depth", "infer"])
        self.assertEqual(self.store.save_capture.call_args.args[0]["frame"]["depth_sampling"]["count"], 3)

    def test_manual_scan_keeps_configured_full_pair_sampling(self):
        self.raw_camera([800, 801, 802, 803, 804])
        frame = self.metadata[2]
        with patch("picker_workflow.capture_fresh_samples", return_value=(
                self.rgb, self.depths[2], frame, tuple(self.depths))) as capture:
            self.service.capture("scan")
        capture.assert_called_once_with(self.camera, 5, require_fresh=False)
        self.camera.capture_depth_raw.assert_not_called()
        self.camera.capture_raw.assert_not_called()

    def test_continuation_reuses_initial_measurements_and_encoded_masks(self):
        self.raw_camera([1600, 1620, 1604, 1612, 1608])
        self.calibration.depth_scale, self.calibration.depth_offset = .5, 3.25
        initial = self.expected_objects(self.depths[:3])
        expected = self.expected_objects(self.depths)
        original = copy.deepcopy(initial)
        self.detector._depth_samples = tuple(self.depths)
        with patch("picker_workflow.mask_depth", wraps=mask_depth) as measure, \
                patch("picker_workflow.encode_mask", side_effect=AssertionError("Mask encoded twice")):
            actual = Detector.remeasure(self.detector, initial, self.depths[2])
        self.assertEqual(actual, expected)
        self.assertEqual(initial, original)
        self.assertEqual(measure.call_count, 2 * len(initial))
        self.assertTrue(all(call.args[0].shape != self.depths[0].shape for call in measure.call_args_list))
        for before, after in zip(initial, actual):
            self.assertIs(before["segmentation"], after["segmentation"])

    def test_continuation_requires_original_segmentation_and_three_measurements(self):
        self.raw_camera([800, 810, 802, 806, 804])
        initial = self.expected_objects(self.depths[:3])
        self.detector._depth_samples = tuple(self.depths)
        for missing in ("segmentation", "z_frames_mm", "robot_z_frames_mm", "bbox_xyxy"):
            with self.subTest(missing=missing):
                objects = copy.deepcopy(initial)
                del objects[0][missing]
                with self.assertRaises(CameraError):
                    Detector.remeasure(self.detector, objects, self.depths[2])

    def test_continuation_keeps_original_spatial_associations_at_rounding_boundary(self):
        self.raw_camera([800, 810, 802, 806, 804])
        initial = self.expected_objects(self.depths[:3])
        # The detector classified against an exact 14.54 px box edge; its
        # persisted 14.5 px edge must not change the same segmentation's class.
        initial[0]["bbox_xyxy"][0] = 14.5
        initial[1]["in_cup"] = False
        initial[1]["near_handle"] = False
        self.detector._depth_samples = tuple(self.depths)
        actual = Detector.remeasure(self.detector, initial, self.depths[2])
        self.assertFalse(actual[1]["in_cup"])
        self.assertFalse(actual[1]["near_handle"])
        self.assertTrue(actual[1]["cup_height"])
        self.assertTrue(actual[1]["is_cup"])


if __name__ == "__main__":
    unittest.main()
