"""Report figures (top view of the dishwasher tray): cup distances, handle grip, pins.

The scenes are made up, but every grip angle and gap shown is computed by pick_order.py
(grip_angle, clearance), so the figures follow the real rules.
Run from capture_and_detect/:  python report_figures/make_report_figures.py
"""
import math
import os
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import transforms
from matplotlib.patches import Circle, FancyArrowPatch, FancyBboxPatch, Polygon, Wedge, Arc

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import pick_order as po  # noqa: E402

# ---- plot frame: seen from above, robot X up, robot Y to the left -> u = -Y, v = X ----
def to_robot(u, v):
    return v, -u


def axis_dir(angle_deg):
    """Code jaw angle (0 = along robot X, CCW from above) as a plot direction."""
    a = math.radians(angle_deg)
    return -math.sin(a), math.cos(a)


INK = "#2b2f36"
BLUE = "#2f6db5"
RED = "#c0392b"
GREEN = "#2e8b57"
ORANGE = "#d9822b"
TRAY = "#eef0f3"
WIRE = "#d3d8df"
CUP_COLOURS = ["#f4efe6", "#dce8f2", "#e2ecdf", "#f3e3e0", "#ece6f3", "#f6ecd2"]
RIM_EXTRA = 13          # rim radius - base radius (upside-down cup, seen from above)


def shade(hex_colour, f):
    h = hex_colour.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(c * f))) for c in (r, g, b))


def draw_tray(ax, xlim, ylim, rows=(), pitch=20):
    ax.set_facecolor(TRAY)
    for x in range(int(xlim[0]) // 25 * 25, int(xlim[1]) + 25, 25):
        ax.plot([x, x], ylim, color=WIRE, lw=0.6, zorder=0)
    for y in range(int(ylim[0]) // 25 * 25, int(ylim[1]) + 25, 25):
        ax.plot(xlim, [y, y], color=WIRE, lw=0.6, zorder=0)
    pins = []
    for u in rows:
        ax.plot([u, u], ylim, color="#a9b0ba", lw=2.2, zorder=1, solid_capstyle="butt")
        v = ylim[0] + 5
        while v < ylim[1]:
            pins.append((u, v))
            v += pitch
    for u, v in pins:
        ax.add_patch(Circle((u + 1.2, v - 1.2), 3.2, fc="black", alpha=0.18, ec="none", zorder=1))
        ax.add_patch(Circle((u, v), 3.0, fc="#8d96a3", ec="#5c6470", lw=0.8, zorder=1))
        ax.add_patch(Circle((u - 0.8, v + 0.8), 1.0, fc="white", alpha=0.7, ec="none", zorder=1))
    ax.set_xlim(*xlim)
    ax.set_ylim(*ylim)
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    for s in ax.spines.values():
        s.set_color("#9aa3ad")
    return pins


def hidden_pins(ax, pins, cups):
    """Pins under a cup, drawn faintly on top so the reader sees them."""
    for u, v in pins:
        for c in cups:
            if math.hypot(u - c["u"], v - c["v"]) < c["d"] / 2 + RIM_EXTRA:
                ax.add_patch(Circle((u, v), 3.0, fc="none", ec="#5c6470", lw=0.8, ls=(0, (2, 1.5)),
                                    zorder=8))
                break


def draw_cup(ax, c, highlight=False, label=None, z=3):
    u, v, d = c["u"], c["v"], c["d"]
    rb, rr = d / 2, d / 2 + RIM_EXTRA
    col = c.get("colour", CUP_COLOURS[0])
    if c.get("handle") is not None:
        hu, hv = axis_dir(c["handle"])
        pu, pv = -hv, hu
        r0, r1, w = rr - 6, rr + 15, 5
        pts = [(u + hu * r0 + pu * w, v + hv * r0 + pv * w), (u + hu * r1 + pu * w, v + hv * r1 + pv * w),
               (u + hu * r1 - pu * w, v + hv * r1 - pv * w), (u + hu * r0 - pu * w, v + hv * r0 - pv * w)]
        ax.add_patch(Polygon(pts, closed=True, fc=shade(col, 0.88), ec=shade(col, 0.6), lw=1, zorder=z))
        ax.add_patch(Circle((u + hu * r1, v + hv * r1), w, fc=shade(col, 0.88), ec=shade(col, 0.6),
                            lw=1, zorder=z))
        ax.plot([u + hu * (rr + 1), u + hu * (r1 - 1)], [v + hv * (rr + 1), v + hv * (r1 - 1)],
                color=shade(col, 0.55), lw=1.6, solid_capstyle="round", zorder=z)
    ax.add_patch(Circle((u + 2.5, v - 2.5), rr + 1, fc="black", alpha=0.13, ec="none", zorder=z))
    n = 10
    for i in range(n):
        r = rr - (rr - rb) * i / n
        ax.add_patch(Circle((u, v), r, fc=shade(col, 0.80 + 0.17 * i / n), ec="none", zorder=z))
    ax.add_patch(Circle((u, v), rr, fc="none", ec=shade(col, 0.55), lw=1.1, zorder=z))
    ax.add_patch(Circle((u, v), rb, fc=shade(col, 1.03), ec=shade(col, 0.65), lw=1.0, zorder=z))
    ax.add_patch(Circle((u, v), rb - 4, fc="none", ec=shade(col, 0.78), lw=1.0, zorder=z))
    ax.add_patch(Circle((u - rb * 0.3, v + rb * 0.3), rb * 0.35, fc="white", alpha=0.35, ec="none", zorder=z))
    if highlight:
        ax.add_patch(Circle((u, v), rr + 2.5, fc="none", ec=BLUE, lw=2.4, zorder=z))
    ax.plot(u, v, marker="+", color=INK, ms=7, mew=1.2, zorder=z)
    if label:
        ax.text(u, v - rb * 0.55, label, ha="center", va="center", fontsize=9, color=INK,
                weight="bold", zorder=z)


def draw_jaws(ax, c, angle, reach, colour=INK, ghost=False, z=9):
    du, dv = axis_dir(angle)
    rot = math.degrees(math.atan2(dv, du))
    for s in (1, -1):
        ju, jv = c["u"] + s * reach * du, c["v"] + s * reach * dv
        t = transforms.Affine2D().rotate_deg_around(ju, jv, rot) + ax.transData
        box = FancyBboxPatch((ju - 6, jv - 10), 12, 20, boxstyle="round,pad=0,rounding_size=3",
                             fc="none" if ghost else colour, ec=colour, lw=1.6,
                             ls="--" if ghost else "-", alpha=1.0, zorder=z, transform=t)
        ax.add_patch(box)
        if not ghost:
            t2 = transforms.Affine2D().rotate_deg_around(ju, jv, rot) + ax.transData
            ax.add_patch(FancyBboxPatch((ju - 4.5 * s - 1.2, jv - 8), 2.4, 16,
                                        boxstyle="round,pad=0,rounding_size=1", fc="#9aa3ad",
                                        ec="none", zorder=z, transform=t2))
    ax.plot([c["u"] - reach * du, c["u"] + reach * du], [c["v"] - reach * dv, c["v"] + reach * dv],
            color=colour, lw=1.3, ls="--" if ghost else ":", zorder=z - 1)


def arrow(ax, p, q, colour, text=None, off=(0, 0), fs=8.5, z=12):
    ax.add_patch(FancyArrowPatch(p, q, arrowstyle="<|-|>", mutation_scale=9, color=colour, lw=1.3,
                                 zorder=z, shrinkA=0, shrinkB=0))
    if text:
        ax.text((p[0] + q[0]) / 2 + off[0], (p[1] + q[1]) / 2 + off[1], text, color=colour,
                fontsize=fs, ha="center", va="center", zorder=z,
                bbox=dict(fc="white", ec="none", pad=1.2, alpha=0.9))


def note(ax, x, y, text, va="top", ha="left"):
    ax.text(x, y, text, fontsize=8.5, va=va, ha=ha, color=INK, zorder=20,
            bbox=dict(fc="white", ec="#9aa3ad", boxstyle="round,pad=0.4"))


def compass(ax, u, v):
    ax.annotate("", xy=(u, v + 22), xytext=(u, v), arrowprops=dict(arrowstyle="-|>", color=INK, lw=1.2),
                zorder=20)
    ax.annotate("", xy=(u - 22, v), xytext=(u, v), arrowprops=dict(arrowstyle="-|>", color=INK, lw=1.2),
                zorder=20)
    ax.text(u + 3, v + 24, "X", fontsize=8, color=INK, zorder=20)
    ax.text(u - 30, v - 2, "Y", fontsize=8, color=INK, zorder=20, va="center")
    ax.plot([u - 10, u + 40], [v - 14, v - 14], color=INK, lw=2, zorder=20)
    ax.text(u + 15, v - 20, "50 mm", fontsize=7.5, ha="center", va="top", color=INK, zorder=20)


# ---- bridge to pick_order ----
def robot_cup(c):
    x, y = to_robot(c["u"], c["v"])
    return {"x": x, "y": y, "diameter": c["d"], "status": "waiting"}


def robot_pins(pins):
    return [to_robot(u, v) for u, v in pins]


def grip(c, cups, pins=(), preferred=None, allowed=None):
    rc = robot_cup(c)
    others = [rc] + [robot_cup(o) for o in cups if o is not c]
    g = po.grip_angle(rc, others, (), preferred_deg=preferred, allowed=allowed, pins=robot_pins(pins))
    opening = po.left_gripper_gap(po._requested_aperture(rc, g["margin"]))
    g["reach"] = opening / 2 + po.JAW_RADIUS_MM
    g["opening"] = opening
    return g


def jaw_gaps(c, cups, pins, angle, reach):
    """For each jaw: (gap, jaw point, obstacle point) to its nearest obstacle, like clearance()."""
    du, dv = axis_dir(angle)
    out = []
    for s in (1, -1):
        ju, jv = c["u"] + s * reach * du, c["v"] + s * reach * dv
        best = None
        for o in cups:
            if o is c:
                continue
            r = (o["d"] + po.TAPER_MM) / 2
            dist = math.hypot(o["u"] - ju, o["v"] - jv)
            gap = dist - r - po.JAW_RADIUS_MM
            if best is None or gap < best[0]:
                best = (gap, ju, jv, o["u"], o["v"], r)
        for pu, pv in pins:
            dist = math.hypot(pu - ju, pv - jv)
            gap = dist - po.PIN_RADIUS_MM - po.JAW_RADIUS_MM
            if best is None or gap < best[0]:
                best = (gap, ju, jv, pu, pv, po.PIN_RADIUS_MM)
        gap, ju, jv, ou, ov, r = best
        L = math.hypot(ou - ju, ov - jv)
        eu, ev = (ou - ju) / L, (ov - jv) / L
        out.append((gap, (ju + eu * po.JAW_RADIUS_MM, jv + ev * po.JAW_RADIUS_MM),
                    (ou - eu * r, ov - ev * r)))
    return out


def cup(u, v, d=56, colour=0, handle=None):
    return {"u": u, "v": v, "d": d, "colour": CUP_COLOURS[colour % len(CUP_COLOURS)], "handle": handle}


def save(fig, name):
    fig.savefig(os.path.join(HERE, name + ".png"), dpi=220, bbox_inches="tight")
    fig.savefig(os.path.join(HERE, name + ".pdf"), bbox_inches="tight")
    plt.close(fig)


# =========================== 1. distances between cups ===========================
def figure_distances():
    fig, (a, b) = plt.subplots(1, 2, figsize=(14, 6.0), gridspec_kw={"width_ratios": [415 / 315, 1]})
    cups = [cup(0, 0, 56, 1), cup(-82, 40, 58, 0), cup(78, 52, 55, 2), cup(96, -48, 57, 3),
            cup(-20, -106, 56, 4), cup(-112, -66, 58, 5), cup(180, 20, 56, 0)]
    T = cups[0]
    rows = (-56, 140)

    # (a) neighbour count
    pins = draw_tray(a, (-180, 235), (-175, 140), rows)
    a.add_patch(Circle((T["u"], T["v"]), 2 * po.CUP_RADIUS_MM, fc=BLUE, alpha=0.06, ec=BLUE,
                       ls=(0, (4, 3)), lw=1.1, zorder=2))
    for i, c in enumerate(cups):
        draw_cup(a, c, highlight=c is T)
    for c in cups[1:]:
        dist = math.hypot(c["u"] - T["u"], c["v"] - T["v"])
        near = dist < 2 * po.CUP_RADIUS_MM
        col = RED if near else GREEN
        a.plot([T["u"], c["u"]], [T["v"], c["v"]], color=col, lw=1.5, zorder=10,
               ls="-" if near else (0, (4, 3)))
        a.text((T["u"] + c["u"]) / 2, (T["v"] + c["v"]) / 2, f"{dist:.0f}", color=col, fontsize=8.5,
               ha="center", va="center", zorder=11, bbox=dict(fc="white", ec=col, pad=1.2, lw=0.6))
    rc = [robot_cup(c) for c in cups]
    for c, r in zip(cups, rc):
        n = po.count_neighbours(r, rc)
        a.text(c["u"] + 24, c["v"] + 30, str(n), fontsize=8.5, color="white", weight="bold",
               ha="center", va="center", zorder=13,
               bbox=dict(boxstyle="circle,pad=0.25", fc=RED if n >= 2 else GREEN, ec="white"))
    note(a, -176, 136, "Distance between cup-base centres (mm).\n"
         "Closer than 100 mm (red) = neighbour.\n"
         "Badge = number of neighbours;\n"
         "cups with the fewest are picked first.")
    compass(a, 200, -150)
    a.set_title("(a) Neighbours from centre distances", fontsize=11, color=INK)

    # (b) jaw clearance for the selected cup
    pins = draw_tray(b, (-130, 130), (-130, 130), rows)
    for c in cups:
        draw_cup(b, c, highlight=c is T)
    for c in cups[1:]:
        b.add_patch(Circle((c["u"], c["v"]), (c["d"] + po.TAPER_MM) / 2, fc="none", ec=INK, lw=0.8,
                           ls=(0, (3, 2)), zorder=6))
    g = grip(T, cups, pins)
    draw_jaws(b, T, g["angle"], g["reach"])
    for gap, p, q in jaw_gaps(T, cups, pins, g["angle"], g["reach"]):
        arrow(b, p, q, ORANGE, f"{gap:.0f} mm", off=(0, 7))
    note(b, -127, 127, f"Gripper at rz {g['rz']:.0f}, opening {g['opening']:.0f} mm.\n"
         "Gap = jaw to nearest cup (dashed: base + taper)\n"
         "or pin head. Smallest gap must be >= 5 mm.")
    b.set_title("(b) Jaw clearance of the selected cup", fontsize=11, color=INK)
    fig.tight_layout()
    save(fig, "cup_distances")


# =========================== 2. handle line ===========================
def figure_handle():
    fig, (a, b) = plt.subplots(1, 2, figsize=(13, 6.4))
    handle = 30.0                                  # handle direction, code angle (CCW from robot X)

    # (a) a free cup: jaws at 90 degrees to the handle line
    T = cup(0, 0, 58, 1, handle=handle)
    cups = [T, cup(-120, 70, 56, 0), cup(115, -85, 57, 2)]
    pins = draw_tray(a, (-140, 140), (-130, 130), ())
    for c in cups:
        draw_cup(a, c, highlight=c is T)
    hu, hv = axis_dir(handle)
    a.plot([-95 * hu, 110 * hu], [-95 * hv, 110 * hv], color=ORANGE, lw=1.6, ls=(0, (5, 3)), zorder=10)
    a.text(105 * hu - 6, 105 * hv + 10, "handle line", color=ORANGE, fontsize=9, ha="right", zorder=11)
    a.plot([0, 0], [0, 95], color=INK, lw=1, zorder=10)
    a.text(3, 98, "robot X", fontsize=8, color=INK, zorder=11)
    a.add_patch(Arc((0, 0), 120, 120, theta1=90, theta2=90 + handle, color=RED, lw=1.6, zorder=11))
    a.text(-24, 66, "θ", color=RED, fontsize=12, zorder=11)
    pref = handle - 90
    g = grip(T, cups, pins, preferred=pref)
    draw_jaws(a, T, g["angle"], g["reach"])
    du, dv = axis_dir(g["angle"])
    s = 9
    a.plot([s * hu, s * hu + s * du, s * du], [s * hv, s * hv + s * dv, s * dv], color=INK, lw=1, zorder=12)
    note(a, -137, -127, "θ = atan2(handle y − cup y, handle x − cup x)\n"
         "jaw axis = θ − 90°  →  rz = 180 + θ − 90\n"
         "the jaws close beside the handle, never on it", va="bottom")
    a.set_title("(a) Jaws at 90° to the cup-base → handle line", fontsize=11, color=INK)

    # (b) dense: the handle angle is blocked, the closest safe angle is used
    T = cup(0, 0, 58, 1, handle=handle)
    cups = [T, cup(-80, -40, 56, 0), cup(48, 82, 57, 2), cup(60, -80, 55, 3), cup(-95, 62, 58, 4)]
    pins = draw_tray(b, (-140, 140), (-130, 130), ())
    for c in cups:
        draw_cup(b, c, highlight=c is T)
    for c in cups[1:]:
        b.add_patch(Circle((c["u"], c["v"]), (c["d"] + po.TAPER_MM) / 2, fc="none", ec=INK, lw=0.8,
                           ls=(0, (3, 2)), zorder=6))
    rc = robot_cup(T)
    others = [rc] + [robot_cup(o) for o in cups[1:]]
    gp = po.clearance(rc, others, pref, po.MAX_MARGIN_MM)
    reach_max = po.left_gripper_gap(po._requested_aperture(rc, po.MAX_MARGIN_MM)) / 2 + po.JAW_RADIUS_MM
    draw_jaws(b, T, pref, reach_max, colour=RED, ghost=True)
    g = grip(T, cups, pins, preferred=pref)
    draw_jaws(b, T, g["angle"], g["reach"], colour=GREEN)
    note(b, -137, 127, f"Handle angle (red): gap {gp:.0f} mm → a jaw would hit a cup.\n"
         f"Chosen (green): rz {g['rz']:.0f}, turned {abs(po._angle_gap(g['angle'], pref)):.0f}°, "
         f"gap {g['clearance']:.0f} mm.\n"
         "The handle angle is kept only when it is safe.")
    b.set_title("(b) Dense cups: the closest safe angle is used", fontsize=11, color=INK)
    fig.tight_layout()
    save(fig, "handle_grip")


# =========================== 3. pins ===========================
def figure_pins():
    fig, (a, b) = plt.subplots(1, 2, figsize=(13.6, 6.4), gridspec_kw={"width_ratios": [280, 310]})
    rows = (0, 160)

    # (a) cup over a pin row: jaws across the row, +-60 degrees to clear neighbours
    T = cup(0, 0, 58, 1)
    cups = [T, cup(-30, 96, 56, 0), cup(10, -100, 57, 2), cup(-108, 10, 56, 3)]
    pins = draw_tray(a, (-140, 140), (-140, 130), rows)
    a.add_patch(Wedge((0, 0), 100, -60, 60, fc=GREEN, alpha=0.10, ec="none", zorder=2))
    a.add_patch(Wedge((0, 0), 100, 120, 240, fc=GREEN, alpha=0.10, ec="none", zorder=2))
    for c in cups:
        draw_cup(a, c, highlight=c is T)
    hidden_pins(a, pins, [T])
    g = grip(T, cups, pins, allowed=(90.0, 60.0))
    draw_jaws(a, T, g["angle"], g["reach"], colour=INK)
    a.text(88, 64, "allowed\n±60°", color=GREEN, fontsize=9, ha="center", zorder=12)
    note(a, -137, -137, "Over the pins: a pin head lies inside the base\n"
         "(circle 4 mm smaller). The jaws close across the\n"
         f"row and go down between the pins (rz {g['rz']:.0f}).", va="bottom")
    a.set_title("(a) Cup on a pin row", fontsize=11, color=INK)

    # (b) cup beside a pin row: pins are obstacles, pins first
    T = cup(58, 0, 56, 1)
    cups = [T, cup(-40, 80, 57, 0), cup(150, 40, 56, 2), cup(-35, -85, 58, 3), cup(130, -100, 57, 4)]
    pins = draw_tray(b, (-120, 190), (-140, 130), rows)
    for c in cups:
        draw_cup(b, c, highlight=c is T)
    hidden_pins(b, pins, cups)
    rc = robot_cup(T)
    reach_max = po.left_gripper_gap(po._requested_aperture(rc, po.MAX_MARGIN_MM)) / 2 + po.JAW_RADIUS_MM
    across = 90.0
    gx = po.clearance(rc, [], across, po.MAX_MARGIN_MM, (), robot_pins(pins))
    draw_jaws(b, T, across, reach_max, colour=RED, ghost=True)
    g = grip(T, cups, pins)
    draw_jaws(b, T, g["angle"], g["reach"], colour=GREEN)
    for gap, p, q in jaw_gaps(T, cups, pins, g["angle"], g["reach"]):
        arrow(b, p, q, ORANGE, f"{gap:.0f} mm", off=(10, 0))
    note(b, -117, -137, f"Beside the pins: across the row (red) a jaw lands on\n"
         f"the pins (gap {gx:.0f} mm). Pins first: the angle farthest\n"
         f"from the pins, then the neighbours (green, rz {g['rz']:.0f}).", va="bottom")
    b.set_title("(b) Cup next to a pin row", fontsize=11, color=INK)
    fig.tight_layout()
    save(fig, "pins_grip")


if __name__ == "__main__":
    figure_distances()
    figure_handle()
    figure_pins()
    print("ok")
