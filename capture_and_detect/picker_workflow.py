"""UI workflow: cup detection, placement grid, operator controls and dashboard.

Press Enter to capture a fresh scene and pick all available cups, limited by
clear placement locations. All cups use that saved scan throughout the batch.
Cup workflows leave the arms at their final clearance poses, as in
vision_detection4. --home-after-cup restores automatic home after each cup.
Type q to quit. --dry-run previews requests without moving hardware.
Run web_app.py for the browser UI. This separate workflow also keeps its enhanced
terminal shell via picker_workflow.py --commands (--web remains a local alias).
The original V4 terminal is capture_and_detect.py and imports none of this code.
The terminal's --left-only mode picks, lifts and replaces a cup without a handover.
See README.md in this directory for commands, calibration details and limitations.
"""

import argparse
import copy
import csv
import hashlib
import json
import math
import os
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

from camera_client import CameraClient, CameraError
from calibration_depth import corrected_depth, depth_parameters
from cup_commands import CupSession
from picker_depth import (capture_fresh_samples, capture_adaptive_samples,
                          extend_adaptive_samples, mask_depth, DEFAULT_DEPTH_FRAMES)
from adaptive_depth import needs_more_depth
from detection_masks import encode_mask, decode_mask
from cup_inventory import (SelectionError, atomic_json, build_inventory, finite_number, normalize_offset,
                           save_inventory)
from robot_client import RobotClient, RobotCommandError
from handover_plan import (CUP_Z_MIN, CUP_Z_MAX, DEFAULT_SPEED, HOME_SPEED,
                           FLIP_SPEED, pick_position_problem)
from placing_grid import PlacingGrid
from placement_vision import PlacementVision, SCAN_FRAMES
from recovery_journal import RecoveryJournal
from language_commands import LanguageController
from local_llm import DisabledIntentClient, OllamaIntentClient
from operator_commands import START_COMMANDS, STOP_COMMANDS
from terminal_controller import TerminalController

HERE = Path(__file__).resolve().parent
CALIBRATION_FILE = HERE.parent / "calibration" / "calibration_grid.json"
KEEP_CLASSES = ["CUP", "CUP BASE", "CUP HANDLE"]
CSV_FIELDS = ["capture", "class", "confidence", "x_mm", "y_mm", "x_px", "y_px",
              "z_mm", "robot_x_mm", "robot_y_mm", "robot_z_mm", "mask_area_px", "robot_z_frames_mm"]
GRIP_FIELDS = ["capture", "cup", "diameter_mm", "grip_left_mm", "grip_right_mm", "status"]
PROCESS_HELP = """Enter: capture a fresh scene and process all available cups.
q: quit. stop: request a software stop. status: show progress.
After inspecting an unfinished movement, use reset before pressing Enter again.
A software stop depends on the gateway and controller; use the robot's physical
emergency stop when needed. Use --commands for scan/goto/confirmation commands.
"""
HELP = """Commands:
  start               Scan now and preview a pick-all batch; then confirm it.
  stop / halt         Block further jobs and request a software stop of both arms.
  status              Show application state without contacting the robot.
  Enter / scan        Detect and save cups; no robot movement.
  list                Show cups, saved XYZ, and the corrected hover target.
  show 2              Show all stored information for cup 2.
  goto 2              Use saved cup 2; pick with left, hand to right, place it,
                      then finish with both arms at clearance poses.
  hover 2             Use saved cup 2; move the left arm above it without gripping.
  goto all            Preview a batch of available cups, limited by free slots.
  save cup 2 as mug    Save a named visual reference; no movement.
  saved cups          List saved references.
  pick saved mug      Scan, match the reference, then require confirmation (--llm).
  forget saved mug    Remove that saved reference; no movement.
  confirm <code>      Execute the displayed batch or language proposal once.
  cancel              Discard a proposal; does not stop an active movement.
  reset               Acknowledge checking the robot after an unconfirmed move.
                      Sends nothing. A new scan is still required.
  help                Show this help.
  q / quit            Exit; request Stop first if a command is running.
IDs belong to one scan and may change after scanning again.
Stop remains responsive while a command runs. A software stop depends on the
gateway and controller; use the robot's physical emergency stop when needed.
After Stop, inspect/recover using the robot controls, then reset and scan.
Start never restarts RAPID or resumes an interrupted movement.
"""
LANGUAGE_HELP = """Local language mode:
  Type a sentence, for example: pick cup two / hover above the rightmost cup.
  A movement proposal shows a cup ID and a one-use confirmation code.
  confirm <code>      Execute that exact proposal using the saved scan.
  cancel             Discard a pending proposal; does not stop a moving robot.
  Exact terminal commands (scan, goto 2, hover 2, reset, etc.) still work directly.
Left/right refer to the numbered camera image. Use saved names for visual cup
matching; arbitrary color selectors and gestures are not supported.
"""


def log(*parts):
    print(*parts, flush=True)


def load_token():
    """GATEWAY_TOKEN from the environment, or (Windows) where setx saved it."""
    token = os.environ.get("GATEWAY_TOKEN")
    if not token and os.name == "nt":
        # setx saves the token for new windows only; read it straight from where setx stores it
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                token = winreg.QueryValueEx(key, "GATEWAY_TOKEN")[0]
        except OSError:
            pass
    if not token:
        raise SystemExit('No gateway token. Set it first, e.g. in PowerShell:  $env:GATEWAY_TOKEN = "<token>"')
    return token


def load_model():
    """NCNN on the Lynx (the Lynx container sets PICKER_DEVICE=lynx), best.pt elsewhere."""
    lynx = os.environ.get("PICKER_DEVICE", "").lower() == "lynx"
    path = HERE / ("best_ncnn_model" if lynx else "best.pt")
    if not path.exists():
        raise SystemExit(f"Model not found: {path}\n"
                         f"Put best.pt and best_ncnn_model/ in the same folder as picker_workflow.py.")
    log(f"Loading {path.name} ...")
    from ultralytics import YOLO
    return YOLO(str(path), task="segment"), path


class Calibration:
    """Camera mm -> saved robot mm; the movement planner applies the XY tag offset."""

    def __init__(self, path):
        self.path = Path(path).resolve()
        raw = self.path.read_bytes()
        self.digest = hashlib.sha256(raw).hexdigest()
        cal = json.loads(raw)
        self.scale = cal["scale"]
        self.R, self.t = np.array(cal["R"], dtype=float), np.array(cal["t"], dtype=float)
        self.offset = normalize_offset(cal.get("tag_offset", (0, 0, 0)))
        self.depth_scale, self.depth_offset = depth_parameters(cal)
        if (self.R.shape != (3, 3) or self.t.shape != (3,) or not np.isfinite(self.R).all()
                or not np.isfinite(self.t).all() or not math.isfinite(self.scale) or self.scale <= 0):
            raise ValueError("Invalid calibration matrix, translation, or scale")

    def ensure_unchanged(self):
        if hashlib.sha256(self.path.read_bytes()).hexdigest() != self.digest:
            raise SelectionError("Calibration file changed. Restart and scan again.")

    def to_robot(self, x, y, z):
        # Camera XYZ must already use corrected optical depth. Applying the
        # affine correction after this rotation would shift the wrong axes.
        return tuple(self.scale * self.R @ np.array([x, y, z]) + self.t)


class Detector:
    """YOLO segmentation + aligned depth -> one dict per object (pixels, camera mm, robot mm)."""

    def __init__(self, model, calibration, K, conf):
        self.model, self.calibration, self.K, self.conf = model, calibration, K, conf
        self.classes = [i for i, n in model.names.items() if n in KEEP_CLASSES]
        log("Detecting:", [model.names[i] for i in self.classes])

    def analyse(self, rgb, depth):
        """Run YOLO on one frame; return (list of objects, annotated image)."""
        result = self.model.predict(rgb, conf=self.conf, classes=self.classes,
                                    retina_masks=True, verbose=False)[0]
        objects, keep, boxes = [], [], []
        masks = [] if result.masks is None else result.masks.data
        for j, (box, mask) in enumerate(zip(result.boxes, masks)):
            mask = mask.cpu().numpy().astype(bool)
            if mask.any():
                keep.append(j)
                boxes.append(box.xyxy[0].tolist())
                obj = self.describe(self.model.names[int(box.cls)], float(box.conf), mask, depth)
                obj["detection_id"] = j
                obj["bbox_xyxy"] = [round(float(value), 1) for value in box.xyxy[0].tolist()]
                objects.append(obj)
        mark_cup_bases(objects, boxes)

        annotated = result[keep].plot() if keep else rgb.copy()
        for o in objects:                          # mark the point we report
            cv2.drawMarker(annotated, (int(o["x_px"]), int(o["y_px"])), (0, 0, 255),
                           cv2.MARKER_CROSS, 25, 3)
        return objects, annotated

    def describe(self, name, confidence, mask, depth):
        """Central-mask median per frame, then mean of available depths."""
        ys, xs = np.nonzero(mask)
        u, v = float(xs.mean()), float(ys.mean())
        depth_scale, depth_offset = depth_parameters(self.calibration)
        z = corrected_depth(mask_depth(depth, mask), depth_scale, depth_offset)
        samples = getattr(self, "_depth_samples", ())
        z_frames, robot_z_frames = [], []
        for sample in samples:
            value = corrected_depth(mask_depth(sample, mask), depth_scale, depth_offset)
            z_frames.append(mm(value))
            robot_z_frames.append(None if value is None else mm(self.calibration.to_robot(
                (u - self.K["cx"]) * value / self.K["fx"],
                (v - self.K["cy"]) * value / self.K["fy"], value)[2]))
        valid = [value for value in z_frames if value]
        if valid:
            z = sum(valid) / len(valid)

        area = int(mask.sum())
        result = {
            "class": name,
            "confidence": round(confidence, 3),
            "x_px": round(u, 1),
            "y_px": round(v, 1),
            "mask_area_px": area,
            "segmentation": encode_mask(mask),
            **Detector.geometry(self, u, v, area, z),
        }
        if samples:
            result["z_frames_mm"] = [mm(value) for value in z_frames]
            result["robot_z_frames_mm"] = robot_z_frames
        return result

    def geometry(self, u, v, area, z):
        """Project one exact mask centroid using its temporal optical depth."""
        x = y = None
        robot = (None, None, None)
        if z:
            x = (u - self.K["cx"]) * z / self.K["fx"]
            y = (v - self.K["cy"]) * z / self.K["fy"]
            robot = self.calibration.to_robot(x, y, z)
        diameter = 2 * math.sqrt(area / math.pi) * z / self.K["fx"] if z else None
        return {"x_mm": mm(x), "y_mm": mm(y), "z_mm": mm(z),
                "robot_x_mm": mm(robot[0]), "robot_y_mm": mm(robot[1]),
                "robot_z_mm": mm(robot[2]), "diameter_mm": mm(diameter)}

    def remeasure(self, objects, depth):
        """Update geometry from retained exact masks without running inference.

        Both direct and isolated detectors produce the same encoded masks.
        Only the two extra depths are measured; the first three measurements
        and encoded mask are retained. ``depth`` remains the original aligned
        frame used for grid evidence, never a later depth under an old RGB.
        """
        samples = getattr(self, "_depth_samples", ())
        if len(samples) != 5:
            raise CameraError("Adaptive depth continuation requires exactly five samples")
        depth_scale, depth_offset = depth_parameters(self.calibration)
        measured = []
        for obj in objects:
            region = decode_mask(obj.get("segmentation"), depth.shape)
            box = obj.get("bbox_xyxy")
            if (region is None or not isinstance(box, (list, tuple)) or len(box) != 4
                    or not all(finite_number(value) for value in box)):
                raise CameraError("Cannot update depth geometry without the original segmentation and box")
            prior_depths, prior_robot = obj.get("z_frames_mm"), obj.get("robot_z_frames_mm")
            if (not isinstance(prior_depths, list) or len(prior_depths) != 3
                    or not isinstance(prior_robot, list) or len(prior_robot) != 3
                    or any(value is not None and (not finite_number(value) or value <= 0)
                           for value in prior_depths)
                    or any(value is not None and not finite_number(value) for value in prior_robot)):
                raise CameraError("Cannot update depth geometry without the original three measurements")
            x, y, crop = region
            ys, xs = np.nonzero(crop)
            u, v = float(xs.mean()) + x, float(ys.mean()) + y
            z_frames, robot_z_frames = list(prior_depths), list(prior_robot)
            for sample in samples[3:]:
                value = corrected_depth(mask_depth(
                    sample[y:y + crop.shape[0], x:x + crop.shape[1]], crop), depth_scale, depth_offset)
                z_frames.append(mm(value))
                robot_z_frames.append(None if value is None else mm(self.calibration.to_robot(
                    (u - self.K["cx"]) * value / self.K["fx"],
                    (v - self.K["cy"]) * value / self.K["fy"], value)[2]))
            valid = [value for value in z_frames if value]
            z = sum(valid) / len(valid) if valid else None
            updated = dict(obj)
            updated.update(Detector.geometry(self, u, v, int(crop.sum()), z))
            updated.update(z_frames_mm=z_frames, robot_z_frames_mm=robot_z_frames)
            if updated["class"] == "CUP BASE":
                # Spatial associations came from the original inference boxes,
                # which may have more precision than their saved representation.
                updated["cup_height"] = (updated["robot_z_mm"] is not None
                                         and CUP_Z_MIN <= updated["robot_z_mm"] <= CUP_Z_MAX)
                updated["is_cup"] = (updated["in_cup"] or updated["near_handle"]
                                     or updated["cup_height"])
            measured.append(updated)
        return measured


def mm(value):
    """Round to 0.1 mm; None (no depth) stays None."""
    return None if value is None else round(float(value), 1)


def mark_cup_bases(objects, boxes):
    """Set "is_cup" on every CUP BASE. It is a cup if one of these is true (the robot's joint
    was once detected as CUP BASE, with no CUP around it and high above the table):
        in_cup       its centre lies inside a detected CUP
        near_handle  a CUP HANDLE is next to it (within half a base size)
        cup_height   its robot Z is that of a cup on the table (CUP_Z_MIN..CUP_Z_MAX); straight
                     from above, an upside-down mug often gives only a CUP BASE and no CUP"""
    cup_boxes = [b for o, b in zip(objects, boxes) if o["class"] == "CUP"]
    handle_boxes = [b for o, b in zip(objects, boxes) if o["class"] == "CUP HANDLE"]
    for o, (bx1, by1, bx2, by2) in zip(objects, boxes):
        if o["class"] != "CUP BASE":
            continue
        o["in_cup"] = any(x1 <= o["x_px"] <= x2 and y1 <= o["y_px"] <= y2
                          for x1, y1, x2, y2 in cup_boxes)
        mx, my = (bx2 - bx1) / 2, (by2 - by1) / 2
        o["near_handle"] = any(x1 <= bx2 + mx and x2 >= bx1 - mx and y1 <= by2 + my and y2 >= by1 - my
                               for x1, y1, x2, y2 in handle_boxes)
        o["cup_height"] = o["robot_z_mm"] is not None and CUP_Z_MIN <= o["robot_z_mm"] <= CUP_Z_MAX
        o["is_cup"] = o["in_cup"] or o["near_handle"] or o["cup_height"]


class CaptureStore:
    """Save raw detections and schema-v2 cup observations without moving the robot."""

    def __init__(self, folder):
        self.folder = Path(folder).resolve()
        self.folder.mkdir(parents=True, exist_ok=True)
        self._grip_records = set()

    def save(self, inventory):
        save_inventory(self.folder, inventory)
        for cup in inventory.get("cups", []):
            verification = cup.get("last_verification", {})
            execution = cup.get("execution", {})
            if (cup.get("status") not in {"placed", "replaced", "movement_unconfirmed"}
                    or execution.get("action") != "goto"):
                continue
            key = (inventory["capture"], cup["id"], verification.get("capture"), cup["status"])
            if key in self._grip_records:
                continue
            record = {"capture": inventory["capture"], "cup": cup["id"],
                      "diameter_mm": verification.get("grip_geometry", {}).get("diameter"),
                      "grip_left_mm": cup.get("grip_left_mm"),
                      "grip_right_mm": cup.get("grip_right_mm"), "status": cup["status"]}
            try:
                path = self.folder / "grips.csv"
                new_file = not path.exists() or path.stat().st_size == 0
                with path.open("a", newline="", encoding="utf-8") as stream:
                    writer = csv.DictWriter(stream, fieldnames=GRIP_FIELDS)
                    if new_file:
                        writer.writeheader()
                    writer.writerow(record)
                self._grip_records.add(key)
            except OSError as error:
                # Motion and recovery records above remain authoritative. A
                # telemetry export must never retry an already completed move.
                log(f"Could not append optional gripper telemetry: {error}")

    def save_capture(self, inventory, rgb, depth, annotated, objects, K, purpose):
        stamp = inventory["capture"]
        for kind, array in (("rgb", rgb), ("depth", depth), ("annotated", annotated)):
            if not cv2.imwrite(inventory["images"][kind], array):
                raise OSError(f"Could not save {inventory['images'][kind]}")
        record = {"capture": stamp, "units": "mm", "purpose": purpose, "intrinsics": K,
                  "frame": inventory["frame"], "calibration_sha256": inventory["calibration_sha256"],
                  "tag_offset_mm": inventory["tag_offset_mm"], "objects": objects}
        atomic_json(self.folder / f"detections_{stamp}.json", record)
        if purpose == "scan":
            atomic_json(self.folder / "latest.json", record)
        self._append_csv(objects, stamp)
        save_inventory(self.folder, inventory, latest=purpose == "scan")

    def _append_csv(self, objects, stamp):
        path = self.folder / "detections.csv"
        try:
            if path.exists():
                with path.open() as stream:
                    header = stream.readline().strip()
                if header != ",".join(CSV_FIELDS):
                    path.rename(self.folder / f"detections_old_{stamp}.csv")
            self._write_rows(path, objects, stamp)
        except PermissionError:
            spare = self.folder / f"detections_{stamp}.csv"
            log(f"{path.name} is locked; saving these rows to {spare.name}")
            self._write_rows(spare, objects, stamp)

    @staticmethod
    def _write_rows(path, objects, stamp):
        new_file = not path.exists()
        with path.open("a", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction="ignore")
            if new_file:
                writer.writeheader()
            writer.writerows({"capture": stamp, **obj} for obj in objects)


class CaptureService:
    def __init__(self, camera, detector, store, weights, *, placing_grid=None,
                 grid_table_z=0.0, grid_cell_size=80.0, table_reference_path=None, depth_frames=1,
                 scan_observations=1):
        if type(depth_frames) is not int or not 1 <= depth_frames <= 9:
            raise ValueError("depth_frames must be an integer from 1 to 9")
        self.depth_frames = depth_frames
        if type(scan_observations) is not int or scan_observations not in (1, SCAN_FRAMES):
            raise ValueError("scan_observations must be 1 or 3")
        self.scan_observations = scan_observations
        self.camera, self.detector, self.store = camera, detector, store
        self.weights = Path(weights)
        self.placing_grid = placing_grid
        self._source_grid_geometry = None
        self._default_grid_cell_size = grid_cell_size
        self.table_reference_path = (Path(table_reference_path) if table_reference_path is not None
                                     else placing_grid.path.with_suffix(".table-reference.json")
                                     if placing_grid is not None else None)
        self._table_reference_bytes = self._read_table_reference()
        if table_reference_path is not None and self._table_reference_bytes is None:
            raise SelectionError("The requested empty-table reference file is missing.")
        try:
            self._table_reference_value = (json.loads(self._table_reference_bytes)
                                           if self._table_reference_bytes is not None else None)
        except (ValueError, UnicodeError) as error:
            raise SelectionError("Empty-table reference contains invalid JSON; rebuild it from a verified empty scan.") from error
        if self._table_reference_bytes is not None and not isinstance(self._table_reference_value, dict):
            raise SelectionError("The empty-table reference must be a JSON object.")
        self.placement_vision = (PlacementVision(detector.calibration, detector.K,
                                table_z=grid_table_z, cell_size=grid_cell_size,
                                table_reference=self._table_reference_value)
                                 if placing_grid is not None else None)

    def _read_table_reference(self):
        if self.table_reference_path is None:
            return None
        try:
            with self.table_reference_path.open("rb") as stream:
                value = stream.read(65537)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise SelectionError("Cannot read the empty-table reference file.") from error
        if len(value) > 65536:
            raise SelectionError("Empty-table reference exceeds its size limit.")
        return value

    def _check_table_reference(self):
        if self._read_table_reference() != self._table_reference_bytes:
            raise SelectionError("Empty-table reference changed. Restart and scan again.")

    def _observe(self, *, require_fresh=False, adaptive=False, geometry=None):
        if adaptive:
            rgb, depth, frame, samples = capture_adaptive_samples(self.camera)
        else:
            rgb, depth, frame, samples = capture_fresh_samples(
                self.camera, self.depth_frames, require_fresh=require_fresh)
        if rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.shape[:2] != (self.detector.K.get("height"), self.detector.K.get("width")):
            raise CameraError("Image dimensions do not match the camera intrinsics.")
        if depth.shape != rgb.shape[:2]:
            raise CameraError("Depth dimensions do not match the aligned RGB image.")
        started = frame["observation_started_monotonic"]
        before = time.perf_counter()
        analyse_observation = getattr(self.detector, "analyse_observation", None)
        self.detector._depth_samples = samples if len(samples) > 1 else ()
        try:
            if callable(analyse_observation):
                objects, annotated = analyse_observation(rgb, depth, frame)
            else:
                objects, annotated = self.detector.analyse(rgb, depth)
            elapsed_ms = (time.perf_counter() - before) * 1000
            if adaptive and needs_more_depth(
                    objects, locations=(geometry or {}).get("locations", ()),
                    cell_size=(geometry or {}).get("cell_size_mm", self._default_grid_cell_size),
                    offset=self.detector.calibration.offset):
                samples = extend_adaptive_samples(self.camera, frame, samples)
                self.detector._depth_samples = samples
                objects = Detector.remeasure(self.detector, objects, depth)
        finally:
            self.detector._depth_samples = ()
        return rgb, depth, frame, started, objects, annotated, elapsed_ms

    def capture(self, purpose):
        from inference_integration import observation_group
        # A recovered Mac cannot replace the selected provider halfway through
        # one multi-frame grid assessment. Failover restarts its evidence set.
        with observation_group(self.detector):
            return self._capture_group(purpose)

    def _source_presence(self, objects, geometry, assigned_slots=()):
        """Count visible CUP detections even when no base supports a pick.

        Reuse the existing physical grid classification and current-frame
        placement assignments. Unlocated cups remain possible source cups;
        image overlap alone cannot establish that the workspace is empty.
        """
        from placement_records import exclude_placed_cups
        raw_cups = []
        for index, obj in enumerate(objects):
            if obj.get("class") != "CUP":
                continue
            located = all(finite_number(obj.get(f"robot_{axis}_mm")) for axis in ("x", "y", "z"))
            raw_cups.append({"object_index": index,
                             "x": obj.get("robot_x_mm") if located else None,
                             "y": obj.get("robot_y_mm") if located else None})
        exclude_placed_cups(raw_cups, geometry["locations"], geometry["cell_size_mm"],
                            self.detector.calibration.offset)
        assigned = {index for slot in assigned_slots for cup in slot.get("assigned_cups", [])
                    for index in cup.get("object_indices", []) if type(index) is int}
        return {"cup_detections": sum(not cup.get("placement_location_ids")
                                      and cup["object_index"] not in assigned for cup in raw_cups)}

    def _capture_group(self, purpose):
        calibration = self.detector.calibration
        source_only = purpose == "between_cups"
        grid_scan = purpose in ("scan", "between_cups_grid")
        require_fresh = source_only or purpose == "between_cups_grid"
        if source_only:
            if self._source_grid_geometry is None:
                raise SelectionError("Run a full scan before checking the workspace between cups.")
        else:
            if purpose == "scan":
                self._source_grid_geometry = None
            self._check_table_reference()
        snapshot, grid_error = None, None
        if self.placing_grid is not None and not source_only:
            try:
                snapshot = self.placing_grid.snapshot()
                cell_size = snapshot.get("cell_size_mm", self._default_grid_cell_size)
                if self.placement_vision.cell_size != cell_size:
                    self.placement_vision = PlacementVision(
                        calibration, self.detector.K, table_z=self.placement_vision.table_z,
                        cell_size=cell_size, table_reference=self._table_reference_value)
            except SelectionError as error:
                grid_error = str(error)
        observations, sequences, inference_results = [], [], []
        count = self.scan_observations if purpose == "scan" and snapshot is not None else 1
        sampling_geometry = self._source_grid_geometry if source_only else snapshot
        completed, restarts = 0, 0
        generation = getattr(self.detector, "generation", None)
        while completed < count:
            rgb, depth, frame, started, objects, annotated, elapsed_ms = (
                self._observe(require_fresh=True, adaptive=True, geometry=sampling_geometry)
                if require_fresh else self._observe())
            current_generation = getattr(self.detector, "generation", None)
            if current_generation != generation:
                if completed:
                    restarts += 1
                    if restarts > 1:
                        raise CameraError("Inference changed repeatedly during this scan; scan again")
                    observations, sequences, inference_results = [], [], []
                    completed = 0
                generation = current_generation
            metadata = getattr(self.detector, "inference_metadata", None)
            if metadata is not None:
                inference_results.append(dict(metadata))
            if snapshot is not None:
                observations.append(self.placement_vision.assess(depth, objects, snapshot["locations"]))
                sequences.append(frame.get("sequence"))
            completed += 1
            if completed < count:
                # Only the final observation is saved. Release previous image
                # buffers before _observe() allocates the next RGB/depth/masks;
                # tuple assignment otherwise retains them until that call ends.
                del rgb, depth, annotated
        if not source_only:
            self._check_table_reference()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f") + "_" + purpose
        images = {kind: str(self.store.folder / f"{kind}_{stamp}.{extension}")
                  for kind, extension in (("rgb", "jpg"), ("depth", "png"), ("annotated", "jpg"))}
        inventory = build_inventory(objects, capture_id=stamp, frame=frame,
                                    calibration_id=calibration.digest, tag_offset=calibration.offset,
                                    gateway=self.camera.api, images=images,
                                    model={"weights": str(self.weights), "confidence_threshold": self.detector.conf,
                                           "inference_ms": round(elapsed_ms, 1)})
        if inference_results:
            inventory["model"]["inference"] = inference_results[-1]
            inventory["model"]["observation_results"] = inference_results
        if source_only:
            # Only source cups participate in the workspace comparison. Use
            # the original scan's geometry without reading occupancy, loading
            # the table reference or assessing destination pixels again.
            from placement_records import exclude_placed_cups
            geometry = self._source_grid_geometry
            exclude_placed_cups(inventory["cups"], geometry["locations"],
                                geometry["cell_size_mm"], calibration.offset)
        elif observations:
            self.placement_vision.exclude_placed_cups(inventory["cups"], snapshot["locations"])
            if grid_scan:
                if count == 1:
                    from placement_records import combine
                    observation = combine(snapshot, observations, sequences)
                else:
                    observation = self.placement_vision.combine(snapshot, observations, sequences)
            else:
                observation = {"frame_count": 1, "slots": observations[-1], "applied": False,
                               "released_ids": [], "message": "Verification image only; placement status unchanged."}
            inventory["placement_observation"] = observation
            observation["cell_size_mm"] = self.placement_vision.cell_size
            if self.placement_vision.table_reference_metadata is not None:
                observation["table_reference"] = copy.deepcopy(self.placement_vision.table_reference_metadata)
                observation["table_reference"]["file_sha256"] = hashlib.sha256(self._table_reference_bytes).hexdigest()
            self.placement_vision.draw(annotated, observation["slots"])
        elif grid_error:
            inventory["placement_observation"] = {"frame_count": 0, "slots": [], "applied": False,
                "released_ids": [], "message": "Placement camera check unavailable: " + grid_error}
        presence_geometry = (self._source_grid_geometry if source_only else
                             {"locations": snapshot["locations"] if snapshot is not None else [],
                              "cell_size_mm": snapshot.get("cell_size_mm", self._default_grid_cell_size)
                                              if snapshot is not None else self._default_grid_cell_size})
        inventory["source_presence"] = self._source_presence(
            objects, presence_geometry, observations[-1] if observations else ())
        for cup in inventory["cups"]:
            u, v = cup["pixel"]["u"], cup["pixel"]["v"]
            if u is None or v is None:
                continue
            label = f"Cup {cup['id']}" + (" BLOCKED" if not cup["selectable"] else "")
            if cup["selectable"] and pick_position_problem(cup, calibration.offset):
                label += " HOVER ONLY"
            position = (max(0, min(int(u), annotated.shape[1] - 200)), max(25, int(v) - 15))
            cv2.putText(annotated, label, position, cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 0, 0), 5)
            cv2.putText(annotated, label, position, cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                        (0, 255, 0) if cup["selectable"] else (0, 180, 255), 2)
        self.store.save_capture(inventory, rgb, depth, annotated, objects, self.detector.K, purpose)
        if purpose == "scan" and (snapshot is not None or self.placing_grid is None):
            self._source_grid_geometry = {
                "cell_size_mm": snapshot.get("cell_size_mm", self._default_grid_cell_size)
                                if snapshot is not None else self._default_grid_cell_size,
                "locations": [{key: place[key] for key in ("id", "x", "y")}
                              for place in snapshot["locations"]] if snapshot is not None else [],
            }
        log(f"[{purpose}] {len(inventory['cups'])} cup candidate(s), YOLO {elapsed_ms:.0f} ms")
        return inventory, started


def print_cups(inventory):
    if inventory is None:
        log("No scan in this session. Use scan first.")
        return
    log(f"Capture: {inventory['capture']}")
    log(" ID  Conf     Saved robot X/Y/Z (mm)      Hover flange X/Y/Z (mm)       Status")
    for cup in inventory["cups"]:
        def coordinates(position):
            return " ".join(f"{position[a]:7.1f}" if position.get(a) is not None else "      ?" for a in ("x", "y", "z"))
        hover = cup.get("hover_target")
        corrected = coordinates(hover["flange_mm"]) if hover else "      --       --       --"
        confidence = f"{cup['confidence']:.2f}" if cup["confidence"] is not None else "   ?"
        status = cup["blocked_reason"] or cup["status"]
        if cup["selectable"]:
            pick_problem = pick_position_problem(cup, inventory.get("tag_offset_mm", (0, 0, 0)))
            if pick_problem:
                status = f"hover only: {pick_problem}"
        log(f" {cup['id']:2d}  {confidence}  {coordinates(cup)}    {corrected}    {status}")
    if not inventory["cups"]:
        log("No cups detected.")
    log(f"Numbered image: {inventory['images']['annotated']}")
    observation = inventory.get("placement_observation")
    if observation:
        log(observation["message"])
        if observation.get("released_ids"):
            log("Placement locations released:", ", ".join(map(str, observation["released_ids"])))


def handle_terminal(session, line):
    """Only explicit goto/hover with a valid cup ID can request movement."""
    parts = shlex.split(line)
    command, values = (parts[0].lower(), parts[1:]) if parts else ("scan", [])
    if command in ("q", "quit", "exit") and not values:
        return False
    if command in ("scan", "capture") and not values:
        print_cups(session.scan())
    elif command == "list" and not values:
        print_cups(session.inventory)
    elif command == "help" and not values:
        log(HELP)
    elif command == "reset" and not values:
        session.acknowledge_recovery()
        log("Recovery acknowledged. No command sent. Use scan before selecting another cup.")
    elif command in ("show", "goto", "hover") and len(values) == 1:
        try:
            cup_id = int(values[0])
        except ValueError:
            raise SelectionError("Use a numeric cup ID, e.g. goto 2.") from None
        if session.inventory is None:
            raise SelectionError("Use scan first.")
        if command == "show":
            matches = [cup for cup in session.inventory["cups"] if cup["id"] == cup_id]
            if not matches:
                raise SelectionError(f"Cup {cup_id} is not in the current scan.")
            log(json.dumps(matches[0], indent=2))
        else:
            log(f"Preparing cup {cup_id} from the saved workspace snapshot ...")
            session.execute_selection(action=command, capture_id=session.inventory["capture"], cup_id=cup_id)
            if session.robot.dry_run:
                log("Preview complete; no robot commands sent.")
            elif command == "goto":
                if session.home_after_cup:
                    log("Robot reported the cup replaced and the left arm home. Select another available cup from this scan, or scan a new scene."
                        if session.left_only else
                        "Robot reported the pick, handover and placement complete; both home poses checked. Select another available cup from this scan, or scan a new scene.")
                else:
                    log("Robot reported the cup replaced; left arm at its clearance pose. Select another available cup from this scan, or scan a new scene."
                        if session.left_only else
                        "Robot reported the pick, handover and placement complete; both arms at clearance poses. Select another available cup from this scan, or scan a new scene.")
            else:
                log("Robot reported DONE above the selected cup. The saved scan is available for another move.")
    else:
        raise SelectionError("Unknown command. Use scan, list, show <id>, goto <id>, hover <id>, reset, help, or quit.")
    return True


def positive(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return value


def handle_input(session, line, language=None):
    """Keep operator commands separate from untrusted language interpretation."""
    command = " ".join(line.strip().lower().split())
    if command in STOP_COMMANDS:
        try:
            session.latch_stop()
        except OSError as error:
            log(f"Stop recovery state could not be saved: {error}")
        result = session.request_stop()
        if language is not None:
            try:
                language.cancel()
            except SelectionError:
                # Interactive operation uses TerminalController to invalidate
                # the proposal when its ordinary worker exits.
                pass
        log(result["message"])
        if not result.get("dry_run") and not result.get("stopped"):
            log("Robot stop is unconfirmed. Use the physical robot controls; recovery remains required.")
        return True
    if language is None:
        if command == "status":
            log(json.dumps(session.status_summary(), indent=2))
            return True
        return handle_terminal(session, line)
    words = line.strip().split()
    first = words[0].lower() if words else ""
    if command in START_COMMANDS:
        result = language.start()
    elif command == "status":
        result = language.status()
    elif command == "help":
        log(language.help()["message"])
        return True
    elif command in ("goto all", "pick all", "pick all available cups"):
        result = language.propose_batch(capture_id=session.inventory["capture"] if session.inventory else "")
    elif first == "confirm":
        if len(words) != 2:
            raise SelectionError("Type confirm followed by the displayed proposal code.")
        result = language.confirm(words[1])
    elif first == "cancel":
        if len(words) != 1:
            raise SelectionError("Use cancel to discard a proposal. It does not stop robot motion.")
        language.cancel()
        log("Pending proposal cancelled. This does not stop an already dispatched robot movement.")
        return True
    elif (not words or (len(words) == 1 and first in
          ("scan", "capture", "list", "help", "q", "quit", "exit", "reset"))
          or (len(words) == 2 and first in ("show", "goto", "hover") and words[1].isdigit())):
        if first not in ("list", "show", "help"):
            language.cancel()
        keep_running = handle_terminal(session, line)
        if first == "help":
            log(LANGUAGE_HELP)
        return keep_running
    elif first in ("reset", "home"):
        raise SelectionError("Recovery and home are not language actions. Use the documented operator recovery procedure.")
    else:
        log("Interpreting locally ...")
        result = language.propose(line)
    if result["kind"] == "inventory":
        print_cups(result["inventory"])
    elif result["kind"] == "cup":
        log(json.dumps(result["cup"], indent=2))
    else:
        if result["kind"] in ("reply", "clarify"):
            log("LLM response — no robot action requested:")
        log(result["message"])
    return True


def terminal_prompt(session, command_mode=False):
    if command_mode:
        return "cups> "
    if session.stop_requested or session.motion_uncertain:
        return "Recovery required — inspect robot, then type reset + Enter (q to quit): "
    return "Press Enter to capture + detect (q + Enter to quit): "


def handle_process_input(session, line):
    """An explicit Enter captures once and authorizes that saved pick-all cycle."""
    command = " ".join(line.strip().lower().split())
    if command in ("q", "quit", "exit"):
        return False
    if command == "help":
        log(PROCESS_HELP)
        return True
    if command in STOP_COMMANDS or command == "status":
        return handle_input(session, line)
    if command == "reset":
        session.acknowledge_recovery()
        log("Recovery acknowledged. No command sent. Press Enter for a fresh cycle.")
        return True
    if session.stop_requested or session.motion_uncertain:
        raise SelectionError("Recovery acknowledgement is required by this app's saved record or software Stop. "
                             "After inspecting both arms and the cup, type reset and press Enter; reset sends no robot command. "
                             "Pressing Enter without typing reset does not acknowledge recovery.")
    if command:
        raise SelectionError("This terminal processes all available cups with Enter. "
                             "vision_detection4 has no selected-cup command. For scan/goto selection, restart with --commands.")
    inventory = session.scan()
    print_cups(inventory)
    if not any(cup.get("selectable") and not cup.get("blocked_reason")
               and not pick_position_problem(cup, session.tag_offset) for cup in inventory["cups"]):
        log("No reachable cups available in this capture. Press Enter to capture again.")
        return True
    # Keep the batch tied to this scan, its destinations and the settings used
    # for the preview. CupSession rechecks all of them before dispatch.
    motion = session.motion_settings()
    preview = session.preview_batch(capture_id=inventory["capture"])
    log("Processing cups:", ", ".join(map(str, preview["cup_ids"])))
    if preview.get("excluded_cup_ids"):
        log("No free destination for cups:", ", ".join(map(str, preview["excluded_cup_ids"])))
    session.execute_batch(capture_id=inventory["capture"], cup_ids=preview["cup_ids"],
                          placement=preview["placement"], expected_motion=motion)
    if session.robot.dry_run:
        log("Preview complete; no robot commands sent.")
    elif not session.home_after_cup:
        log("Robot reported the batch complete; the left arm remains above the replaced cup."
            if session.left_only else
            "Robot reported the batch complete; left arm above handover, right arm above the last placement. No automatic home.")
    else:
        log("Robot reported the batch complete; the left arm is home."
            if session.left_only else "Robot reported the batch complete; both home poses checked.")
    return True


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--web" in argv:
        from web_app import main as web_main
        return web_main([argument for argument in argv if argument != "--web"])
    from inference_integration import (add_inference_arguments, create_detector, create_robot,
                                       validate_inference_arguments)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web", action="store_true", help="Open the browser workflow; use --web --help for its options")
    parser.add_argument("--commands", action="store_true", help="Use the scan/goto/confirm command shell instead of Enter to process all cups")
    parser.add_argument("--home-after-cup", action="store_true",
                        help="Return home after each cup; cup workflows otherwise stay at clearance poses like vision_detection4")
    parser.add_argument("--left-only", action="store_true", help="Pick, lift and replace each selected cup with the left arm; no handover or placement-grid update")
    parser.add_argument("--output", default=str(HERE / "Data" / "Detections"))
    parser.add_argument("--calibration", default=str(CALIBRATION_FILE))
    parser.add_argument("--placing-grid", default=str(HERE / "placing_grid_outside_tray.json"), help="Placement locations and their occupied/reserved flags")
    parser.add_argument("--grid-table-z", type=float, default=0.0, help="Physical robot Z of the table, mm (default 0)")
    parser.add_argument("--grid-cell-size", type=float, default=80.0, help="Fallback cell width in mm (default 80; 20..200); the grid file's cell_size_mm takes precedence")
    parser.add_argument("--gateway", default="http://169.254.219.127:8000")
    parser.add_argument("--conf", type=float, default=0.5)
    parser.add_argument("--depth-frames", type=int, choices=range(1, 10), default=DEFAULT_DEPTH_FRAMES,
                        help="Depth samples for ordinary scans (default 5). Between-cup checks use 3 plus 2 on disagreement.")
    parser.add_argument("--camera-z", dest="camera_z", action="store_true", default=True,
                        help="Use measured cup-base Z minus 30 mm for picking, 40 mm minimum (DEFAULT)")
    parser.add_argument("--fixed-z", dest="camera_z", action="store_false",
                        help="Use the fixed pick height instead of the camera depth")
    parser.add_argument("--dry-run", action="store_true", help="Preview the entire RWS sequence; no control acquisition or robot commands")
    parser.add_argument("--speed", type=positive, default=None,
                        help=f"Override motion speed, including home (1..1500 mm/s). Without this option: "
                             f"normal {DEFAULT_SPEED}, automatic home {HOME_SPEED}. Turning is capped at 100.")
    parser.add_argument("--max-result-age", type=positive, default=15.0, help="Legacy compatibility option; snapshot picking has no image-age limit")
    parser.add_argument("--match-mm", type=positive, default=20.0, help="Legacy compatibility option; snapshot picking does not rematch cup positions")
    parser.add_argument("--match-px", type=positive, default=40.0, help="Legacy compatibility option; snapshot picking does not rematch cup pixels")
    parser.add_argument("--llm", action="store_true", help="Enable the command shell with local Ollama commands and saved-cup visual matching with movement confirmation")
    parser.add_argument("--llm-model", default="qwen3-vl:4b-instruct", help="Installed local Ollama model (default qwen3-vl:4b-instruct)")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434", help="Local Ollama address; loopback hosts only")
    parser.add_argument("--check-llm", action="store_true", help="Test local interpretation only; no camera, token, YOLO or robot connection")
    add_inference_arguments(parser)
    args = parser.parse_args(argv)
    command_mode = args.commands or args.llm
    validate_inference_arguments(args, parser)
    if not math.isfinite(args.conf) or not 0 < args.conf <= 1:
        parser.error("--conf must be greater than 0 and at most 1")
    if args.speed is not None and not 1 <= args.speed <= 1500:
        parser.error("--speed must be between 1 and 1500 mm/s")
    if not math.isfinite(args.grid_table_z) or not math.isfinite(args.grid_cell_size) or not 20 <= args.grid_cell_size <= 200:
        parser.error("--grid-table-z must be finite; --grid-cell-size must be 20..200 mm")
    interpreter = DisabledIntentClient()
    if args.llm or args.check_llm:
        try:
            interpreter = OllamaIntentClient(model=args.llm_model, url=args.ollama_url)
            if args.check_llm:
                scene = {"capture_id": "model-check-only", "scan_usable": True,
                         "recovery_required": False,
                         "direction_reference": "left/right in the numbered camera image",
                         "known_attributes": ["id", "image_position", "availability"],
                         "cups": [{"id": 2, "image_x": 100, "image_y": 100,
                                   "hover_available": True, "pick_available": True,
                                   "blocked_reason": None, "status": "available"}]}
                intent = interpreter.interpret("Hover above cup two", scene)
                log(json.dumps(intent, indent=2))
                if intent["action"] != "hover" or intent["selector"] != "id" or intent["cup_id"] != 2:
                    log("Model check failed: the sample request was not interpreted as hover cup 2. No robot connection was made.")
                    return 1
                log("Local model check passed. No camera or robot connection was made.")
                return 0
        except ValueError as error:
            log(f"Local model setup failed: {error}")
            return 1
    detector = None
    execution_lock = None
    try:
        from device_agent import ExecutionLock
        grid_path = Path(args.placing_grid)
        execution_lock = ExecutionLock(grid_path.with_name("." + grid_path.name + ".controller.lock"))
        headers = {"Authorization": f"Bearer {load_token()}"}
        api = args.gateway.rstrip("/") + "/api/v1"
        camera = CameraClient(api, headers)
        calibration = Calibration(args.calibration)
        detector, weights = create_detector(args, calibration, camera.intrinsics())
        store = CaptureStore(args.output)
        grid = None if args.left_only else PlacingGrid(args.placing_grid)
        captures = CaptureService(camera, detector, store, weights, placing_grid=grid,
                                  grid_table_z=args.grid_table_z, grid_cell_size=args.grid_cell_size,
                                  depth_frames=args.depth_frames)
        recovery = RecoveryJournal(store.folder / "robot_recovery.json", legacy_inventory_path=store.folder / "cups.json")
        session = CupSession(captures.capture, store.save, create_robot(args, api, headers),
                             calibration.digest, tag_offset=calibration.offset, speed=args.speed,
                             max_result_age=args.max_result_age, match_mm=args.match_mm, match_px=args.match_px,
                             recovery=recovery, placing_grid=grid, left_only=args.left_only,
                             verification_frames=1, strict_single_verification=True, camera_z=args.camera_z,
                             home_after_cup=args.home_after_cup)
        from named_cups import NamedCupStore
        from cup_visual_matcher import OllamaCupMatcher
        library = NamedCupStore(store.folder / "saved_cups.json", image_root=store.folder)
        matcher = OllamaCupMatcher(model=args.llm_model, url=args.ollama_url) if args.llm else None
        language = LanguageController(session, interpreter, audit_dir=store.folder / "language",
                                      named_cups=library, cup_matcher=matcher)
    except (OSError, ValueError, KeyError, CameraError, RobotCommandError) as error:
        if detector is not None and callable(getattr(detector, "close", None)):
            detector.close()
        if execution_lock is not None:
            execution_lock.close()
        log(f"Startup failed: {error}")
        return 1
    log(f"Ready. Saving to: {store.folder}")
    log(f"Gateway: {api}; terminal movement speed: {session.speed:g} mm/s")
    log(f"Automatic home after each cup: {session.home_speed:g} mm/s" if session.home_after_cup else
        "Cup movement: no automatic home before, between or after cups; arms remain at their clearance poses.")
    log("LEFT ONLY: picks return to their original position; the right arm and placement grid are not used."
        if args.left_only else
        f"Placement grid: {args.placing_grid}; cup turning: {min(session.speed, FLIP_SPEED):g} mm/s, 30% acceleration")
    if args.dry_run:
        log("DRY RUN: all RWS moves, gripper and home requests will only be printed.")
    elif command_mode:
        log("LIVE: goto picks, lifts and replaces with the LEFT arm. hover only approaches; scan only saves detections."
            if args.left_only else
            "LIVE: goto picks, hands over and places with BOTH arms. hover only approaches; scan only saves detections.")
    else:
        log("LIVE: pressing Enter automatically picks, lifts and replaces all available cups with the LEFT arm."
            if args.left_only else
            "LIVE: pressing Enter automatically picks, hands over and places all available cups, limited by clear destinations.")
        log("Enter captures once and moves the cups from that saved scan without another confirmation. Nothing starts until you press Enter.")
    log(HELP if command_mode else PROCESS_HELP)
    if args.llm:
        log(f"LOCAL LLM: {args.llm_model} via {args.ollama_url}")
        log(LANGUAGE_HELP)
    if session.motion_uncertain:
        log("This computer has a saved recovery record from an earlier run. "
            "It remains set after manually homing the robot or restarting RAPID.")
        log(f"Recovery record: {recovery.path}")
        log("After inspecting both arms and the cup, type reset once to acknowledge recovery. "
            "This sends no robot command and does not reset RAPID. Then press Enter for a fresh batch.")
    terminal = TerminalController(session, language,
                                  (lambda line: handle_input(session, line, language)) if command_mode else
                                  (lambda line: handle_process_input(session, line)), output=log,
                                  idle_prompt=None if command_mode else
                                  lambda: print(terminal_prompt(session), end="", flush=True))
    interrupted = False
    try:
        if not command_mode:
            terminal.render_prompt()
        while True:
            line = input("cups> ") if command_mode else input()
            if not terminal.submit(line.strip()):
                break
    except (KeyboardInterrupt, EOFError):
        interrupted = True
        log("\nExiting; the active command will receive a software stop request. No automatic home or resume."
            if terminal.busy else "\nExiting while idle. No robot command sent.")
    finally:
        terminal.close(interrupt=interrupted)
        if callable(getattr(detector, "close", None)):
            detector.close()
        execution_lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
