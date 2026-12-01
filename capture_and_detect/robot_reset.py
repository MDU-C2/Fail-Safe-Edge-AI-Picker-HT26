"""Web app "Reset & home": get the robot out of a stuck state in one step.

1. Clear a finished/failed/cancelled gateway queue (DELETE /robot/rws/queue, with the lease).
   A queue that is still running is refused: press Stop first.
2. Run gateway/scripts/gatewayctl.py reset-home -y with the web app's own gateway token:
   RAPID SharedVars reset + restart, both arms home, both grippers closed.

The arms MOVE in step 2. Needs AUTO mode and a token with robot.program (admin).
The caller then acknowledges the web app's own recovery and asks for a new scan.
"""

import os
import subprocess
import sys
from pathlib import Path

import requests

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


def reset_and_home(api, headers, *, http=requests, run=subprocess.run, script=GATEWAYCTL):
    """Clear the queue, then gatewayctl reset-home. Returns a short message; raises ResetError."""
    old_queue = clear_queue(api, headers, http=http)
    token = headers.get("Authorization", "").removeprefix("Bearer ").strip()
    env = dict(os.environ, GATEWAY_TOKEN=token)
    try:
        done = run([sys.executable, str(script), "--url", api, "reset-home", "-y"], env=env,
                   capture_output=True, text=True, timeout=RESET_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ResetError(f"reset-home did not finish within {RESET_TIMEOUT_S} s. Check the robot and the FlexPendant.") from None
    output = ((done.stdout or "") + (done.stderr or "")).strip()
    if done.returncode != 0:
        last = output.splitlines()[-1] if output else f"exit code {done.returncode}"
        if "403" in output and "robot.program" in output:
            last += " (the web app's GATEWAY_TOKEN needs the admin token)"
        if "mastership" in output or "0xc004841a" in output:
            last += " (switch the controller to AUTO and close the Program Editor)"
        raise ResetError("Reset & home failed: " + last)
    cleared = "" if old_queue in ("idle", "none") else f"Cleared the {old_queue} gateway queue. "
    return cleared + "RAPID reset, both arms home, both grippers closed."
