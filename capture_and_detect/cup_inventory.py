"""Cup observations and selection rules. No camera, model, or robot side effects."""

import json
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from pick_order import set_web_grips
from tray import load_tray

# Preserve the existing Python client's XY limits. These are only a coarse filter;
# the deployed robot controller must still validate reachability and motion.
# Pick area = inside the black tape (measured from a camera scan on 2026-11-30: tape lines at
# Y -155 and +352, far line at X ~715; the near side is open). Cups outside are blocked.
X_MIN, X_MAX = 300, 710    # X_MIN 350 -> 300 (2026-12-01): tray near wall at X ~268, whole tray floor pickable
Y_MIN, Y_MAX = -150, 345
TRAVEL_Z = 250
GRIPPER_TCP_Z = 150  # UI flange-to-TCP Z compensation; terminal workflows keep their own value.
LEFT_READY = (400, 100, 450)
LEFT_DOWN = (180, 0, 180)
FLANGE_MIN = (180, -400, 50)
FLANGE_MAX = (800, 500, 700)
Z_MIN = 199  # Minimum ordinary flange target, not a path or gripper-clearance guarantee.
HANDLE_MAX_DIST = 100
GRIP_MARGIN = 70
ACCEPTANCE_FLAGS = ("in_cup", "near_handle", "cup_height")


class SelectionError(ValueError):
    """A requested cup cannot currently be used for motion."""


def finite_number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def measurement(value):
    return value if finite_number(value) else None


def inside(base, cup):
    box = cup.get("bbox_xyxy")
    return (isinstance(box, (list, tuple)) and len(box) == 4 and all(finite_number(v) for v in box)
            and finite_number(base.get("x_px"))
            and finite_number(base.get("y_px"))
            and box[0] <= base["x_px"] <= box[2]
            and box[1] <= base["y_px"] <= box[3])


def normalize_offset(tag_offset):
    """Validate all three calibration offsets, even though motion uses only XY."""
    try:
        values = tuple(tag_offset)
    except TypeError:
        values = ()
    if len(values) != 3 or not all(finite_number(value) for value in values):
        raise SelectionError("tag_offset must contain three finite numbers")
    return values


def _flange_problem(position):
    if not all(finite_number(value) for value in position):
        return "invalid corrected flange coordinates"
    if not all(low <= value <= high for value, low, high in zip(position, FLANGE_MIN, FLANGE_MAX)):
        return "corrected flange target is outside the gateway workspace"
    return None


def _motion_flange_problem(position, *, pick=False):
    """Check endpoint limits, with the lower ordinary-motion flange bound."""
    problem = _flange_problem(position)
    if problem:
        return problem
    if position[2] < Z_MIN and not pick:
        return f"flange target is below the ordinary motion clearance of {Z_MIN} mm"
    return None


def position_problem(cup, tag_offset=(0, 0, 0)):
    try:
        normalize_offset(tag_offset)
    except SelectionError as error:
        return str(error)
    if not all(finite_number(cup.get(axis)) for axis in ("x", "y", "z")):
        return "missing or invalid depth/robot coordinates"
    if not X_MIN <= cup["x"] <= X_MAX or not Y_MIN <= cup["y"] <= Y_MAX:
        return "outside the taped pick area"
    return None


def _hover_target(cup, tag_offset):
    ox, oy, _ = normalize_offset(tag_offset)
    return {
        "tcp_mm": {"x": cup["x"] + ox, "y": cup["y"] + oy, "z": TRAVEL_Z},
        "flange_mm": {"x": cup["x"] + ox, "y": cup["y"] + oy, "z": TRAVEL_Z + GRIPPER_TCP_Z},
        "orientation_deg": dict(zip(("rx", "ry", "rz"), LEFT_DOWN)),
        "tag_offset_applied_axes": ["x", "y"],
    }


def set_grip_geometry(cups, objects):
    """Use V4's nearest-cup/nearest-handle rule within this observation.

    Input cups retain confidence order until geometry is assigned, so equal
    distances choose the same first candidate as V4. UI numbering happens later.
    """
    candidates = [cup for cup in cups if all(finite_number(cup.get(axis)) for axis in ("x", "y"))]
    closest = {}
    for obj in objects:
        if obj.get("class") != "CUP HANDLE" or not candidates:
            continue
        if not all(finite_number(obj.get("robot_" + axis + "_mm")) for axis in ("x", "y")):
            continue
        hx, hy = obj["robot_x_mm"], obj["robot_y_mm"]
        distance, cup = min(((math.hypot(hx - cup["x"], hy - cup["y"]), cup)
                             for cup in candidates), key=lambda item: item[0])
        if distance <= HANDLE_MAX_DIST and distance < closest.get(cup["id"], (math.inf,))[0]:
            closest[cup["id"]] = (distance, hx, hy)
    for cup in cups:
        cup.update(rz=LEFT_DOWN[2], has_handle=cup["id"] in closest, grip_geometry_error=None)
        if cup["has_handle"]:
            _, hx, hy = closest[cup["id"]]
            angle = math.degrees(math.atan2(hy - cup["y"], hx - cup["x"]))
            cup["rz"] = round(LEFT_DOWN[2] + angle % 180 - 90, 1)


def build_inventory(objects, *, capture_id, frame, calibration_id, gateway, images, model,
                    tag_offset=(0, 0, 0), tray=None):
    """One supported CUP BASE is one cup, as in V4's main picker.

    Parent CUPs and handles/height supply acceptance evidence, not a uniqueness
    requirement. IDs remain left-to-right for selecting cups in the UI.
    """
    offset = normalize_offset(tag_offset)
    whole = [o for o in objects if o["class"] == "CUP"]
    bases = [o for o in objects if o["class"] == "CUP BASE"]
    entries = []
    for base in sorted(bases, key=lambda point: measurement(point.get("confidence")) or 0, reverse=True):
        parent = next((cup for cup in whole if inside(base, cup)), None)
        supported = ((parent is not None and "in_cup" not in base)
                     or any(base.get(flag) is True for flag in ACCEPTANCE_FLAGS))
        if supported:
            entries.append((base, parent, None))
    entries, suppressed = _merge_duplicate_bases(entries)
    cups = []
    for cup_id, (point, parent, reason) in enumerate(entries, 1):
        diameter = point.get("diameter_mm") if point["class"] == "CUP BASE" else None
        diameter = float(diameter) if finite_number(diameter) and diameter > 0 else None
        z_frames = point.get("robot_z_frames_mm", [])
        z_frames = ([measurement(value) for value in z_frames]
                    if isinstance(z_frames, (list, tuple)) else [])
        cup = {
            "id": cup_id,
            "confidence": measurement(point.get("confidence")),
            "x": measurement(point.get("robot_x_mm")),
            "y": measurement(point.get("robot_y_mm")),
            "z": measurement(point.get("robot_z_mm")),
            "z_frames": z_frames,
            "camera_mm": {axis: measurement(point.get(axis + "_mm")) for axis in ("x", "y", "z")},
            "pixel": {"u": measurement(point.get("x_px")), "v": measurement(point.get("y_px"))},
            "bbox_xyxy": (parent or point).get("bbox_xyxy"),
            "cup_detection_id": parent.get("detection_id") if parent else None,
            "base_detection_id": point.get("detection_id") if point["class"] == "CUP BASE" else None,
            "diameter": diameter,
            "aperture": round(diameter + GRIP_MARGIN, 1) if diameter is not None else None,
        }
        evidence = [flag for flag in ACCEPTANCE_FLAGS if point.get(flag) is True]
        if parent is not None and "in_cup" not in point:
            evidence.insert(0, "in_cup")  # Computed containment, not a truthy external flag.
        cup["acceptance_reasons"] = evidence if point["class"] == "CUP BASE" else []
        cup["robot_mm"] = {axis: cup[axis] for axis in ("x", "y", "z")}
        if point["class"] == "CUP BASE" and isinstance(point.get("depth_quality"), dict):
            cup["depth_quality"] = dict(point["depth_quality"])
        if not all(finite_number(cup["pixel"][axis]) for axis in ("u", "v")):
            reason = reason or "missing or invalid pixel coordinates"
        reason = reason or position_problem(cup, offset)
        cup["hover_target"] = _hover_target(cup, offset) if reason is None else None
        cup.update(selectable=reason is None, blocked_reason=reason,
                   status="available" if reason is None else "blocked")
        cups.append(cup)
    set_grip_geometry(cups, objects)
    tray = load_tray() if tray is None else tray     # tray.json; tray={} = no tray
    set_web_grips(cups, tray=tray)   # pick_order.py: away from neighbours, across pin rows, parallel to tray walls
    cups.sort(key=lambda cup: tuple(cup["pixel"][axis] if finite_number(cup["pixel"][axis])
                                   else math.inf for axis in ("u", "v")))
    for cup_id, cup in enumerate(cups, 1):
        cup["id"] = cup_id
    return {
        "schema_version": 2,
        "capture": capture_id,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "units": "mm",
        "id_scope": "this capture only; numbered left to right in the camera image",
        "gateway": gateway,
        "calibration_sha256": calibration_id,
        "tag_offset_mm": list(offset),
        "hover_motion": {"endpoint": "/robot/rws/move", "arm": "left",
                         "ready_flange_mm": dict(zip(("x", "y", "z"), LEFT_READY)),
                         "travel_tcp_z_mm": TRAVEL_Z, "gripper_tcp_z_mm": GRIPPER_TCP_Z,
                         "tag_offset_z_applied": False},
        "frame": {key: value for key, value in frame.items() if not key.endswith("monotonic")},
        "model": model,
        "images": images,
        "cups": cups,
        "suppressed_base_detections": suppressed,   # ghost bases merged into a real one
        "tray": tray or None,                       # for the 3D view
    }


# ==== duplicate bases ====
# One real cup is sometimes detected as 2-3 CUP BASEs (2026-12-15): the camera sees the
# upside-down cup at an angle and the model also calls the rim a base. The ghosts had lower
# confidence and either covered most of the real base (93 %) or were the rim: in the same CUP
# box, much lower (z 47-100 vs 123-131 mm). Two real cups cannot overlap by half (touching
# cups: 3 %), and real neighbours have their own CUP box at a similar height, so they are kept.
DUPLICATE_OVERLAP = 0.5           # base circles overlapping more than this (of the smaller): one cup (user)
DUPLICATE_BASE_MM = 30.0          # only without diameters: centres closer than this: one cup
DUPLICATE_LOWER_MM = 15.0         # same CUP box and this much lower than the kept base: the rim
DUPLICATE_DIAMETER_MM = 12.0      # same CUP box and diameter this far off the kept base: not a base


def _merge_duplicate_bases(entries):
    """(kept entries, suppressed list). entries are sorted by confidence, highest first; each
    base is dropped if it overlaps a kept base by more than half (any CUP box), or, in the same
    CUP box as a kept base, is much lower (the rim) or the wrong size. Others are kept."""
    kept, suppressed = [], []
    for entry in entries:
        base, parent = entry[0], entry[1]
        for other in kept:
            reason = _duplicate_reason(base, other[0], same_box=parent is not None and other[1] is parent)
            if reason:
                suppressed.append({"detection_id": base.get("detection_id"),
                                   "kept_detection_id": other[0].get("detection_id"),
                                   "confidence": measurement(base.get("confidence")),
                                   "reason": reason})
                break
        else:
            kept.append(entry)
    return kept, suppressed


def base_overlap(base, kept):
    """Share of the smaller base circle covered by the other (0..1), None without data."""
    values = [measurement(point.get(key)) for point in (base, kept)
              for key in ("robot_x_mm", "robot_y_mm", "diameter_mm")]
    if None in values:
        return None
    x1, y1, d1, x2, y2, d2 = values
    r1, r2 = d1 / 2, d2 / 2
    if r1 <= 0 or r2 <= 0:
        return None
    d = math.hypot(x1 - x2, y1 - y2)
    if d >= r1 + r2:
        return 0.0
    if d <= abs(r1 - r2):
        return 1.0
    area = (r1 * r1 * math.acos((d * d + r1 * r1 - r2 * r2) / (2 * d * r1))
            + r2 * r2 * math.acos((d * d + r2 * r2 - r1 * r1) / (2 * d * r2))
            - 0.5 * math.sqrt((-d + r1 + r2) * (d + r1 - r2) * (d - r1 + r2) * (d + r1 + r2)))
    return area / (math.pi * min(r1, r2) ** 2)


def _duplicate_reason(base, kept, *, same_box):
    """Why base is the same cup as the (more confident) kept base, or None."""
    def value(point, key):
        return measurement(point.get(key))
    overlap = base_overlap(base, kept)
    if overlap is not None:
        if overlap > DUPLICATE_OVERLAP:
            return "overlapping_base"
    elif same_box:
        x, y, kx, ky = (value(base, "robot_x_mm"), value(base, "robot_y_mm"),
                        value(kept, "robot_x_mm"), value(kept, "robot_y_mm"))
        if None not in (x, y, kx, ky) and math.hypot(x - kx, y - ky) < DUPLICATE_BASE_MM:
            return "overlapping_base"
    if not same_box:
        return None
    z, kz = value(base, "robot_z_mm"), value(kept, "robot_z_mm")
    if None not in (z, kz) and kz - z > DUPLICATE_LOWER_MM:
        return "rim_below_base"
    d, kd = value(base, "diameter_mm"), value(kept, "diameter_mm")
    if None not in (d, kd) and abs(d - kd) > DUPLICATE_DIAMETER_MM:
        return "wrong_size"
    return None


# On Windows, os.replace fails with "Access is denied" (WinError 5) or
# "being used by another process" (WinError 32) while any other program has the
# target open for a moment: Defender scanning the file just written, the search
# indexer, a sync client or an editor. The recovery journal is rewritten on
# every robot step, so over a long run one write eventually hits such a moment.
# Retry briefly; a lock that outlasts REPLACE_RETRY_SECONDS still raises.
REPLACE_RETRY_SECONDS = 2.0
_RETRY_REPLACE = os.name == "nt"


def _replace(source, target):
    deadline, wait = time.monotonic() + REPLACE_RETRY_SECONDS, 0.01
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if not _RETRY_REPLACE or time.monotonic() + wait > deadline:
                raise
            time.sleep(wait)
            wait = min(wait * 2, 0.25)


def atomic_json(path, value):
    """Readers see either the previous complete document or the next one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix="." + path.name, suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            json.dump(value, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def save_inventory(directory, inventory, *, latest=True):
    directory = Path(directory)
    atomic_json(directory / f"cups_{inventory['capture']}.json", inventory)
    if latest:
        atomic_json(directory / "cups.json", inventory)


def selected_cup(inventory, capture_id, cup_id):
    if inventory is None or inventory["capture"] != capture_id:
        raise SelectionError("Capture ID is not the active scan. Run scan and list again.")
    if type(cup_id) is not int or cup_id < 1:
        raise SelectionError("Cup ID must be a positive integer, e.g. goto 2.")
    matches = [cup for cup in inventory["cups"] if cup["id"] == cup_id]
    if len(matches) != 1:
        raise SelectionError(f"Cup {cup_id} is not in this scan. Use list.")
    cup = matches[0]
    reason = cup.get("blocked_reason") or position_problem(cup, inventory.get("tag_offset_mm", (0, 0, 0)))
    if not cup.get("selectable") or reason:
        raise SelectionError(f"Cup {cup_id} is blocked: {reason or 'not selectable'}.")
    return cup


def match_observation(original, fresh_cups, max_distance_mm, max_distance_px, *, tag_offset=(0, 0, 0)):
    """Conservative spatial association for a stationary scene, not object tracking."""
    candidates = []
    for cup in fresh_cups:
        if (not all(finite_number(cup.get(axis)) for axis in ("x", "y", "z"))
                or not all(finite_number(cup.get("pixel", {}).get(axis)) for axis in ("u", "v"))):
            continue
        distance = math.dist([original[a] for a in ("x", "y", "z")],
                             [cup[a] for a in ("x", "y", "z")])
        pixels = math.dist([original["pixel"][a] for a in ("u", "v")],
                           [cup["pixel"][a] for a in ("u", "v")])
        if distance <= max_distance_mm and pixels <= max_distance_px:
            candidates.append(cup)
    if len(candidates) != 1:
        raise SelectionError("Selected cup moved, disappeared, or has an ambiguous match. Run scan again.")
    cup = candidates[0]
    reason = cup.get("blocked_reason") or position_problem(cup, tag_offset)
    if not cup["selectable"] or reason:
        raise SelectionError(f"Fresh observation is blocked: {reason}.")
    return cup


def hover_moves(cup, *, tag_offset=(0, 0, 0), speed=50):
    """Two POST /robot/rws/move bodies: LEFT_READY, then above the selected cup.

    The saved camera-to-robot coordinates are unchanged. As in Arm.goto, only
    tag_offset X/Y are applied. TCP Z is fixed at 250 mm, flange Z at 409 mm;
    the recorded tag_offset Z deliberately has no effect on these moves.
    This plan neither opens/closes the gripper nor descends to pick the cup.
    """
    if not finite_number(speed) or not 1 <= speed <= 1500:
        raise SelectionError("speed must be a finite number from 1 to 1500 mm/s")
    reason = position_problem(cup, tag_offset) or _flange_problem(LEFT_READY)
    if reason:
        raise SelectionError(reason)
    hover = _hover_target(cup, tag_offset)["flange_mm"]
    targets = [dict(zip(("x", "y", "z"), LEFT_READY)), hover]
    return [{**target, **dict(zip(("rx", "ry", "rz"), LEFT_DOWN)),
             "arm": "left", "speed": speed, "acceleration": 100, "ramp": 100,
             "wait": True} for target in targets]
