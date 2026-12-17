"""
Evaluate the hand-eye calibration (calibration_handeye.json) on new poses, several rounds.

Same procedure as handeye_calibration.py: right arm parked, HOME, attach the board, then the arm
moves the board through TEST_POSES (between the calibration poses, other tilts), level between
poses and tilting in place, and at the end the board is removed. All poses are run ROUNDS times
(every other round in reverse order) with the board attached once, and the evaluation is printed
after every round, each time over all rounds so far.

The robot knows where the board is: flange pose + T_flange_board from the calibration. The
camera's view is converted with the calibration in two ways and compared with that:

  image   board pose from the corners alone (solvePnP), board middle -> robot with R, t.
          Tests the calibration itself, no depth involved.
  depth   every board corner from pixel + depth (depth_scale, depth_offset) -> robot, the way a
          cup is converted when picking. Median over the corners of each image.

For each it prints the error, the bias (average error vector, a constant offset) and the spread
(error after removing the bias), per round and overall, and per pose how much the result moves
between rounds (repeat). The board is attached again for this test, so a mm or two of bias can
come from the mount; the spread does not depend on it.

Images are saved in eval_runs/handeye_<time>_<arm>/, results in evaluation.json there.

Usage:
    py evaluate_handeye.py                      step by step, 6 rounds
    py evaluate_handeye.py --auto --rounds 5
    py evaluate_handeye.py --fit eval_runs/handeye_20261214_101500_left     recompute a saved run
"""
import argparse
import json
import os
import time
from datetime import datetime

import numpy as np

import handeye_calibration as he
from camera_calibration import acquire_control, get_intrinsics, release_control, to_camera

ROUNDS = 30

# Left arm: MIDDLE OF THE BOARD x, y, z and gripper rx, ry, rz, between the calibration poses.
# Checked like the calibration poses: board faces the camera, lowest corner 75 mm or more above
# z 0, smaller tilts low down, flange inside the reached area and clear of the camera mount.
# Order: one side, the middle, the other side. The right arm uses them mirrored.
TEST_POSES_LEFT = [
    (610, -120, 115, 90, -15, 110), (610, -120, 230, 90, 25, 90), (510, -120, 115, 90, 15, 70),
    (510, -120, 230, 90, -25, 90), (510, -20, 115, 80, -15, 115), (510, -20, 230, 80, 25, 110),
    (470, 210, 115, 100, 15, 65), (470, 210, 230, 100, -25, 70), (530, 210, 115, 95, 10, 100),
    (530, 210, 230, 85, 20, 100), (510, 380, 115, 85, -10, 80), (510, 380, 230, 95, -20, 80),
    (610, 380, 115, 80, 10, 95), (610, 380, 230, 75, 0, 90),
]

HERE = os.path.dirname(os.path.abspath(__file__))


def depth_at(depth, u, v, k):
    sx, sy = depth.shape[1] / k["width"], depth.shape[0] / k["height"]
    x, y = int(round(u * sx)), int(round(v * sy))
    win = depth[max(y - 2, 0):y + 3, max(x - 2, 0):x + 3]
    win = win[win > 0]
    return float(np.median(win)) if win.size else None


def stats(err):
    bias = err.mean(axis=0)
    return {"error_mm": float(np.linalg.norm(err, axis=1).mean()),
            "error_max_mm": float(np.linalg.norm(err, axis=1).max()),
            "bias_xyz_mm": bias.tolist(),
            "spread_mm": float(np.linalg.norm(err - bias, axis=1).mean()),
            "error_xyz_mm": np.abs(err).mean(axis=0).tolist()}


def line(name, s):
    b = s["bias_xyz_mm"]
    e = s["error_xyz_mm"]
    return (f"{name:>8}  error {s['error_mm']:5.1f} mm (max {s['error_max_mm']:5.1f})   "
            f"x {e[0]:4.1f} y {e[1]:4.1f} z {e[2]:4.1f}   "
            f"bias ({b[0]:+5.1f}, {b[1]:+5.1f}, {b[2]:+5.1f})   spread {s['spread_mm']:4.1f} mm")


def evaluate(folder, cal):
    import cv2

    with open(os.path.join(folder, "session.json")) as f:
        session = json.load(f)
    k = cal["intrinsics"]
    Y = he.make_T(np.array(cal["R"]), np.array(cal["t"]))
    Z = np.array(cal["T_flange_board"])
    ds, do = cal.get("depth_scale", 1.0), cal.get("depth_offset", 0.0)
    obj = he.board.getChessboardCorners()
    middle = np.append(he.BOARD_CENTRE, 1)

    rows = []                    # (sample, image error, image prediction, depth error or None)
    for s in session["samples"]:
        if not s["board"]:
            continue
        A = he.flange_T(s["flange"])
        T, _ = he.board_pose(s["board"], k)
        if T is None:
            continue
        pred = (Y @ T @ middle)[:3]
        e_img = pred - (A @ Z @ middle)[:3]
        e_dep = None
        depth = cv2.imread(os.path.join(folder, "depth", f"{s['image']}.png"), cv2.IMREAD_UNCHANGED)
        if depth is not None:
            errs = []
            for cid, (u, v) in zip(s["board"]["ids"], s["board"]["corners"]):
                d = depth_at(depth, u, v, k)
                if d is not None:
                    p = Y[:3, :3] @ to_camera(u, v, ds * d + do, k) + Y[:3, 3]
                    errs.append(p - (A @ Z @ np.append(obj[cid], 1))[:3])
            if errs:
                e_dep = np.median(errs, axis=0)
        rows.append((s, e_img, pred, e_dep))
    if not rows:
        raise SystemExit("No board measurements in this run")

    print(f"\n{'round':>5}  {'pose':>4}  {'image error':>11}  {'dx':>6}  {'dy':>6}  {'dz':>6}  {'depth error':>11}  {'dx':>6}  {'dy':>6}  {'dz':>6}")
    for s, ei, _, ed in rows:
        d = (f"{np.linalg.norm(ed):8.1f} mm  {ed[0]:6.1f}  {ed[1]:6.1f}  {ed[2]:6.1f}" if ed is not None
             else f"{'-':>11}")
        print(f"{s['round']:5d}  {s['pose_no']:4d}  {np.linalg.norm(ei):8.1f} mm  "
              f"{ei[0]:6.1f}  {ei[1]:6.1f}  {ei[2]:6.1f}  {d}")

    result = {"image": {"rounds": {}}, "depth": {"rounds": {}}, "poses": {}}
    rounds = sorted({r[0]["round"] for r in rows})
    for name, col in (("image", 1), ("depth", 3)):
        print(f"\n{name}" + ("  (board pose from the corners, no depth)" if name == "image"
                            else "  (pixel + depth, as when picking)"))
        for r in rounds:
            e = np.array([x[col] for x in rows if x[0]["round"] == r and x[col] is not None])
            if len(e):
                result[name]["rounds"][r] = stats(e)
                print(line(f"round {r}", result[name]["rounds"][r]))
        e = np.array([x[col] for x in rows if x[col] is not None])
        if len(e):
            result[name]["overall"] = stats(e)
            print(line("all", result[name]["overall"]))

    print(f"\n{'pose':>4}  {'board target':>34}  {'image error':>11}  {'repeat':>8}   (repeat = spread of the prediction between rounds)")
    reps = []
    for n in sorted({r[0]["pose_no"] for r in rows}):
        sel = [x for x in rows if x[0]["pose_no"] == n]
        pred = np.array([x[2] for x in sel])
        rep = float(np.linalg.norm(pred - pred.mean(axis=0), axis=1).mean()) if len(sel) > 1 else None
        if rep is not None:
            reps.append(rep)
        err = float(np.mean([np.linalg.norm(x[1]) for x in sel]))
        result["poses"][n] = {"board_target": sel[0][0]["board_target"], "rounds": len(sel),
                              "image_error_mm": err, "repeat_mm": rep}
        print(f"{n:4d}  {str(tuple(sel[0][0]['board_target'])):>34}  {err:8.1f} mm  "
              + (f"{rep:5.1f} mm" if rep is not None else "    -"))
    if reps:
        result["repeat_mm"] = float(np.mean(reps))
        print(f"\nRepeatability: {result['repeat_mm']:.1f} mm on average")

    result["calibration_session"] = cal.get("session")
    with open(os.path.join(folder, "evaluation.json"), "w") as f:
        json.dump(result, f, indent=2)
    print(f"Saved evaluation.json in {folder}")


def run(auto, rounds, cal):
    he.ARM = cal.get("arm", "left")
    k = get_intrinsics()
    if abs(k["fx"] - cal["intrinsics"]["fx"]) > 1 or k["width"] != cal["intrinsics"]["width"]:
        print("Warning: the camera's intrinsics differ from the ones in the calibration")
    start, _, end = he.poses_for_arm()
    poses = TEST_POSES_LEFT if he.ARM == "left" else [he.mirror(p) for p in TEST_POSES_LEFT]
    folder = os.path.join(HERE, "eval_runs", datetime.now().strftime(f"handeye_%Y%m%d_%H%M%S_{he.ARM}"))
    os.makedirs(os.path.join(folder, "rgb"))
    os.makedirs(os.path.join(folder, "depth"))
    session = {"intrinsics": k, "arm": he.ARM, "samples": []}
    print(f"Arm: {he.ARM}")

    def ask(what):
        return auto or input(f"Enter = {what}, q = stop: ").strip().lower() != "q"

    lease = acquire_control()
    try:
        if he.ARM == "left" and (not ask(f"right arm HOME, then to x, y {he.RIGHT_PARK_XY}") or not he.park_right()):
            raise SystemExit("Stopped: right arm not moved")
        if not ask(f"go HOME ({he.ARM} arm)") or not he.home_arm() or not he.take_board() \
                or not ask(f"start pose {start}") or not he.move_flange(start):
            raise SystemExit("Stopped before the first pose")

        for r in range(1, rounds + 1):
            order = list(enumerate(poses, 1))
            if r % 2 == 0:
                order.reverse()
            print(f"\nRound {r}/{rounds}")
            for n, pose in order:
                if not ask(f"round {r}, pose {n}/{len(poses)}, board at {pose[:3]}, rot {pose[3:]}"):
                    raise SystemExit("Stopped")
                level = he.flange_for_board(pose[:3] + he.LEVEL)
                flange = he.flange_for_board(pose)
                if not he.move_flange(level) or not he.move_flange(flange):
                    print(f"  pose {n}: robot did not reach it, skipped")
                    continue
                time.sleep(he.SETTLE)
                image = 100 * r + n
                det = he.measure(folder, image)
                print(f"  pose {n}: " + (f"{len(det['ids'])} board corners" if det else "board NOT found"))
                session["samples"].append({"image": image, "round": r, "pose_no": n, "flange": list(flange),
                                           "board_target": list(pose), "board": det})
                with open(os.path.join(folder, "session.json"), "w") as f:
                    json.dump(session, f, indent=2)
                he.move_flange(level)                  # tilt back before moving on
            print(f"\nEvaluation after round {r}/{rounds}")
            evaluate(folder, cal)

        print(f"Going to the end pose {end}")
        he.move_flange(end)
        time.sleep(he.SETTLE)
        he.give_back_board()
    finally:
        release_control(lease)
    print(f"\nImages saved in {folder}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate the hand-eye calibration on new poses")
    parser.add_argument("--auto", action="store_true", help="run all poses without waiting for Enter")
    parser.add_argument("--rounds", type=int, default=ROUNDS, help="how many times to run all poses")
    parser.add_argument("--fit", metavar="RUN_FOLDER", help="recompute a saved run, no robot")
    parser.add_argument("--calibration", default=os.path.join(HERE, "calibration_handeye.json"))
    parser.add_argument("--url", default=he.GATEWAY_URL, help="gateway address")
    args = parser.parse_args()
    with open(args.calibration) as f:
        calibration = json.load(f)

    if args.fit:
        evaluate(args.fit if os.path.isdir(args.fit) else os.path.join(HERE, args.fit), calibration)
    else:
        he.set_gateway(args.url)
        run(args.auto, args.rounds, calibration)
