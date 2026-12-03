"""Offline tests for the tray grip rules (tray.py + pick_order.set_web_grips)."""

import json
import math
from types import SimpleNamespace
import unittest

from cup_commands import CupSession
from cup_inventory import SelectionError, build_inventory
from handover_plan import handover_jobs
from pick_order import clearance, set_web_grips
from tray import TRAY_FILE, grip_rule, load_tray, pin_heads, walls
from test_grip_geometry import base, handle

# A square tray 400..800 x -200..200 with one pin row along X at y = 0, a pin every 30 mm.
TRAY = {"corners": [[400, -200], [400, 200], [800, 200], [800, -200]],
        "pin_rows": [{"name": "row", "pins": [[x, 0] for x in range(420, 781, 30)]}]}


def cup(x, y, **extra):
    return {"x": x, "y": y, "z": 50, "diameter": 65, "status": "available", **extra}


class TrayGripTests(unittest.TestCase):
    def test_cup_on_a_pin_row_grips_across_the_row(self):
        on_row = cup(600, 10)
        set_web_grips([on_row], tray=TRAY)
        self.assertEqual(on_row["grip_rule"], "pins")
        self.assertIn(on_row["rz"], (90.0, 270.0))           # jaws along Y, between the pins
        self.assertTrue(on_row["grip_safe"])

    def test_cup_near_a_wall_grips_parallel_to_it(self):
        near_far_wall = cup(760, 100)                       # far wall runs along Y
        near_side_wall = cup(600, 170)                      # side wall runs along X
        set_web_grips([near_far_wall, near_side_wall], tray=TRAY)
        self.assertEqual((near_far_wall["grip_rule"], near_side_wall["grip_rule"]), ("edge", "edge"))
        self.assertIn(near_far_wall["rz"], (90.0, 270.0))
        self.assertEqual(near_side_wall["rz"], 180.0)

    def test_pins_win_over_the_edge_and_handle_angles_outside_the_rule_are_dropped(self):
        both = cup(780, 0, has_handle=True, rz=180)
        set_web_grips([both], tray=TRAY)
        self.assertEqual(both["grip_rule"], "pins")
        self.assertIn(both["rz"], (90.0, 270.0))

    def test_open_tray_floor_and_no_tray_keep_the_old_behaviour(self):
        middle, untouched = cup(600, 100), cup(600, 100)
        set_web_grips([middle], tray=TRAY)
        set_web_grips([untouched])
        self.assertIsNone(middle["grip_rule"])
        self.assertEqual((middle["rz"], untouched["rz"]), (180.0, 180.0))
        self.assertIsNone(grip_rule(cup(600, 0), None))
        self.assertEqual(walls(None), ())

    def test_rule_angle_still_turns_a_little_to_clear_a_neighbour(self):
        target, neighbour = cup(600, 0), cup(625, 95)         # neighbour just off the jaw line
        set_web_grips([target, neighbour], tray=TRAY)
        self.assertEqual(target["grip_rule"], "pins")
        turn = abs(((target["rz"] - 180) + 90) % 180 - 90)
        self.assertGreaterEqual(turn, 80)                       # within 10 degrees of across

    def test_only_a_pin_inside_the_shrunk_base_counts(self):
        # 50 mm base is checked as 46 mm: radius 23. Pin at (600, 0).
        inside, rim = cup(600, 22, diameter=50), cup(600, 24, diameter=50)
        set_web_grips([inside, rim], tray=TRAY)
        self.assertEqual(inside["grip_rule"], "pins")
        self.assertIsNone(rim["grip_rule"])                  # pin only under the rim: normal grip
        self.assertEqual(grip_rule(cup(615, 15, diameter=50), TRAY)["rule"], "pins")   # 21 mm from the pin at 600

    def test_pins_beside_the_cup_are_obstacles_but_not_the_pin_under_it(self):
        beside = cup(600, 60, diameter=50)                    # row pins 60 mm away in -y
        set_web_grips([beside], tray=TRAY)
        self.assertIsNone(beside["grip_rule"])
        self.assertEqual(beside["rz"], 180.0)                 # jaws along X, away from the row
        self.assertTrue(beside["grip_safe"])
        on_pin = cup(600, 5, diameter=50)                     # pin under the base: not an obstacle
        set_web_grips([on_pin], tray=TRAY)
        self.assertEqual(on_pin["grip_rule"], "pins")
        self.assertTrue(on_pin["grip_safe"])

    def test_a_jaw_never_lands_on_a_pin_beside_the_cup(self):
        from pick_order import JAW_RADIUS_MM, PIN_RADIUS_MM, clearance, left_gripper_gap
        from tray import pin_heads
        tray = {"corners": TRAY["corners"], "pin_rows": [{"name": "row", "pins": [[640, 20]]}]}
        target = cup(600, 70, diameter=50, rz=135, has_handle=True)   # handle angle puts a jaw at (639, 31)
        set_web_grips([target], tray=tray)
        self.assertNotEqual(target["rz"], 135.0)
        angle = target["rz"] - 180
        self.assertGreaterEqual(clearance(target, [target], angle, target["aperture"] - 50,
                                          pins=pin_heads(tray)), 5)

    def observe(self, objects, tray):
        return build_inventory(objects, capture_id="pin-scene", frame={"sequence": 1},
                               calibration_id="offline", gateway="http://offline.invalid/api/v1",
                               images={}, model={}, tray=tray)

    def test_inventory_and_shared_plan_use_pin_clearance_instead_of_unsafe_handle_angle(self):
        tray = {"corners": TRAY["corners"], "pin_rows": [{"pins": [[640, 20]]}]}
        observed = self.observe([base(x=600, y=70, diameter_mm=50), handle(x=620, y=90)], tray)
        target = observed["cups"][0]
        self.assertTrue(target["has_handle"])
        self.assertTrue(target["grip_safe"])
        self.assertNotEqual(target["rz"], 135)
        self.assertGreaterEqual(clearance(target, [target], target["rz"] - 180,
                                          target["aperture"] - target["diameter"],
                                          walls=walls(tray), pins=pin_heads(tray)), 5)
        plan = handover_jobs(target, place={"id": 2, "x": 350, "y": -260, "z": 230, "occupied": False})
        approach = next(job for job in plan if job["name"] == "approach_cup")
        self.assertEqual(approach["body"]["points"][-1]["rz"], target["rz"])

    def test_surrounding_pins_block_automatic_selection_and_direct_plan(self):
        # Every achievable jaw axis encounters a measured pin outside the base;
        # neither narrowing the opening nor ignoring the handle makes it safe.
        pins = [[600 + 55 * math.cos(math.radians(angle)),
                 70 + 55 * math.sin(math.radians(angle))] for angle in range(0, 360, 10)]
        tray = {"corners": TRAY["corners"], "pin_rows": [{"pins": pins}]}
        observed = self.observe([base(x=600, y=70, diameter_mm=50)], tray)
        target = observed["cups"][0]
        self.assertFalse(target["grip_safe"])
        session = SimpleNamespace(inventory=observed, tag_offset=(0, 0, 0))
        self.assertEqual(CupSession._batch_candidates(session), [])
        with self.assertRaisesRegex(SelectionError, "No safe gripper"):
            handover_jobs(target, place={"id": 2, "x": 350, "y": -260, "z": 230, "occupied": False})

    def test_measured_tray_file_is_valid(self):
        tray = load_tray()
        self.assertIsNotNone(tray, f"{TRAY_FILE} missing")
        self.assertEqual(len(walls(tray)), 4)
        self.assertEqual([len(row["pins"]) for row in tray["pin_rows"]], [11, 17, 16])
        json.dumps(tray)


if __name__ == "__main__":
    unittest.main()
