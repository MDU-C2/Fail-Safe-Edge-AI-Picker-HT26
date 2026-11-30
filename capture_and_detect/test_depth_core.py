"""Depth must scale with the detection, excluding edges and unmasked pixels."""
import unittest

import numpy as np

from depth_average import mask_depth as terminal_depth
from picker_depth import mask_depth as dashboard_depth


class CentralDepthTests(unittest.TestCase):
    def check_both(self, depth, mask, expected):
        for read in (terminal_depth, dashboard_depth):
            with self.subTest(workflow=read.__module__):
                self.assertEqual(read(depth, mask), expected)

    def test_same_proportion_for_small_large_and_rectangular_detections(self):
        for height, width in ((8, 8), (80, 100), (160, 200), (4, 100)):
            with self.subTest(size=(height, width)):
                mask = np.zeros((height + 20, width + 20), bool)
                mask[10:10 + height, 10:10 + width] = True
                depth = np.full(mask.shape, 1400, np.uint16)
                depth[10 + height // 4:10 + 3 * height // 4,
                      10 + width // 4:10 + 3 * width // 4] = 700
                self.assertEqual(np.median(depth[mask]), 1400)
                self.check_both(depth, mask, 700)

    def test_all_edges_are_excluded_even_if_they_have_the_only_depth(self):
        mask = np.ones((80, 100), bool)
        depth = np.full(mask.shape, 1400, np.uint16)
        depth[20:60, 25:75] = 0
        self.check_both(depth, mask, None)

    def test_background_holes_inside_the_core_are_still_excluded(self):
        mask = np.ones((80, 100), bool)
        mask[21:59, 26:74] = False
        depth = np.full(mask.shape, 700, np.uint16)
        depth[~mask] = 1400
        self.check_both(depth, mask, 700)

    def test_empty_core_never_falls_back_to_disconnected_edges(self):
        mask = np.zeros((80, 100), bool)
        mask[:, :10] = mask[:, -10:] = True
        self.check_both(np.full(mask.shape, 700, np.uint16), mask, None)

    def test_empty_and_one_pixel_masks(self):
        self.check_both(np.full((5, 5), 700, np.uint16), np.zeros((5, 5), bool), None)
        self.check_both(np.array([[700]], np.uint16), np.array([[True]]), 700)

    def test_invalid_values_are_ignored_before_median(self):
        mask = np.ones((8, 8), bool)
        depth = np.full(mask.shape, 1400.0)
        depth[2:6, 2:6] = np.array([
            [0, np.nan, np.inf, -1], [700, 710, 720, 730],
            [0, np.nan, np.inf, -1], [0, np.nan, np.inf, -1]])
        self.check_both(depth, mask, 715)

    def test_invalid_fraction_rejected(self):
        for read in (terminal_depth, dashboard_depth):
            for fraction in (0, -0.5, 1.01, np.nan, np.inf):
                with self.subTest(workflow=read.__module__, fraction=fraction):
                    with self.assertRaises(ValueError):
                        read(np.ones((8, 8)), np.ones((8, 8), bool), fraction)


if __name__ == "__main__":
    unittest.main()
