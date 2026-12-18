"""Which cup to pick next, and at which gripper angle, so the jaws do not hit what is around it.

Pick order (next_cup)
    Every cup base gets a circle of CUP_RADIUS_MM around its centre (x, y). Two cups are
    neighbours when their circles overlap, i.e. their centres are closer than 2 * CUP_RADIUS_MM.
    The next cup is the "waiting" cup with the fewest neighbours still on the table; on a tie
    the earlier one in the list wins (the most certain detection, see find_cups).

Orientation (grip_angle) and both together (next_cup_and_grip)
    The requested cup diameter + margin is converted to the measured 75..125 mm jaw gap,
    including actuator rounding. Unknown diameter keeps the full 125 mm opening. The jaws sit
    on opposite sides of the cup along that axis. For every angle from -90 to +89 degrees (1 degree steps; the jaws are
    interchangeable, so this covers all 360) the clearance is the smallest gap between a jaw and
    an obstacle:
        other cup:  distance(jaw, other cup's base centre) - other cup's radius - jaw radius
        tray edge:  distance(jaw, edge line, on the cup's side) - jaw radius
    The angle with the largest clearance wins (on a tie: the one closest to the preferred angle,
    the handle angle or 0). A handle angle is kept when it is safe. When no angle is safe at the
    full opening, the opening is made smaller, down to MIN_MARGIN_MM. clearance < 0 at every
    angle and opening = no safe grip: pick another cup first.
    next_cup_and_grip: fewest neighbours first, then the larger clearance, then list order;
    cups with no safe grip are skipped.

Angles: axis angle 0 = jaws close along robot X (LEFT_DOWN, rz 180), counter-clockwise seen
from above, as in set_grip_rotation in capture_and_detect.py; rz = LEFT_DOWN_RZ + angle.

Web app: cup_commands.py sorts with sort_fewest_neighbours; cup_inventory.build_inventory
calls set_web_grips, which sets each cup's rz and aperture from grip_angle.
"""

import math

CUP_RADIUS_MM = 50.0              # 5 cm around each cup base (neighbour count)

LEFT_DOWN_RZ = 180.0              # rz of LEFT_DOWN in capture_and_detect.py: jaws along robot X
RZ_MIN = 120.0                    # below this the left wrist runs out of twist (rz 93 at (547, 223) failed,
                                  # 2026-12-02); the same jaw line + 180 (e.g. 273) is used instead
MAX_MARGIN_MM = 40.0              # preferred opening = measured diameter + 40 mm; reduce in tight scenes
MIN_MARGIN_MM = 10.0              # smallest opening tried in a tight spot
MARGIN_STEP_MM = 5.0
JAW_RADIUS_MM = 10.0              # a jaw seen from above, as a circle (finger about 20 mm wide) - MEASURE
TAPER_MM = 10.0                   # other cups are wider at jaw height than at the base - MEASURE
PIN_RADIUS_MM = 3.0               # a tray pin head seen from above (wire + a little) - MEASURE
PIN_PRIORITY_TOL_MM = 2.0         # near pins: only angles within this of the most pin-clear one
PIN_NEAR_MM = 20.0                # pins this close to a jaw at some angle: pins-first angle (2026-12-15)
DEFAULT_DIAMETER_MM = 75.0        # when a cup has no measured diameter
ANGLE_STEP_DEG = 1
MIN_GAP_MM = 5.0                  # a grip is safe when every gap is at least this
LEFT_GAP_CLOSED = 75.0            # measured jaw gap at actuator position 0
LEFT_GRIPPER_MAX_POSITION = 25.0
LEFT_GAP_PER_POSITION = 2.0


def left_gripper_position(aperture):
    """The actual 0..25 mm actuator command for a requested jaw gap."""
    if aperture is None:
        return LEFT_GRIPPER_MAX_POSITION
    try:
        valid = (isinstance(aperture, (int, float)) and not isinstance(aperture, bool)
                 and math.isfinite(aperture))
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError("Cup aperture must be a finite width or unknown")
    return round(min(max((aperture - LEFT_GAP_CLOSED) / LEFT_GAP_PER_POSITION, 0),
                     LEFT_GRIPPER_MAX_POSITION), 1)


def left_gripper_gap(aperture):
    """Jaw gap after actuator clamping/rounding; unknown diameter fully opens."""
    return round(LEFT_GAP_CLOSED + LEFT_GAP_PER_POSITION * left_gripper_position(aperture), 1)


# ==== pick order ====

def count_neighbours(cup, cups, radius_mm=CUP_RADIUS_MM):
    """Number of other cups still on the table (not placed) whose circle overlaps this one."""
    return sum(1 for other in cups
               if other is not cup and other["status"] != "placed"
               and math.hypot(cup["x"] - other["x"], cup["y"] - other["y"]) < 2 * radius_mm)


def next_cup(cups, radius_mm=CUP_RADIUS_MM):
    """The waiting cup with the fewest neighbours, or None if no cup is waiting."""
    waiting = [c for c in cups if c["status"] == "waiting"]
    if not waiting:
        return None
    return min(waiting, key=lambda c: count_neighbours(c, cups, radius_mm))   # min keeps list order on ties


GONE_STATUSES = ("placed", "replaced")             # web app: these cups are no longer on the table


def _on_table(cup):
    """A cup still standing in the source area, with a usable robot x and y."""
    x, y = cup.get("x"), cup.get("y")
    return (cup.get("status") not in GONE_STATUSES and not cup.get("placement_location_ids")
            and isinstance(x, (int, float)) and isinstance(y, (int, float))
            and math.isfinite(x) and math.isfinite(y))


def web_neighbours(cup, cups, radius_mm=CUP_RADIUS_MM):
    """count_neighbours for the web app's inventory cups (other statuses, x/y may be missing)."""
    if not _on_table(cup):
        return 0
    return sum(1 for other in cups
               if other is not cup and _on_table(other)
               and math.hypot(cup["x"] - other["x"], cup["y"] - other["y"]) < 2 * radius_mm)


def sort_fewest_neighbours(candidates, cups, radius_mm=CUP_RADIUS_MM):
    """Web app (cup_commands.py): the pickable candidates, fewest neighbours first, then the
    most certain (confidence), then the lowest id. Neighbours are counted among all cups
    still on the table (cups), not only the candidates. Sorts the list in place."""
    candidates.sort(key=lambda cup: (web_neighbours(cup, cups, radius_mm),
                                     -(cup.get("confidence") or 0), cup["id"]))
    return candidates


# ==== orientation ====

def _measured_diameter(cup):
    d = cup.get("diameter")
    try:
        if isinstance(d, (int, float)) and not isinstance(d, bool) and math.isfinite(d) and d > 0:
            return float(d)
    except OverflowError:
        pass
    return None


def _diameter(cup):
    return _measured_diameter(cup) or DEFAULT_DIAMETER_MM


def _requested_aperture(cup, margin):
    diameter = _measured_diameter(cup)
    return round(diameter + margin, 1) if diameter is not None else None


def _wall_lines(cup, walls):
    """Each wall ((x1, y1), (x2, y2)) as (a, b, c) with a*x + b*y + c = signed distance,
    positive on the cup's side."""
    lines = []
    for (x1, y1), (x2, y2) in walls:
        length = math.hypot(x2 - x1, y2 - y1)
        if length == 0:
            continue
        a, b = -(y2 - y1) / length, (x2 - x1) / length
        c = -(a * x1 + b * y1)
        if a * cup["x"] + b * cup["y"] + c < 0:       # flip so the cup's side is positive
            a, b, c = -a, -b, -c
        lines.append((a, b, c))
    return lines


def clearance(cup, cups, angle_deg, margin_mm=MAX_MARGIN_MM, walls=(), pins=()):
    """Smallest gap (mm) between either jaw and another cup still on the table, a tray edge
    or a tray pin head (pins: (x, y) points), using the physically commanded gap, including
    stroke limits and rounding."""
    opening = left_gripper_gap(_requested_aperture(cup, margin_mm))
    reach = opening / 2 + JAW_RADIUS_MM      # cup centre -> jaw centre
    t = math.radians(angle_deg)
    others = [o for o in cups if o is not cup and o["status"] != "placed"]
    lines = _wall_lines(cup, walls)
    gap = math.inf
    for side in (1, -1):
        jx = cup["x"] + side * reach * math.cos(t)
        jy = cup["y"] + side * reach * math.sin(t)
        for o in others:
            gap = min(gap, math.hypot(jx - o["x"], jy - o["y"])
                      - (_diameter(o) + TAPER_MM) / 2 - JAW_RADIUS_MM)
        for a, b, c in lines:
            gap = min(gap, a * jx + b * jy + c - JAW_RADIUS_MM)
        for px, py in pins:
            gap = min(gap, math.hypot(jx - px, jy - py) - PIN_RADIUS_MM - JAW_RADIUS_MM)
    return gap


def _angle_gap(a, b):
    """Difference between two jaw axis angles (degrees, the jaws are interchangeable): 0..90."""
    d = abs(a - b) % 180
    return min(d, 180 - d)


def grip_angle(cup, cups, walls=(), preferred_deg=None, allowed=None, pins=()):
    """Best jaw axis angle for this cup.

    Returns {"angle", "rz", "clearance", "margin", "safe"}: angle in -90..89 degrees,
    rz = LEFT_DOWN_RZ + angle, clearance in mm at that margin. "safe" is False when no angle
    clears by MIN_GAP_MM even at MIN_MARGIN_MM, or the actual opening cannot fit the measured
    cup with MIN_MARGIN_MM; then no pick may use the returned angle/opening.
    preferred_deg: kept when safe (e.g. the handle angle), else the tie-breaker; default 0.
    allowed: (angle, tolerance) from tray.grip_rule - only angles within tolerance of it are
    tried (pins: across the row, edge: parallel to the wall); a preferred angle outside it is
    replaced by the rule's angle.
    pins: tray pin heads (x, y), obstacles for the jaws like the walls."""
    if preferred_deg is None:
        preferred_deg = 0.0
    preferred_deg = (preferred_deg + 90) % 180 - 90
    angles = range(-90, 90, ANGLE_STEP_DEG)
    if allowed is not None:
        centre, tolerance = allowed
        angles = [a for a in angles if _angle_gap(a, centre) <= tolerance]
        if _angle_gap(preferred_deg, centre) > tolerance:
            preferred_deg = round((centre + 90) % 180 - 90)
    # Pins first (user, 2026-12-15): with pins near the jaws (some angle within PIN_NEAR_MM),
    # avoiding the pins is the priority: the jaws take the angle farthest from the pins (within
    # PIN_PRIORITY_TOL_MM) and the neighbouring cups only turn them a bit among those angles.
    # Only when that is not safe for the cups, any angle that clears pins AND cups is used.
    if pins and any(clearance(cup, (), a, MAX_MARGIN_MM, (), pins) < PIN_NEAR_MM for a in angles):
        best = _search_angle(cup, cups, walls, pins, angles, preferred_deg, pins_first=True)
        if best[1] < MIN_GAP_MM:
            other = _search_angle(cup, cups, walls, pins, angles, preferred_deg, pins_first=False)
            if other[1] >= MIN_GAP_MM:             # only a fully safe one; else the pins still win
                best = other
    else:
        best = _search_angle(cup, cups, walls, pins, angles, preferred_deg, pins_first=False)
    angle, gap, margin = best
    gap = min(gap, 999.0)                          # nothing around it: no infinity in cups.json
    diameter = _measured_diameter(cup)
    opening = left_gripper_gap(_requested_aperture(cup, margin))
    fits = diameter is None or opening - diameter >= MIN_MARGIN_MM
    return {"angle": float(angle), "rz": wrist_rz(angle),
            "clearance": round(gap, 1), "margin": margin, "safe": fits and gap >= MIN_GAP_MM}


def _search_angle(cup, cups, walls, pins, angles, preferred_deg, *, pins_first):
    """(angle, clearance, margin): the opening shrinks from MAX_MARGIN_MM until an angle clears
    by MIN_GAP_MM, else the best seen. pins_first: only angles within PIN_PRIORITY_TOL_MM of
    the most pin-clear one are tried (the preferred angle is not kept for its own sake)."""
    best = None
    margin = MAX_MARGIN_MM
    while margin >= MIN_MARGIN_MM - 1e-9:
        if not pins_first and clearance(cup, cups, preferred_deg, margin, walls, pins) >= MIN_GAP_MM:
            return preferred_deg, clearance(cup, cups, preferred_deg, margin, walls, pins), margin
        gaps = [(clearance(cup, (), a, margin, walls, pins) if pins_first else 0.0,
                 clearance(cup, cups, a, margin, walls, pins), a) for a in angles]
        if pins_first:
            far = max(p for p, _, _ in gaps)
            gaps = [g for g in gaps if g[0] >= far - PIN_PRIORITY_TOL_MM]
        top = max(g for _, g, _ in gaps)
        angle = min((a for _, g, a in gaps if g >= top - 1e-6), key=lambda a: _angle_gap(a, preferred_deg))
        if best is None or top > best[1]:
            best = (angle, top, margin)
        if top >= MIN_GAP_MM:
            return angle, top, margin
        margin -= MARGIN_STEP_MM
    return best


def wrist_rz(angle):
    """rz for a jaw axis angle. The jaws are interchangeable, so rz and rz + 180 give the same grip;
    below RZ_MIN the other side is used, where the left wrist still has room to twist."""
    rz = LEFT_DOWN_RZ + angle
    if rz < RZ_MIN:
        rz += 180
    return round(rz, 1)


def _preferred(cup):
    """Handle angle from set_grip_rotation (cup["rz"] when the cup has a handle), else None."""
    if cup.get("has_handle") and cup.get("rz") is not None:
        return cup["rz"] - LEFT_DOWN_RZ
    return None


def set_web_grips(cups, walls=(), tray=None):
    """Web app (cup_inventory.build_inventory): gripper rotation and opening for every cup.

    Turns the jaws away from the neighbours (the handle angle is kept when it is safe) and
    opens them to diameter + margin (smaller in a tight spot). Sets cup["rz"],
    cup["aperture"] (None stays None = fully open), cup["grip_clearance"], cup["grip_safe"],
    cup["grip_rule"] ("pins", "edge" or None).
    tray (tray.json): its walls and the pin heads outside the cup's base are obstacles for
    the jaws (a pin under the cup is not: the pins rule turns the jaws across its row), and
    tray.grip_rule limits the angle on a pin (jaws across the row) or near a wall (parallel)."""
    from tray import grip_rule, pin_heads, pins_under, walls as tray_walls
    walls = tuple(walls) + tray_walls(tray)
    pins = pin_heads(tray)
    on_table = [cup for cup in cups if _on_table(cup)]
    for cup in on_table:
        cup["neighbour_count"] = web_neighbours(cup, on_table)
        rule = grip_rule(cup, tray)
        allowed = (rule["angle"], rule["tolerance"]) if rule else None
        under = {tuple(map(float, pin)) for _, pin in pins_under(cup, tray)} if tray else set()
        grip = grip_angle(cup, on_table, walls, _preferred(cup), allowed,
                          [pin for pin in pins if pin not in under])
        cup["grip_rule"] = rule["rule"] if rule else None
        cup["rz"] = grip["rz"]
        cup["aperture"] = _requested_aperture(cup, grip["margin"])
        cup["grip_clearance"] = grip["clearance"]
        cup["grip_safe"] = grip["safe"]


# ==== both ====

def next_cup_and_grip(cups, walls=(), radius_mm=CUP_RADIUS_MM):
    """(cup, grip) for the next cup to pick, or (None, None).

    Fewest neighbours first, then the larger clearance, then list order (most certain);
    cups with no safe grip are skipped. grip is grip_angle()'s dict; the caller sets
    cup["rz"] = grip["rz"] and opens the jaws to diameter + grip["margin"]."""
    options = []
    for i, cup in enumerate(cups):
        if cup["status"] != "waiting":
            continue
        grip = grip_angle(cup, cups, walls, _preferred(cup))
        if grip["safe"]:
            options.append((count_neighbours(cup, cups, radius_mm), -grip["clearance"], i, cup, grip))
    if not options:
        return None, None
    _, _, _, cup, grip = min(options, key=lambda o: o[:3])
    return cup, grip
