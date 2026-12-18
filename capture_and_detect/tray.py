"""The dishwasher tray on the pick area (tray.json): its walls and measured pin heads, and the
grip rule they give a cup.

Rules (used by pick_order.set_web_grips):
    pins: a measured pin head is inside the cup's base circle, checked a bit smaller than the
          base (diameter - PIN_BASE_SHRINK_MM), so a pin just touching the rim does not count
          -> the jaws close ACROSS that pin row, so they go down between the pins and not on
          them (pin rows run along robot X, so jaws along Y, about rz 270).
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
PIN_BASE_SHRINK_MM = 4.0      # base circle checked this much smaller in diameter (50 mm base -> 46 mm)
DEFAULT_BASE_DIAMETER_MM = 55.0   # when a cup has no measured base diameter
EDGE_ZONE_MM = 90.0           # cup centre this close to a wall = "close to the edge"
ANGLE_TOLERANCE_DEG = 60.0    # the jaws may turn this much away from the rule's angle (was 10; 2026-12-15: diagonal grips between packed cups; every pin head is still checked)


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


def pin_heads(tray):
    """Every measured pin head (x, y), the jaws' obstacles in pick_order.clearance."""
    if not tray:
        return ()
    return tuple((float(p[0]), float(p[1])) for row in tray.get("pin_rows", ()) for p in row.get("pins", ()))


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


def pins_under(cup, tray):
    """(row, pin) pairs whose pin head is inside the cup's (shrunk) base circle."""
    diameter = cup.get("diameter") or DEFAULT_BASE_DIAMETER_MM
    radius = max(0.0, (diameter - PIN_BASE_SHRINK_MM) / 2)
    return [(row, pin) for row in tray.get("pin_rows", ()) for pin in row.get("pins", ())
            if math.hypot(cup["x"] - pin[0], cup["y"] - pin[1]) < radius]


def grip_rule(cup, tray):
    """{"rule": "pins"|"edge", "angle", "tolerance"} for this cup, or None (no rule)."""
    if not tray:
        return None
    point = (cup["x"], cup["y"])
    under = pins_under(cup, tray)
    if under:
        row, pin = min(under, key=lambda item: math.hypot(point[0] - item[1][0], point[1] - item[1][1]))
        pins = row["pins"]
        across = _axis_angle(pins[0], pins[-1]) + 90 if len(pins) > 1 else 90
        return {"rule": "pins", "angle": (across + 90) % 180 - 90, "tolerance": ANGLE_TOLERANCE_DEG}
    near = min(((_distance(point, a, b), a, b) for a, b in walls(tray)), default=None)
    if near and near[0] <= EDGE_ZONE_MM:
        return {"rule": "edge", "angle": _axis_angle(near[1], near[2]), "tolerance": ANGLE_TOLERANCE_DEG}
    return None
