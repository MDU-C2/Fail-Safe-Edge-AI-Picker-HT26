"""Synthetic offline scenes in mm, not measurements from a camera image."""
import unittest

from pick_order import (MIN_GAP_MM, clearance, grip_angle, set_web_grips,
                        sort_fewest_neighbours)
from test_tray_grips import TRAY, cup
from tray import pin_heads, walls


class OpposingJaws(unittest.TestCase):
    def test_five_cups_then_four(self):
        tray = {"corners": [[-250, -250], [250, -250], [250, 300], [-250, 300]],
                "pin_rows": [{"pins": [[x, y] for y in range(-180, 240, 30)]}
                             for x in (0, -85)]}
        positions = [(-85, 0), (-85, -85), (0, 85), (0, -85), (0, 0)]
        cups = [cup(x, y, id=i) for i, (x, y) in enumerate(positions, 1)]
        set_web_grips(cups, tray=tray)
        first = sort_fewest_neighbours(cups[:], cups)[0]
        self.assertEqual(first["id"], 3)
        self.assertTrue(first["grip_safe"])
        self.assertLessEqual(abs(first["rz"] - 180), 35)
        remaining = [c for c in cups if c is not first]
        set_web_grips(remaining, tray=tray)
        for c in remaining:
            self.assertTrue(c["grip_safe"])
            self.assertTrue(0 < abs(c["rz"] - 180) <= 35)
            self.assertLess(clearance(c, remaining, 0, 10), MIN_GAP_MM)

    def test_joint_optimum_beats_first_feasible_width(self):
        target, other = cup(600, 0), cup(600, 90)
        scene = [target, other]
        set_web_grips(scene, tray=TRAY)
        def best(margin):
            return max(clearance(target, scene, a, margin, walls(TRAY), pin_heads(TRAY))
                       for a in range(55, 126))
        self.assertGreaterEqual(best(40), MIN_GAP_MM)
        self.assertGreater(target["grip_clearance"], best(40))
        self.assertEqual(target["grip_clearance"], round(max(best(m) for m in range(10, 41, 5)), 1))

    def test_blocked_then_clear_after_new_observation(self):
        target, other = cup(600, 0), cup(600, 80)
        set_web_grips([target, other], tray=TRAY)
        self.assertFalse(target["grip_safe"])
        set_web_grips([target], tray=TRAY)
        self.assertTrue(target["grip_safe"])
        self.assertEqual(target["neighbour_count"], 0)

    def test_either_closing_finger_can_hit_a_pin_inside_the_open_gap(self):
        target = cup(600, 0)
        for side in (-1, 1):
            self.assertLess(clearance(target, [target], 0, pins=[(600 + side*40, 9)]), 0)

    def test_rectangular_corner_and_diagonal_escape(self):
        target = cup(600, 0)
        pins = [(672, 10)]
        self.assertLess(clearance(target, [target], 0, pins=pins), 0)
        result = grip_angle(target, [target], pins=pins)
        self.assertTrue(result["safe"])
        self.assertNotEqual(result["angle"], 0)

    def test_clearance_beats_neighbour_count(self):
        exposed = cup(300, 0, id=1, grip_clearance=3)
        roomy = cup(600, 0, id=2, grip_clearance=12)
        scene = [exposed, roomy, cup(600, 90)]
        self.assertIs(sort_fewest_neighbours([exposed, roomy], scene)[0], roomy)

    def test_batch_uses_fresh_grip_after_confirmed_removal(self):
        from unittest.mock import Mock
        from cup_commands import CupSession
        from test_cup_selection import RobotDouble, detection, inventory
        from test_support_grid import temporary_grid

        def frame(sequence, rows):
            objects = [dict(detection(kind, u, x=600), robot_y_mm=y, diameter_mm=65)
                       for u, y in rows for kind in ("CUP", "CUP BASE")]
            # The shared fixture explicitly disables tray geometry.
            result = inventory(capture=f"frame-{sequence}", sequence=sequence, objects=objects)
            set_web_grips(result["cups"], tray=TRAY)
            return result, 100 + sequence

        capture = Mock(side_effect=[frame(10, [(100, 0), (200, 80)]),
                                    frame(11, [(100, 0)]), frame(12, [])])
        session = CupSession(capture, Mock(), RobotDouble(), "cal-1",
                             placing_grid=temporary_grid(self), between_cup_check=True)
        session.scan()
        self.assertFalse(session.inventory["cups"][0]["grip_safe"])
        self.assertEqual([c["id"] for c in session._batch_candidates()], [2])
        session.execute_batch(capture_id="frame-10")
        self.assertEqual(session.batch_progress["completed_cups"], [2, 1])
        self.assertEqual(capture.call_count, 3)
