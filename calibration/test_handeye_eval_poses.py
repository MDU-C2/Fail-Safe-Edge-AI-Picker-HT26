"""
Experimental, standalone: dry run of the hand-eye EVALUATION poses (evaluate_handeye.py) on the LEFT arm. Moves through the poses and
reports which ones the arm reaches, and (with --camera) whether the camera sees the ChArUco board.
Nothing is calibrated or saved. Needs no other project file.

First it goes to GRIP_POSE and opens the gripper, then asks once before gripping the board (Y = grip,
n = stop). At the end it gives the board back at RELEASE_POSE and asks before releasing. Both
questions come also with --auto.

POSES give where the MIDDLE OF THE BOARD should be, in the work area (wobj0, mm), and the gripper
orientation as rx ry rz degrees (RAPID OrientZYX(rz, ry, rx)). The flange position sent to the robot
is worked out from BOARD_OFFSET: where the middle of the board sits relative to the flange (the round
plate the gripper is bolted on), measured by the hand-eye fit.

POSES are the same as TEST_POSES_LEFT in evaluate_handeye.py: between the calibration poses, heights
z 115 and 230, tilted up to 15 degrees low down and 25 high up. The board faces the camera and its
lowest corner stays 75 mm or more above z 0. The arm moves between poses level (90, 0, 90) and tilts
in place. The flange is kept at x 195-460, z 70 or more, and within
about 150 mm of the camera mount (y 69) at x 340 or less; the order never sweeps across in front of it.

Before the left arm starts, the right arm goes HOME and then to RIGHT_PARK_XY (same height and
orientation), so the left arm does not hit it.

Usage:
    py test_handeye_eval_poses.py                  step by step (Enter before every move)
    py test_handeye_eval_poses.py --auto           all poses without stopping
    py test_handeye_eval_poses.py --camera         also count the board corners at each pose
    py test_handeye_eval_poses.py --start 7        begin at pose 7
    py test_handeye_eval_poses.py --url http://169.254.219.127:8000/api/v1   another gateway address
"""
import argparse
import threading
import time

import numpy as np
import requests

GATEWAY_URL = "http://169.254.219.127:8000/api/v1"
HEADERS = {"Authorization": "Bearer BAD_TOKEN_OPERATOR", "X-Dev-Client": "operator"}
ARM = "left"
MOVE = {"speed": 100, "acceleration": 50, "ramp": 50}     # TCP mm/s, % and %
ROBOT_TIMEOUT = 90               # s, longer than the gateway's own 60 s job timeout
SETTLE = 1.0                    # s to wait after every pose, so the arm and the board stop shaking
GRIP_FORCE = 20                  # N, the SmartGripper's maximum

GRIP_POSE = (360, -180, 250, 90, 0, 90)
RELEASE_POSE = (360, 340, 250, 90, 0, 90)
START_POSE = (360, -180, 320, 90, 0, 90)     # flange poses, only for getting in and out
END_POSE = (360, 340, 320, 90, 0, 90)

RIGHT_PARK_XY = (200, -400)      # x, y the right arm moves to after HOME (z and orientation kept), out of the left arm's way

LEVEL = (90, 0, 90)              # the arm moves between poses in this orientation and tilts in place
BOARD_OFFSET = (11.5, -9.7, 239.2)   # middle of the board in the flange frame, mm (measured by the fit)

# Middle of the board x, y, z and the gripper orientation rx, ry, rz (as in evaluate_handeye.py)
POSES = [
    (610, -120, 115, 90, -15, 110), (610, -120, 230, 90, 25, 90), (510, -120, 115, 90, 15, 70),
    (510, -120, 230, 90, -25, 90), (510, -20, 115, 80, -15, 115), (510, -20, 230, 80, 25, 110),
    (470, 210, 115, 100, 15, 65), (470, 210, 230, 100, -25, 70), (530, 210, 115, 95, 10, 100),
    (530, 210, 230, 85, 20, 100), (510, 380, 115, 85, -10, 80), (510, 380, 230, 95, -20, 80),
    (610, 380, 115, 80, 10, 95), (610, 380, 230, 75, 0, 90),
]

# Board: ChArUco 5 x 7, 28.8 mm squares, 21.1 mm markers, DICT_5X5_100 (as printed)
SQUARES, SQUARE_MM, MARKER_MM = (5, 7), 28.8, 21.1
MIN_CORNERS = 10

url = GATEWAY_URL


# Gateway

def acquire_control():
    """Take control and keep it: the lease lasts 5 s, so a background thread renews it every 2 s."""
    r = requests.post(f"{url}/control/acquire", headers=HEADERS, timeout=10)
    r.raise_for_status()
    stop = threading.Event()

    def renew():
        while not stop.wait(2):
            try:
                requests.post(f"{url}/control/renew", headers=HEADERS, timeout=5).raise_for_status()
            except requests.RequestException as e:
                print(f"  lease renew failed: {e}")

    threading.Thread(target=renew, daemon=True).start()
    return stop


def release_control(lease):
    lease.set()
    try:
        requests.post(f"{url}/control/release", headers=HEADERS, timeout=5)
    except requests.RequestException:
        pass                                   # the lease runs out by itself after 5 s


def job(path, body):
    """POST one job to /robot/rws/<path> and wait for it. True if it reports DONE."""
    try:
        r = requests.post(f"{url}/robot/rws/{path}", headers=HEADERS, json={"arm": ARM, **body},
                          timeout=ROBOT_TIMEOUT)
    except requests.RequestException as e:
        print(f"  {path} {body}  ->  {e}")
        return False
    reply = r.json()["message"] if r.ok else f"HTTP {r.status_code}: {r.text}"
    print(f"  {path} {body}  ->  {reply}")
    return reply == "DONE"


def home():
    return job("home", MOVE)


def move(pose):
    """pose = flange x, y, z, rx, ry, rz."""
    x, y, z, rx, ry, rz = (round(float(v), 1) for v in pose)
    return job("move", {**MOVE, "x": x, "y": y, "z": z, "rx": rx, "ry": ry, "rz": rz})


def park_right():
    """Right arm HOME, then to RIGHT_PARK_XY with the same height and orientation."""
    if not job("home", {**MOVE, "arm": "right"}):
        return False
    r = requests.get(f"{url}/robot/arms/right/pose", headers=HEADERS,
                     params={"tool": "tool0", "wobj": "wobj0"}, timeout=10)
    r.raise_for_status()
    p = r.json()
    w, qx, qy, qz = p["q1"], p["q2"], p["q3"], p["q4"]
    R = np.array([[1 - 2 * (qy * qy + qz * qz), 2 * (qx * qy - w * qz), 2 * (qx * qz + w * qy)],
                  [2 * (qx * qy + w * qz), 1 - 2 * (qx * qx + qz * qz), 2 * (qy * qz - w * qx)],
                  [2 * (qx * qz - w * qy), 2 * (qy * qz + w * qx), 1 - 2 * (qx * qx + qy * qy)]])
    rz = np.degrees(np.arctan2(R[1, 0], R[0, 0]))
    ry = np.degrees(np.arcsin(-np.clip(R[2, 0], -1, 1)))
    rx = np.degrees(np.arctan2(R[2, 1], R[2, 2]))
    print(f"  right arm HOME: x {p['x']:.1f}  y {p['y']:.1f}  z {p['z']:.1f}  rx {rx:.1f}  ry {ry:.1f}  rz {rz:.1f}")
    body = {"x": RIGHT_PARK_XY[0], "y": RIGHT_PARK_XY[1], "z": p["z"], "rx": rx, "ry": ry, "rz": rz}
    return job("move", {**MOVE, "arm": "right", **{k: round(float(v), 1) for k, v in body.items()}})


def orient_zyx(rx, ry, rz):
    """Rotation matrix of RAPID's OrientZYX(rz, ry, rx), degrees."""
    a, b, c = np.radians([rz, ry, rx])
    Rz = np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]])
    Ry = np.array([[np.cos(b), 0, np.sin(b)], [0, 1, 0], [-np.sin(b), 0, np.cos(b)]])
    Rx = np.array([[1, 0, 0], [0, np.cos(c), -np.sin(c)], [0, np.sin(c), np.cos(c)]])
    return Rz @ Ry @ Rx


def flange_for_board(pose):
    """Board-middle pose -> flange pose: BOARD_OFFSET back, turned with the gripper."""
    x, y, z, rx, ry, rz = pose
    fx, fy, fz = np.array([x, y, z], float) - orient_zyx(rx, ry, rz) @ np.array(BOARD_OFFSET)
    return (fx, fy, fz, rx, ry, rz)


def gripper(action):
    return job("gripper", {"action": action, **({"force": GRIP_FORCE} if action == "grip" else {})})


# Board

def confirm(question, default=True):
    """Always asks, also with --auto. Enter gives the default."""
    answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not answer else answer in ("y", "yes")


def take_board():
    """Go to GRIP_POSE, open the gripper, and grip the board after one question."""
    print(f"Going to the grip pose {GRIP_POSE}")
    if not move(GRIP_POSE) or not gripper("open"):
        return False
    return confirm("Attach board") and gripper("grip")


def give_back_board():
    print(f"Going to the release pose {RELEASE_POSE}")
    move(RELEASE_POSE)
    if confirm("Remove board"):
        gripper("open")
    else:
        print("  Board kept in the gripper.")


def make_board_counter():
    """Returns a function that counts the board corners the camera sees now (None if not found)."""
    import cv2

    board = cv2.aruco.CharucoBoard(SQUARES, SQUARE_MM, MARKER_MM,
                                   cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_5X5_100))
    detector = cv2.aruco.CharucoDetector(board)

    def count():
        for _ in range(2):                     # the first frame may be from before the move
            r = requests.get(f"{url}/camera/rgb", headers=HEADERS, timeout=10)
            r.raise_for_status()
        w, h = int(r.headers["X-Frame-Width"]), int(r.headers["X-Frame-Height"])
        rgb = np.frombuffer(r.content, np.uint8).reshape(3, h, w).transpose(1, 2, 0)
        _, ids, _, _ = detector.detectBoard(cv2.cvtColor(np.ascontiguousarray(rgb), cv2.COLOR_BGR2GRAY))
        n = 0 if ids is None else len(ids)
        return n if n >= MIN_CORNERS else None

    return count


def main():
    global url
    parser = argparse.ArgumentParser(description="Dry run of the hand-eye evaluation poses, left arm (standalone)")
    parser.add_argument("--auto", action="store_true", help="run all poses without waiting for Enter")
    parser.add_argument("--camera", action="store_true", help="also check that the camera sees the board")
    parser.add_argument("--start", type=int, default=1, help="first pose number")
    parser.add_argument("--url", default=GATEWAY_URL, help="gateway address")
    args = parser.parse_args()

    url = args.url.rstrip("/")
    print(f"Gateway: {url}")
    poses = POSES
    board_corners = make_board_counter() if args.camera else None

    def ask(what):
        return args.auto or input(f"Enter = {what}, q = stop: ").strip().lower() != "q"

    lease = acquire_control()
    try:
        if not ask(f"right arm HOME, then to x, y {RIGHT_PARK_XY}") or not park_right():
            raise SystemExit("Stopped: right arm not moved")
        if not ask("go HOME (left arm)") or not home() or not take_board() \
                or not ask(f"start pose {START_POSE}") or not move(START_POSE):
            raise SystemExit("Stopped before the first pose")

        reached, failed, no_board = [], [], []
        for n, pose in enumerate(poses, 1):
            if n < args.start:
                continue
            if not ask(f"pose {n}/{len(poses)}, board at {pose[:3]}, rot {pose[3:]}"):
                break
            level = flange_for_board(pose[:3] + LEVEL)
            if (pose[3:] != LEVEL and not move(level)) or not move(flange_for_board(pose)):
                print(f"  pose {n}: NOT reached")
                failed.append((n, pose))
                continue
            reached.append(n)
            time.sleep(SETTLE)
            if board_corners:
                c = board_corners()
                print(f"  pose {n}: " + (f"{c} board corners" if c else "board NOT found"))
                if not c:
                    no_board.append((n, pose))
            if pose[3:] != LEVEL:
                move(level)                        # tilt back before moving on

        print(f"Going to the end pose {END_POSE}")
        move(END_POSE)
        time.sleep(SETTLE)
        give_back_board()
    finally:
        release_control(lease)

    print(f"\n{len(reached)} poses reached: {reached}")
    for n, pose in failed:
        print(f"  not reached: pose {n} {pose}")
    for n, pose in no_board:
        print(f"  board not seen: pose {n} {pose}")


if __name__ == "__main__":
    main()
