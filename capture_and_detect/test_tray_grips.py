"""Offline tests for the tray grip rules (tray.py + pick_order.set_web_grips)."""

import json
import unittest

from pick_order import set_web_grips
from tray import ANGLE_TOLERANCE_DEG, TRAY_FILE, grip_rule, load_tray, walls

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
        self.assertGreaterEqual(turn, 90 - ANGLE_TOLERANCE_DEG)  # within the rule tolerance of across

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

    def test_beside_a_pin_row_the_pins_win_over_a_neighbouring_cup(self):
        # Scan 2026-12-03 08:13: cup 13 beside the right pin row, cup 9 next to it along the row.
        # No angle clears both; the jaws used to go diagonal (rz 220) to 1 mm from the pins.
        from pick_order import _angle_gap, clearance
        from tray import pin_heads, pins_under
        tray = load_tray()
        target = cup(462.8, 219.9, diameter=60.6)
        neighbour = cup(394.8, 228.4, diameter=69.0)
        set_web_grips([target, neighbour], tray=tray)
        angle = target["rz"] - 180
        self.assertLessEqual(_angle_gap(angle, 0), 10)          # parallel to the row (along X)
        under = {tuple(map(float, pin)) for _, pin in pins_under(target, tray)}
        pins = [pin for pin in pin_heads(tray) if pin not in under]
        self.assertGreaterEqual(clearance(target, [target], angle, target["aperture"] - 60.6,
                                          walls(tray), pins), 10)

    def test_measured_tray_file_is_valid(self):
        tray = load_tray()
        self.assertIsNotNone(tray, f"{TRAY_FILE} missing")
        self.assertEqual(len(walls(tray)), 4)
        self.assertEqual([len(row["pins"]) for row in tray["pin_rows"]], [11, 17, 16])
        json.dumps(tray)

    def test_a_lone_cup_near_pins_takes_the_angle_farthest_from_the_pins(self):
        # Scan 2026-12-15 11:14: lone cup next to the right pin row. The default angle (rz 180)
        # cleared the pins by only 7.9 mm; pins first turns the jaws diagonal, farther away.
        from pick_order import clearance
        from tray import pin_heads
        tray = load_tray()
        target = cup(513.7, 227.9, diameter=56.4)
        set_web_grips([target], tray=tray)
        self.assertTrue(target["grip_safe"])
        self.assertNotEqual(target["rz"], 180.0)
        margin = target["aperture"] - 56.4
        self.assertGreater(clearance(target, [target], target["rz"] - 180, margin, (), pin_heads(tray)),
                           clearance(target, [target], 0, margin, (), pin_heads(tray)) + 2)


if __name__ == "__main__":
    unittest.main()
