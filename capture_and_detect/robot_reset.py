"""Web app "Reset & home": get the robot out of a stuck state in one step.

1. Clear a finished/failed/cancelled gateway queue (DELETE /robot/rws/queue, with the lease).
   A queue that is still running is refused: press Stop first.
2. gatewayctl.py rapid reset -y (SharedVars reset + restart), with the web app's own token.
3. Left arm: straight up to HOME_UP_Z (600), then sideways to Y = LEFT_HOME_Y (400),
   away from the right arm (the same path as after a pick), then home.
4. Right arm home, both grippers closed.
(gatewayctl reset-home would send both arms straight home, so its steps are run one by one.)

The arms MOVE in steps 3-4. Needs AUTO mode and a token with robot.program (admin).
The caller then acknowledges the web app's own recovery and asks for a new scan.
"""

import os
import subprocess
import sys
from pathlib import Path

import requests

from handover_plan import HOME_SPEED, HOME_UP_Z, LEFT_HOME_Y

GATEWAYCTL = Path(__file__).resolve().parent.parent / "gateway" / "scripts" / "gatewayctl.py"
RESET_TIMEOUT_S = 180
HTTP_TIMEOUT_S = 10


class ResetError(RuntimeError):
    """Reset & home did not complete."""


def _detail(response):
    try:
        return response.json().get("detail") or response.text
    except ValueError:
        return response.text


def clear_queue(api, headers, *, http=requests):
    """Clear a finished gateway queue. Returns its old state ("idle" when there was nothing)."""
    queue = http.get(api + "/robot/rws/queue", headers=headers, timeout=HTTP_TIMEOUT_S)
    if queue.status_code == 404:
        return "none"                                   # gateway without a queue
    if queue.status_code != 200:
        raise ResetError(f"Could not read the gateway queue: HTTP {queue.status_code} {_detail(queue)}")
    state = queue.json().get("state")
    if state in (None, "idle"):
        return "idle"
    if state not in ("done", "failed", "cancelled"):
        raise ResetError(f"The gateway queue is still {state}. Press Stop robot, wait until the arms stop, then try again.")
    acquired = http.post(api + "/control/acquire", headers=headers, timeout=HTTP_TIMEOUT_S)
    if acquired.status_code != 200:
        raise ResetError(f"Could not take the control lease: HTTP {acquired.status_code} {_detail(acquired)}")
    try:
        cleared = http.delete(api + "/robot/rws/queue", headers=headers, timeout=HTTP_TIMEOUT_S)
        if cleared.status_code != 200:
            raise ResetError(f"Could not clear the gateway queue: HTTP {cleared.status_code} {_detail(cleared)}")
    finally:
        http.post(api + "/control/release", headers=headers, timeout=HTTP_TIMEOUT_S)
    return state


def left_pose(api, headers, *, http=requests):
    """Read-only: the left arm's tool0 position in wobj0."""
    pose = http.get(api + "/robot/arms/left/pose", params={"tool": "tool0", "wobj": "wobj0"},
                    headers=headers, timeout=HTTP_TIMEOUT_S)
    if pose.status_code != 200:
        raise ResetError(f"Could not read the left arm position: HTTP {pose.status_code} {_detail(pose)}")
    body = pose.json()
    return float(body["x"]), float(body["y"]), float(body["z"])


def _hint(output):
    if "403" in output and "robot.program" in output:
        return " (the web app's GATEWAY_TOKEN needs the admin token)"
    if "mastership" in output or "0xc004841a" in output:
        return " (switch the controller to AUTO and close the Program Editor)"
    return ""


def reset_and_home(api, headers, *, http=requests, run=subprocess.run, script=GATEWAYCTL):
    """Clear the queue, RAPID reset, left arm up -> Y 400 -> home, right arm home, grippers closed.
    Returns a short message; raises ResetError and sends nothing more after a failed step."""
    old_queue = clear_queue(api, headers, http=http)
    token = headers.get("Authorization", "").removeprefix("Bearer ").strip()
    env = dict(os.environ, GATEWAY_TOKEN=token)

    def ctl(label, *args):
        try:
            done = run([sys.executable, str(script), "--url", api, *args], env=env,
                       capture_output=True, text=True, timeout=RESET_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise ResetError(f"{label} did not finish within {RESET_TIMEOUT_S} s. "
                             "Check the robot and the FlexPendant.") from None
        output = ((done.stdout or "") + (done.stderr or "")).strip()
        if done.returncode != 0:
            last = output.splitlines()[-1] if output else f"exit code {done.returncode}"
            raise ResetError(f"Reset & home stopped at '{label}': {last}{_hint(output)}")

    ctl("RAPID reset", "rapid", "reset", "-y")
    x, y, z = left_pose(api, headers, http=http)
    speed = str(min(HOME_SPEED, 100))
    if z < HOME_UP_Z:
        ctl("left arm up", "move", "--arm", "left", "--z", str(HOME_UP_Z), "--speed", speed)
    if y < LEFT_HOME_Y:
        ctl("left arm sideways", "move", "--arm", "left", "--y", str(LEFT_HOME_Y), "--speed", speed)
    ctl("left arm home", "home", "--arm", "left", "--speed", str(HOME_SPEED))
    ctl("right arm home", "home", "--arm", "right", "--speed", str(HOME_SPEED))
    ctl("left gripper close", "grip", "--arm", "left")
    ctl("right gripper close", "grip", "--arm", "right")
    cleared = "" if old_queue in ("idle", "none") else f"Cleared the {old_queue} gateway queue. "
    return cleared + "RAPID reset, left arm up and sideways then home, right arm home, both grippers closed."
