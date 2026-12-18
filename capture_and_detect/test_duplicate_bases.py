"""Offline checks for ambiguous and duplicate CUP BASE observations."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from cup_inventory import build_inventory
from detection_masks import encode_mask


def mask(left, right):
    pixels = np.zeros((100, 140), dtype=bool)
    pixels[20:80, left:right] = True
    return encode_mask(pixels)


def scene():
    return [
        {"class": "CUP", "detection_id": 0, "bbox_xyxy": [5, 5, 135, 95],
         "segmentation": mask(80, 120), "robot_z_frames_mm": [30]*5},
        {"class": "CUP BASE", "detection_id": 1, "x_px": 45, "y_px": 50,
         "robot_x_mm": 500, "robot_y_mm": 100, "robot_z_mm": 105,
         "robot_z_frames_mm": [105]*5, "diameter_mm": 60,
         "confidence": .90, "segmentation": mask(15, 75)},
        {"class": "CUP BASE", "detection_id": 2, "x_px": 95, "y_px": 50,
         "robot_x_mm": 550, "robot_y_mm": 100, "robot_z_mm": 25,
         "robot_z_frames_mm": [25]*5, "diameter_mm": 52,
         "confidence": .65, "segmentation": mask(70, 120)}]


def observe(objects):
    return build_inventory(objects, capture_id="offline", frame={}, calibration_id="test",
                           gateway="offline", images={}, model={}, tray={})


class DuplicateBases(TestCase):
    def test_side_rejection_keeps_actual_base_geometry_in_any_order(self):
        for objects in (scene(), scene()[::-1]):
            result = observe(objects)
            c, = result["cups"]
            self.assertEqual((c["base_detection_id"], c["x"], c["y"], c["z"], c["diameter"]),
                             (1, 500, 100, 105, 60))
            self.assertEqual(result["suppressed_base_detections"][0]["reason"], "body_surface")

    def test_overlapping_masks_and_close_depth(self):
        objects = scene()
        objects[2].update(x_px=46, robot_x_mm=502, robot_z_mm=103,
                          robot_z_frames_mm=[103]*5, segmentation=mask(16, 76))
        self.assertEqual(observe(objects)["suppressed_base_detections"][0]["reason"], "overlapping_base")
        objects[2]["robot_z_mm"] = 70
        self.assertEqual(len(observe(objects)["cups"]), 2)

    def test_uncertain_pairs_remain_obstacles(self):
        for change in (dict(confidence=.88), dict(robot_x_mm=570), dict(segmentation=None),
                       dict(robot_z_frames_mm=[25, 25, None, 25, 25]), dict(diameter_mm=None),
                       dict(robot_z_frames_mm=[25, 25, 85, 25, 25]), dict(segmentation=mask(60, 75))):
            with self.subTest(change=list(change)):
                objects = scene()
                objects[2].update(change)
                result = observe(objects)
                self.assertEqual(len(result["cups"]), 2)
                self.assertFalse(result["suppressed_base_detections"])

    def test_ambiguous_parent_or_third_base_keeps_every_candidate(self):
        for index, count in ((0, 2), (1, 3)):
            objects = scene()
            objects.append(dict(objects[index], detection_id=9))
            self.assertEqual(len(observe(objects)["cups"]), count)

    def test_saved_december_scan_if_available(self):
        stamp = "20261214_113449_205591_scan"
        folder = Path(__file__).parent / "Data" / "Detections"
        paths = [folder / f"{prefix}_{stamp}.json" for prefix in ("detections", "cups")]
        if not all(path.exists() for path in paths):
            self.skipTest("local camera capture unavailable")
        raw, saved = [json.loads(path.read_text(encoding="utf-8")) for path in paths]

        def replay():
            return build_inventory(raw["objects"], capture_id=stamp, frame=raw["frame"],
                                   calibration_id=raw["calibration_sha256"], gateway=saved["gateway"],
                                   images=saved["images"], model=saved["model"],
                                   tag_offset=raw["tag_offset_mm"], tray=saved["tray"])

        with patch("cup_inventory._distinct_bases", side_effect=lambda entries, whole: (entries, [])):
            original = replay()["cups"]
        self.assertEqual(len(original), 7)
        self.assertFalse(any(c["grip_safe"] for c in original))
        filtered = replay()["cups"]
        self.assertEqual([c["base_detection_id"] for c in filtered], [6, 3, 4, 7, 1])
        self.assertEqual([c["id"] for c in filtered if c["grip_safe"]], [4])
        self.assertEqual(filtered[3]["grip_clearance"], 4.8)
        for key in ("x", "y", "z", "z_frames", "diameter", "pixel", "base_detection_id"):
            self.assertEqual(filtered[3][key], saved["cups"][3][key])
