"""Close and open both YuMi grippers at the same time, through the gateway.

Both gripper jobs are sent together (one thread per arm, "wait": false,
so each request returns as soon as the job is written to that arm's
RAPID task) and then /robot/rws/status is polled for both arms until
neither is BUSY. The two arm tasks run independently, so the grippers
start within a request round trip of each other instead of one after
the other.

Usage (from the repository root; the token's client needs robot.control):

    python gateway/scripts/both_grippers.py --target lynx                 # close both, open both
    python gateway/scripts/both_grippers.py --target lynx --only grip     # close both
    python gateway/scripts/both_grippers.py --target lynx --only open     # open both
    python gateway/scripts/both_grippers.py --target lynx --force 5 --cycles 3 --pause 1

Token: --token, else GATEWAY_TOKEN. This moves the real grippers when
the gateway drives the real YuMi.
"""

import argparse
import os
import sys
import threading
import time

from gatewayctl import ARMS, JOB_TIMEOUT_SECONDS, TARGETS, Gateway, GatewayError


# ================================================================
# Jobs
# ================================================================

def both_arms(
    gateway: Gateway,
    body: dict,
) -> bool:
    """Send body to /robot/rws/gripper for both arms at once and wait
    until both are done. True when both answer DONE."""

    started: dict[str, str] = {}
    errors: dict[str, str] = {}

    def send(arm: str) -> None:
        try:
            reply = gateway.post("/robot/rws/gripper", json={**body, "arm": arm, "wait": False}).json()
            started[arm] = reply["message"]

        except GatewayError as error:
            errors[arm] = str(error)

    threads = [threading.Thread(target=send, args=(arm,)) for arm in ARMS]

    t0 = time.monotonic()

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    print(f"{body['action']}: sent to both arms in {1000 * (time.monotonic() - t0):.0f} ms -> {started or ''}", flush=True)

    for arm, error in errors.items():
        print(f"  {arm}: {error}", file=sys.stderr, flush=True)

    #
    # Poll both arms until neither is BUSY.
    #
    result = {arm: message for arm, message in started.items() if message != "STARTED"}
    pending = [arm for arm, message in started.items() if message == "STARTED"]
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS

    while pending and time.monotonic() < deadline:
        for arm in list(pending):
            message = gateway.get("/robot/rws/status", params={"arm": arm}).json()["message"]

            if message != "BUSY":
                result[arm] = message
                pending.remove(arm)

        time.sleep(0.05)

    for arm in pending:
        result[arm] = "TIMEOUT"

    print(f"{body['action']}: done in {time.monotonic() - t0:.2f} s -> {result}", flush=True)

    return not errors and all(result.get(arm) == "DONE" for arm in ARMS)


# ================================================================
# Main
# ================================================================

def main() -> int:
    parser = argparse.ArgumentParser(description="Close and open both grippers at the same time")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--target", choices=TARGETS, help="A known gateway (local, lynx, pi)")
    group.add_argument("--url", help=f"Gateway API base URL (default: GATEWAY_URL, else {TARGETS['local']})")
    parser.add_argument("--token", default=os.environ.get("GATEWAY_TOKEN"), help="Bearer token (default: GATEWAY_TOKEN)")
    parser.add_argument("--client", help="Client id in development mode (X-Dev-Client)")
    parser.add_argument("--only", choices=("grip", "open"), help="Only close or only open (default: close, then open)")
    parser.add_argument("--force", type=float, help="Grip force in N, 0 < force <= 20 (default 20)")
    parser.add_argument("--cycles", type=int, default=1, help="How many close/open cycles")
    parser.add_argument("--pause", type=float, default=0.5, help="Seconds between closing and opening")
    args = parser.parse_args()

    url = args.url or (TARGETS[args.target] if args.target else os.environ.get("GATEWAY_URL", TARGETS["local"]))
    gateway = Gateway(url, args.token, args.client)

    grip = {"action": "grip"}

    if args.force is not None:
        grip["force"] = args.force

    steps = [grip] if args.only == "grip" else [{"action": "open"}] if args.only == "open" else [grip, {"action": "open"}]

    try:
        with gateway.control():
            for cycle in range(args.cycles):
                for index, body in enumerate(steps):
                    if not both_arms(gateway, body):
                        return 1

                    if index < len(steps) - 1 or cycle < args.cycles - 1:
                        time.sleep(args.pause)

    except GatewayError as error:
        print(error, file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
