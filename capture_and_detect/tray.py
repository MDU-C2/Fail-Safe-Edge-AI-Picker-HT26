"""The dishwasher tray on the pick area (tray.json): its walls and pin rows, and the grip rule
they give a cup.

Rules (used by pick_order.set_web_grips):
    pins: the cup base centre is on a pin row (within half_width_mm + PIN_ZONE_PAD_MM of the
          row's centre line) -> the jaws close ACROSS the row, so they go down between the
          pins and not on them (pin rows run along robot X, so jaws along Y, about rz 270).
    edge: the cup base centre is within EDGE_ZONE_MM of a tray wall -> the jaws close
          PARALLEL to that wall, so no jaw goes down next to the wall.
    The pin rule wins when both apply. The search may turn ANGLE_TOLERANCE_DEG either way
    to clear neighbours.

Angles as in pick_order: 0 = jaws along robot X, counter-clockwise seen from above, -90..89.
"""

import json
import math
from pathlib import Path

TRAY_FILE = Path(__file__).resolve().parent / "tray.json"
PIN_ZONE_PAD_MM = 10.0        # pin zone = pin row half width + this, each side
EDGE_ZONE_MM = 90.0           # cup centre this close to a wall = "close to the edge"
ANGLE_TOLERANCE_DEG = 10.0    # the jaws may turn this much away from the rule's angle


def load_tray(path=TRAY_FILE):
    """tray.json as a dict, or None when there is no tray file."""
    try:
        with open(path, encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return None


def walls(tray):
    """Tray walls as segments ((x1, y1), (x2, y2)) for pick_order.clearance."""
    if not tray:
        return ()
    corners = [tuple(c) for c in tray["corners"]]
    return tuple((corners[i], corners[(i + 1) % len(corners)]) for i in range(len(corners)))


def _axis_angle(start, end):
    """Direction of a segment as a jaw axis angle, -90..89."""
    angle = math.degrees(math.atan2(end[1] - start[1], end[0] - start[0]))
    return (angle + 90) % 180 - 90


def _distance(point, start, end):
    """Distance from point to the segment start-end (mm)."""
    (px, py), (x1, y1), (x2, y2) = point, start, end
    dx, dy = x2 - x1, y2 - y1
    length2 = dx * dx + dy * dy
    s = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length2))
    return math.hypot(px - (x1 + s * dx), py - (y1 + s * dy))


def grip_rule(cup, tray):
    """{"rule": "pins"|"edge", "angle", "tolerance"} for this cup, or None (no rule)."""
    if not tray:
        return None
    point = (cup["x"], cup["y"])
    for row in tray.get("pin_rows", ()):
        if _distance(point, row["start"], row["end"]) <= row["half_width_mm"] + PIN_ZONE_PAD_MM:
            across = _axis_angle(row["start"], row["end"]) + 90
            return {"rule": "pins", "angle": (across + 90) % 180 - 90, "tolerance": ANGLE_TOLERANCE_DEG}
    near = min(((_distance(point, a, b), a, b) for a, b in walls(tray)), default=None)
    if near and near[0] <= EDGE_ZONE_MM:
        return {"rule": "edge", "angle": _axis_angle(near[1], near[2]), "tolerance": ANGLE_TOLERANCE_DEG}
    return None
