"""The shipped grid supports its explicit nominal or frozen-reference profile."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

import numpy as np

from placement_table_reference import TableReference
from table_reference_contract import _identity


class GridCalibrationProfileTests(unittest.TestCase):
    def test_outside_tray_layout_has_eight_separate_ninety_mm_cells(self):
        path = Path(__file__).with_name("placing_grid_outside_tray.json")
        grid = json.loads(path.read_text())
        locations = grid["locations"]
        self.assertEqual([slot["id"] for slot in locations], [1, 2, 3, 4, 7, 8, 9, 10])
        self.assertEqual(grid["cell_size_mm"], 90)
        expected = {identifier: (250 + column * 100, y, 230)
                    for identifiers, y in (((1, 2, 3, 4), -260), ((7, 8, 9, 10), -380))
                    for column, identifier in enumerate(identifiers)}
        self.assertEqual({slot["id"]: tuple(slot[axis] for axis in "xyz") for slot in locations}, expected)
        size = grid["cell_size_mm"]
        for index, first in enumerate(locations):
            for second in locations[index + 1:]:
                self.assertTrue(abs(first["x"] - second["x"]) >= size
                                or abs(first["y"] - second["y"]) >= size)
        footprint = tuple(max(slot[axis] for slot in locations) - min(slot[axis] for slot in locations) + size
                          for axis in "xy")
        self.assertEqual(footprint, (390, 210))

    def test_shipped_grid_profile_matches_its_table_mode(self):
        app = Path(__file__).resolve().parent
        calibration_path = app.parent / "calibration" / "calibration_grid.json"
        calibration_bytes = calibration_path.read_bytes()
        raw = json.loads(calibration_bytes)
        calibration = SimpleNamespace(
            scale=raw["scale"], R=np.asarray(raw["R"]), t=np.asarray(raw["t"]),
            offset=tuple(raw["tag_offset"]),
            depth_scale=raw.get("depth_scale", 1.0),
            depth_offset=raw.get("depth_offset", 0.0),
            digest=hashlib.sha256(calibration_bytes).hexdigest())
        grid = json.loads((app / "placing_grid_outside_tray.json").read_text())
        reference_path = app / "placing_grid_outside_tray.table-reference.json"
        if not reference_path.exists():
            # The upstream hand-eye profile deliberately has no frozen sidecar.
            # Its ordinary +/-30 mm table check remains responsible for each scan.
            self.assertEqual(raw["method"], "handeye_charuco")
            self.assertEqual(raw["scale"], 1.0)
            self.assertEqual(raw["tag_offset"], [0.0, 0.0, 0.0])
            self.assertIn("depth_scale", raw)
            identity = _identity(calibration, raw["intrinsics"], grid["locations"],
                                 grid["cell_size_mm"], 0.0)
            self.assertEqual(identity["calibration_sha256"], calibration.digest)
            return
        reference = json.loads(
            reference_path.read_text())
        # Validate every identity field and fit bound. The grid's occupied or
        # reserved records are deliberately outside the geometric identity.
        validated = TableReference.from_dict(
            reference, calibration=calibration,
            intrinsics=raw["intrinsics"], locations=grid["locations"],
            cell_size=grid["cell_size_mm"], table_z=0.0)
        self.assertEqual(validated.metadata["source_capture"],
                         reference["source"]["capture"])


if __name__ == "__main__":
    unittest.main()
