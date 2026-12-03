"""Offline regression tests for same-observation aperture and handle geometry."""

import copy
import json
import unittest

from cup_inventory import build_inventory, hover_moves
from handover_plan import handover_jobs, left_only_jobs
from queued_robot_client import plan_to_queue_steps
from pick_order import clearance, grip_angle, left_gripper_gap, set_web_grips


def base(identifier=1, *, x=500, y=100, u=100, **extra):
    return {"class": "CUP BASE", "detection_id": identifier, "confidence": 0.9,
            "robot_x_mm": x, "robot_y_mm": y, "robot_z_mm": 50,
            "x_mm": 10, "y_mm": 20, "z_mm": 800, "x_px": u, "y_px": 100,
            "bbox_xyxy": [u - 3, 97, u + 3, 103], "cup_height": True,
            "diameter_mm": 65.2, **extra}


def handle(*, x=540, y=100, **extra):
    return {"class": "CUP HANDLE", "detection_id": 99, "confidence": 0.9,
            "robot_x_mm": x, "robot_y_mm": y, "robot_z_mm": 40,
            "x_mm": 50, "y_mm": 20, "z_mm": 790, "x_px": 140, "y_px": 100,
            "bbox_xyxy": [135, 95, 145, 105], **extra}


def observe(objects, *, offset=(0, 0, 0)):
    return build_inventory(objects, capture_id="same-frame", frame={"sequence": 7},
                           calibration_id="cal", gateway="http://offline.invalid/api/v1",
                           images={}, model={}, tag_offset=offset, tray={})   # handle tests: no tray (tray rules in test_tray_grips)


class GripGeometryTests(unittest.TestCase):
    def test_aperture_uses_base_diameter_and_retains_serializable_fields(self):
        whole = {**base(0, diameter_mm=150), "class": "CUP", "bbox_xyxy": [80, 80, 120, 120]}
        cup = observe([whole, base()])["cups"][0]
        self.assertEqual(cup["diameter"], 65.2)
        self.assertEqual(cup["aperture"], 105.2)
        self.assertEqual((cup["rz"], cup["has_handle"], cup["grip_geometry_error"]), (180, False, None))
        json.dumps(cup, allow_nan=False)

    def test_measured_base_sets_partial_opening_before_approach_in_direct_and_queued_plans(self):
        # All three execution tiers consume this inventory and shared plan.
        cup = observe([base()])["cups"][0]
        self.assertEqual(cup["diameter"], 65.2)
        self.assertEqual(cup["aperture"], 105.2)
        place = {"id": 2, "x": 350, "y": -260, "z": 230, "occupied": False}
        for plan in (handover_jobs(cup, place=place), left_only_jobs(cup)):
            with self.subTest(dual_arm=any(job["body"]["arm"] == "right" for job in plan)):
                names = [job["name"] for job in plan]
                opening = next(job for job in plan if job["name"] == "left_open")
                self.assertEqual(opening["body"],
                                 {"arm": "left", "action": "move", "position": 15.1, "wait": True})
                self.assertLess(names.index("left_open"), names.index("approach_cup"))
                steps = plan_to_queue_steps(plan)
                left = [step for step in steps if step["body"]["arm"] == "left"]
                left_names = [step["name"] for step in left]
                self.assertLess(left_names.index("left_open"), left_names.index("approach_cup"))
                queued_opening = next(step for step in left if step["name"] == "left_open")
                self.assertEqual(queued_opening["body"],
                                 {"arm": "left", "action": "move", "position": 15.1})

    def test_unknown_diameter_keeps_full_open_before_approach(self):
        cup = observe([base(diameter_mm=None)])["cups"][0]
        place = {"id": 2, "x": 350, "y": -260, "z": 230, "occupied": False}
        for plan in (handover_jobs(cup, place=place), left_only_jobs(cup)):
            names = [job["name"] for job in plan]
            self.assertLess(names.index("left_open"), names.index("approach_cup"))
            opening = next(job["body"] for job in plan if job["name"] == "left_open")
            self.assertEqual(opening, {"arm": "left", "action": "open", "wait": True})

    def test_unknown_diameter_clearance_uses_full_open_stroke_and_turns_away_from_wall(self):
        cup = observe([base(diameter_mm=None)])["cups"][0]
        wall = [((585, 0), (585, 200))]
        # At full opening the right jaw centre is X=572.5; its 10 mm radius
        # leaves 2.5 mm to the wall, below the unchanged 5 mm clearance minimum.
        self.assertEqual(left_gripper_gap(cup["aperture"]), 125.0)
        self.assertEqual(clearance(cup, [cup], 0, walls=wall), 2.5)
        grip = grip_angle(cup, [cup], walls=wall)
        self.assertTrue(grip["safe"])
        self.assertNotEqual(grip["angle"], 0)
        set_web_grips([cup], walls=wall)
        self.assertIsNone(cup["aperture"])

    def test_clearance_uses_clamped_jaw_gap_and_cannot_certify_an_unreachable_opening(self):
        small = observe([base(diameter_mm=20)])["cups"][0]
        self.assertEqual(left_gripper_gap(small["aperture"]), 75.0)
        self.assertEqual(clearance(small, [small], 0, walls=[((550, 0), (550, 200))]), -7.5)
        large = observe([base(diameter_mm=110)])["cups"][0]
        self.assertEqual(large["aperture"], 150.0)
        self.assertEqual(left_gripper_gap(large["aperture"]), 125.0)
        self.assertEqual(clearance(large, [large], 0, walls=[((585, 0), (585, 200))]), 2.5)
        self.assertTrue(observe([base(diameter_mm=115)])["cups"][0]["grip_safe"])
        oversized = observe([base(diameter_mm=115.1)])["cups"][0]
        self.assertFalse(oversized["grip_safe"])  # Cannot retain the existing 10 mm minimum margin.
        with self.assertRaisesRegex(ValueError, "safe gripper"):
            left_only_jobs(oversized)

    def test_no_handle_cup_turns_jaws_away_from_a_close_neighbour(self):
        # pick_order.set_web_grips: a cup 100 mm away along X blocks jaws along X (rz 180).
        cups = observe([base(), base(2, x=600, u=200)])["cups"]
        for cup in cups:
            self.assertEqual(cup["rz"], 270)
            self.assertTrue(cup["grip_safe"])
            self.assertEqual(cup["aperture"], 105.2)
            self.assertEqual(cup["neighbour_count"], 0)  # The 100 mm boundary is exclusive.
        alone = observe([base()])["cups"][0]
        self.assertEqual(alone["rz"], 180)
        self.assertEqual(alone["neighbour_count"], 0)
        close = observe([base(), base(2, x=590, u=200)])["cups"]
        self.assertEqual([cup["neighbour_count"] for cup in close], [1, 1])

    def test_invalid_or_missing_diameter_preserves_full_open_fallback(self):
        for diameter in (None, 0, -1, True, "65", float("nan"), float("inf"), 10 ** 1000):
            with self.subTest(diameter=str(diameter)[:20]):
                cup = observe([base(diameter_mm=diameter)])["cups"][0]
                self.assertIsNone(cup["diameter"])
                self.assertIsNone(cup["aperture"])
                self.assertTrue(cup["selectable"])
                json.dumps(cup, allow_nan=False)

    def test_whole_cup_without_a_base_is_not_a_v4_pick_candidate(self):
        self.assertEqual(observe([{**base(), "class": "CUP"}])["cups"], [])

    def test_yaw_is_perpendicular_and_uses_symmetric_jaw_orientation(self):
        for dx, dy, expected in ((40, 0, 270), (0, 40, 180), (-40, 0, 270),
                                 (0, -40, 180), (40, 40, 135), (40, -40, 225)):
            with self.subTest(dx=dx, dy=dy):
                cup = observe([base(), handle(x=500 + dx, y=100 + dy)])["cups"][0]
                self.assertEqual(cup["rz"], expected)
                self.assertTrue(cup["has_handle"])
                self.assertIsNone(cup["grip_geometry_error"])

    def test_nearest_cup_owns_handle_and_limit_is_inclusive(self):
        cups = observe([base(), base(2, x=650, u=200), handle(x=590)])["cups"]
        self.assertFalse(cups[0]["has_handle"])
        self.assertTrue(cups[1]["has_handle"])
        for distance, expected in ((100, True), (100.1, False)):
            with self.subTest(distance=distance):
                cup = observe([base(), handle(x=500 + distance)])["cups"][0]
                self.assertEqual(cup["has_handle"], expected)
                self.assertIsNone(cup["grip_geometry_error"])

    def test_nearest_handle_is_selected_without_sharing_it_with_another_cup(self):
        cups = observe([base(), base(2, x=650, u=200), handle(x=520),
                        handle(x=500, y=140)])["cups"]
        self.assertEqual(cups[0]["rz"], 270)
        self.assertTrue(cups[0]["has_handle"])
        self.assertFalse(cups[1]["has_handle"])

    def test_equal_distance_handle_ownership_uses_v4_confidence_order(self):
        cups = observe([base(confidence=.8), base(2, x=600, u=200, confidence=.9), handle(x=550)])["cups"]
        self.assertEqual([cup["has_handle"] for cup in cups], [False, True])
        self.assertEqual(cups[1]["rz"], 270)
        self.assertTrue(all(cup["grip_geometry_error"] is None for cup in cups))

    def test_equal_distance_handles_use_the_first_detection_as_in_v4(self):
        cup = observe([base(), handle(x=520), handle(x=500, y=120)])["cups"][0]
        self.assertTrue(cup["has_handle"])
        self.assertEqual(cup["rz"], 270)
        self.assertIsNone(cup["grip_geometry_error"])

    def test_repeated_identical_handle_detection_retains_one_direction(self):
        cup = observe([base(), handle(), handle(detection_id=100)])["cups"][0]
        self.assertTrue(cup["has_handle"])
        self.assertEqual(cup["rz"], 270)
        self.assertIsNone(cup["grip_geometry_error"])

    def test_overlapping_handle_uses_v4_atan2_orientation(self):
        cup = observe([base(), handle(x=500)])["cups"][0]
        self.assertTrue(cup["has_handle"])
        self.assertEqual(cup["rz"], 270)
        self.assertIsNone(cup["grip_geometry_error"])

    def test_handle_yaw_uses_valid_xy_without_extra_depth_quality_gate(self):
        for key in ("robot_x_mm", "robot_y_mm"):
            for value in (None, True, "40", float("nan"), float("inf")):
                with self.subTest(key=key, value=value):
                    cup = observe([base(), handle(**{key: value})])["cups"][0]
                    self.assertFalse(cup["has_handle"])
                    self.assertEqual(cup["rz"], 180)
        for changes in ({"z_mm": 0}, {"robot_z_mm": None}, {"depth_quality": {"valid": False}}):
            cup = observe([base(), handle(**changes)])["cups"][0]
            self.assertTrue(cup["has_handle"])
            self.assertEqual(cup["rz"], 270)

    def test_legacy_core_quality_does_not_add_a_v4_candidate_gate(self):
        cup = observe([base(depth_quality={"valid": False, "reason": "legacy"}), handle()])["cups"][0]
        self.assertTrue(cup["selectable"])
        self.assertTrue(cup["has_handle"])
        self.assertEqual(cup["rz"], 270)

    def test_out_of_reach_neighbour_keeps_its_own_handle_as_in_v4(self):
        cups = observe([base(x=700), base(2, x=711, u=200), handle(x=715)])["cups"]
        self.assertTrue(cups[0]["selectable"])
        self.assertFalse(cups[1]["selectable"])
        self.assertEqual([cup["has_handle"] for cup in cups], [False, True])

    def test_geometry_is_recomputed_per_observation_without_mutating_detections(self):
        objects = [base(rz=55, aperture=999, has_handle=True), handle(x=540, y=140)]
        unchanged = copy.deepcopy(objects)
        first = observe(objects)["cups"][0]
        second = observe([objects[0]])["cups"][0]
        translated = observe(objects, offset=(-115, 25, 40))["cups"][0]
        self.assertEqual(objects, unchanged)
        self.assertEqual((first["rz"], translated["rz"]), (135, 135))
        self.assertEqual(second["rz"], 180)
        self.assertFalse(second["has_handle"])
        self.assertEqual(second["aperture"], 105.2)


if __name__ == "__main__":
    unittest.main()
