"""cup_inventory._merge_duplicate_bases: one real cup seen as 2-3 CUP BASEs (2026-12-15)."""
import unittest

from cup_inventory import build_inventory


def cup_box(detection_id, left):
    return {"class": "CUP", "detection_id": detection_id, "confidence": 0.88,
            "bbox_xyxy": [left, 0, left + 120, 150]}


def base(detection_id, u, x, y, z, diameter=56.0, confidence=0.85):
    return {"class": "CUP BASE", "detection_id": detection_id, "confidence": confidence,
            "x_px": u, "y_px": 75, "robot_x_mm": x, "robot_y_mm": y, "robot_z_mm": z,
            "robot_z_frames_mm": [z] * 5, "diameter_mm": diameter}


def observe(objects):
    return build_inventory(objects, capture_id="test", frame={}, calibration_id="test",
                           gateway="test", images={}, model={}, tray={})


class MergeDuplicateBases(unittest.TestCase):
    def test_scan_1131_three_bases_in_one_cup_box_become_one_cup(self):
        # Real case: 0.83 at z 123, ghost 0.71 14 mm away, ghost 0.61 at the rim (z 56).
        result = observe([cup_box(0, 1110),
                          base(1, 1170, 633.2, 211.0, 123.3, 55.6, 0.83),
                          base(2, 1160, 622.5, 220.1, 100.2, 74.0, 0.71),
                          base(3, 1150, 619.1, 243.2, 56.4, 68.1, 0.61)])
        self.assertEqual([c["base_detection_id"] for c in result["cups"]], [1])
        self.assertEqual({s["detection_id"]: s["reason"] for s in result["suppressed_base_detections"]},
                         {2: "overlapping_base", 3: "rim_below_base"})
        self.assertTrue(result["cups"][0]["grip_safe"])      # the ghosts no longer block it

    def test_the_most_confident_base_is_kept_in_any_order(self):
        objects = [cup_box(0, 1110), base(1, 1170, 574.7, 224.5, 130.7, 62.1, 0.88),
                   base(4, 1160, 577.4, 274.2, 47.4, 50.2, 0.61)]
        for order in (objects, objects[::-1]):
            cup, = observe(order)["cups"]
            self.assertEqual((cup["base_detection_id"], cup["x"], cup["y"]), (1, 574.7, 224.5))

    def test_touching_cups_in_their_own_boxes_are_both_kept(self):
        result = observe([cup_box(0, 0), cup_box(1, 200),
                          base(1, 60, 544.0, 224.0, 124.0), base(2, 260, 549.6, 171.3, 118.0)])
        self.assertEqual(len(result["cups"]), 2)               # 53 mm apart, as in scan 12-14
        self.assertEqual(result["suppressed_base_detections"], [])

    def test_a_second_cup_of_the_same_height_in_one_box_is_kept(self):
        result = observe([cup_box(0, 0), base(1, 30, 500.0, 100.0, 120.0),
                          base(2, 90, 500.0, 160.0, 115.0, confidence=0.80)])
        self.assertEqual(len(result["cups"]), 2)               # 60 mm apart, same height: not a ghost

    def test_bases_overlapping_more_than_half_are_one_cup_even_in_different_boxes(self):
        # 20 mm apart, both 56 mm: about 55 % overlap -> one cup; 28 mm apart: about 37 % -> two.
        for gap, count in ((20.0, 1), (28.0, 2)):
            with self.subTest(gap=gap):
                result = observe([cup_box(0, 0), cup_box(1, 200),
                                  base(1, 60, 500.0, 100.0, 120.0),
                                  base(2, 260, 500.0 + gap, 100.0, 118.0, confidence=0.80)])
                self.assertEqual(len(result["cups"]), count)

    def test_base_overlap_values(self):
        from cup_inventory import base_overlap
        a = {"robot_x_mm": 0, "robot_y_mm": 0, "diameter_mm": 56}
        self.assertEqual(base_overlap(a, dict(a)), 1.0)
        self.assertEqual(base_overlap(a, dict(a, robot_x_mm=60)), 0.0)
        self.assertAlmostEqual(base_overlap(a, dict(a, robot_x_mm=20)), 0.555, places=2)
        self.assertIsNone(base_overlap(a, dict(a, diameter_mm=None)))


if __name__ == "__main__":
    unittest.main()
