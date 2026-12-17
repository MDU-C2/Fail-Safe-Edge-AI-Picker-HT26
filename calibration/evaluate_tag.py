"""
Evaluate the AprilTag calibration (calibration.json) on new poses, several rounds.

The robot moves the gripper TCP to TEST_POSES, positions between the calibration poses, in the
calibration orientation CALIB_ROT. At each pose the camera finds the tag and its depth, exactly as
in camera_calibration.py, and the calibration converts it to robot coordinates:

    p_robot = scale * R @ p_cam + t          (p_cam from pixel + depth_scale * depth + depth_offset)

That is compared with where the robot really put the TCP. tag_offset is not added here: the
calibration was fitted to the TCP positions themselves, so this is the same quantity.

All poses are run ROUNDS times (every other round in reverse order), and the evaluation is printed
after every round, each time over all rounds so far. The summary shows:
  error        mean |predicted - real|, per round and overall
  bias         the average error vector, a constant offset
  spread       the error left after removing the bias
  repeat       per pose, how much the prediction moves between rounds (camera noise + robot)

Images are saved in eval_runs/tag_<time>/, results in evaluation.json there.

Usage:
    py evaluate_tag.py                      step by step, 6 rounds
    py evaluate_tag.py --auto --rounds 5
    py evaluate_tag.py --fit eval_runs/tag_20261214_101500       recompute a saved run
    py evaluate_tag.py --calibration other_calibration.json
"""
import argparse
import json
import os
import time
from datetime import datetime

import numpy as np

import camera_calibration as cc

ROUNDS = 30
LIFT = 200                       # z the TCP goes up to before the first pose and between rounds

# Gripper TCP positions, mm, wobj0, in CALIB_ROT: between the calibration poses, inside the
# left arm's reach and clear of the right arm. Each step goes to a neighbouring point.
TEST_POSES = [
    (420, 380, 100), (560, 380, 80), (640, 250, 120), (500, 250, 80), (500, 90, 120), (600, 90, 100),
    (650, -60, 110), (560, -60, 80), (450, -60, 100), (470, -170, 80), (550, -200, 120), (600, -130, 90),
]

HERE = os.path.dirname(os.path.abspath(__file__))


def predict(cal, tag):
    k = cal["intrinsics"]
    z = cal.get("depth_scale", 1.0) * tag["z"] + cal.get("depth_offset", 0.0)
    p_cam = cc.to_camera(tag["u"], tag["v"], z, k)
    return cal["scale"] * np.array(cal["R"]) @ p_cam + np.array(cal["t"])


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
    with open(os.path.join(folder, "session.json")) as f:
        session = json.load(f)
    rows = [s for s in session["samples"] if s["tag"]]
    if not rows:
        raise SystemExit("No tag measurements in this run")
    pred = np.array([predict(cal, s["tag"]) for s in rows])
    real = np.array([s["pose"] for s in rows], float)
    err = pred - real

    print(f"\n{'round':>5}  {'pose':>4}  {'TCP':>18}  {'error':>8}  {'dx':>6}  {'dy':>6}  {'dz':>6}")
    for s, e in zip(rows, err):
        print(f"{s['round']:5d}  {s['pose_no']:4d}  {str(tuple(s['pose'])):>18}  {np.linalg.norm(e):5.1f} mm  "
              f"{e[0]:6.1f}  {e[1]:6.1f}  {e[2]:6.1f}")

    rounds = sorted({s["round"] for s in rows})
    result = {"rounds": {}, "poses": {}}
    print()
    for r in rounds:
        sel = np.array([s["round"] == r for s in rows])
        result["rounds"][r] = stats(err[sel])
        print(line(f"round {r}", result["rounds"][r]))
    result["overall"] = stats(err)
    print(line("all", result["overall"]))

    print(f"\n{'pose':>4}  {'TCP':>18}  {'mean error':>10}  {'repeat':>8}   (repeat = spread of the prediction between rounds)")
    for n in sorted({s["pose_no"] for s in rows}):
        sel = np.array([s["pose_no"] == n for s in rows])
        rep = float(np.linalg.norm(pred[sel] - pred[sel].mean(axis=0), axis=1).mean()) if sel.sum() > 1 else None
        result["poses"][n] = {"pose": rows[int(np.argmax(sel))]["pose"], "rounds": int(sel.sum()),
                              "error_mm": float(np.linalg.norm(err[sel], axis=1).mean()), "repeat_mm": rep}
        print(f"{n:4d}  {str(tuple(result['poses'][n]['pose'])):>18}  {result['poses'][n]['error_mm']:7.1f} mm  "
              + (f"{rep:5.1f} mm" if rep is not None else "    -"))
    reps = [p["repeat_mm"] for p in result["poses"].values() if p["repeat_mm"] is not None]
    if reps:
        result["repeat_mm"] = float(np.mean(reps))
        print(f"\nRepeatability: {result['repeat_mm']:.1f} mm on average")

    result["calibration_session"] = cal.get("session")
    with open(os.path.join(folder, "evaluation.json"), "w") as f:
        json.dump(result, f, indent=2)
    print(f"Saved evaluation.json in {folder}")


def run(auto, rounds, cal):
    k = cc.get_intrinsics()
    if abs(k["fx"] - cal["intrinsics"]["fx"]) > 1 or k["width"] != cal["intrinsics"]["width"]:
        print("Warning: the camera's intrinsics differ from the ones in the calibration")
    folder = os.path.join(HERE, "eval_runs", datetime.now().strftime("tag_%Y%m%d_%H%M%S"))
    os.makedirs(os.path.join(folder, "rgb"))
    os.makedirs(os.path.join(folder, "depth"))
    session = {"intrinsics": k, "calib_rot": cc.CALIB_ROT, "samples": []}

    def ask(what):
        return auto or input(f"Enter = {what}, q = stop: ").strip().lower() != "q"

    def lift(pose):
        return cc.goto((pose[0], pose[1], LIFT), cc.CALIB_ROT)

    lease = cc.acquire_control()
    try:
        if not ask("go HOME") or not cc.home():
            raise SystemExit("Stopped before the first pose")
        for r in range(1, rounds + 1):
            order = list(enumerate(TEST_POSES, 1))
            if r % 2 == 0:
                order.reverse()
            print(f"\nRound {r}/{rounds}")
            lift(order[0][1])
            for n, pose in order:
                if not ask(f"round {r}, pose {n}/{len(TEST_POSES)} {pose}"):
                    raise SystemExit("Stopped")
                if not cc.goto(pose, cc.CALIB_ROT):
                    print(f"  pose {n}: robot did not reach it, skipped")
                    continue
                time.sleep(cc.SETTLE)
                image = 100 * r + n
                tag = cc.measure(folder, image)
                print(f"  pose {n}: " + (f"tag at ({tag['u']:.0f}, {tag['v']:.0f}) px, depth {tag['z']:.0f} mm"
                                         if tag else "tag or depth NOT found"))
                session["samples"].append({"image": image, "round": r, "pose_no": n, "pose": list(pose),
                                           "tag": tag})
                with open(os.path.join(folder, "session.json"), "w") as f:
                    json.dump(session, f, indent=2)
            lift(order[-1][1])
            print(f"\nEvaluation after round {r}/{rounds}")
            evaluate(folder, cal)
    finally:
        cc.release_control(lease)
    print(f"\nImages saved in {folder}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Evaluate the AprilTag calibration on new poses")
    parser.add_argument("--auto", action="store_true", help="run all poses without waiting for Enter")
    parser.add_argument("--rounds", type=int, default=ROUNDS, help="how many times to run all poses")
    parser.add_argument("--fit", metavar="RUN_FOLDER", help="recompute a saved run, no robot")
    parser.add_argument("--calibration", default=os.path.join(HERE, "calibration.json"))
    parser.add_argument("--url", help="gateway address for robot and camera")
    args = parser.parse_args()
    if args.url:
        cc.ROBOT_URL = cc.CAMERA_URL = args.url.rstrip("/")
    with open(args.calibration) as f:
        calibration = json.load(f)

    if args.fit:
        evaluate(args.fit if os.path.isdir(args.fit) else os.path.join(HERE, args.fit), calibration)
    else:
        run(args.auto, args.rounds, calibration)
