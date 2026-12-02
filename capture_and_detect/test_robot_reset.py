"""Offline tests for the web app's Reset & home (robot_reset.py); no gateway or robot."""

import subprocess
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from gateway.scripts import gatewayctl

from robot_reset import RESET_TIMEOUT_S, ResetError, clear_queue, reset_and_home

API = "http://gateway.invalid/api/v1"
HEADERS = {"Authorization": "Bearer secret-token"}


class Response:
    def __init__(self, status, body=None):
        self.status_code, self._body, self.text = status, body or {}, str(body)

    def json(self):
        return self._body


class FakeHttp:
    def __init__(self, queue_state="failed", delete_status=200, pose=(547, 223, 245)):
        self.queue_state, self.delete_status, self.calls = queue_state, delete_status, []
        self.pose = dict(zip("xyz", pose))

    def get(self, url, **kwargs):
        self.calls.append(("GET", url.removeprefix(API)))
        if url.endswith("/robot/arms/left/pose"):
            return Response(200, self.pose)
        return Response(200, {"state": self.queue_state})

    def post(self, url, **kwargs):
        self.calls.append(("POST", url.removeprefix(API)))
        return Response(200, {})

    def delete(self, url, **kwargs):
        self.calls.append(("DELETE", url.removeprefix(API)))
        return Response(self.delete_status, {"detail": "nope"})


def finished(code=0, out="Done: both arms home, both grippers closed"):
    return lambda *args, **kwargs: subprocess.CompletedProcess(args, code, out, "")


class RobotResetTests(unittest.TestCase):
    def test_failed_queue_is_cleared_with_the_lease_then_released(self):
        http = FakeHttp("failed")
        self.assertEqual(clear_queue(API, HEADERS, http=http), "failed")
        self.assertEqual(http.calls, [("GET", "/robot/rws/queue"), ("POST", "/control/acquire"),
                                      ("DELETE", "/robot/rws/queue"), ("POST", "/control/release")])

    def test_idle_queue_is_left_alone(self):
        http = FakeHttp("idle")
        self.assertEqual(clear_queue(API, HEADERS, http=http), "idle")
        self.assertEqual(http.calls, [("GET", "/robot/rws/queue")])

    def test_running_queue_is_refused_and_nothing_is_reset(self):
        ran = []
        with self.assertRaisesRegex(ResetError, "Stop robot"):
            reset_and_home(API, HEADERS, http=FakeHttp("running"), run=lambda *a, **k: ran.append(a))
        self.assertEqual(ran, [])

    def test_lease_is_released_even_when_the_clear_fails(self):
        http = FakeHttp("failed", delete_status=409)
        with self.assertRaisesRegex(ResetError, "clear the gateway queue"):
            clear_queue(API, HEADERS, http=http)
        self.assertEqual(http.calls[-1], ("POST", "/control/release"))

    def test_reset_home_runs_gatewayctl_with_the_apps_token(self):
        seen = []
        def run(command, **kwargs):
            seen.append((command[command.index(API) + 1:], kwargs["env"]["GATEWAY_TOKEN"]))
            self.assertEqual(kwargs["timeout"], RESET_TIMEOUT_S)
            self.assertGreaterEqual(kwargs["timeout"], 7 * 180)
            return finished()(command)
        message = reset_and_home(API, HEADERS, http=FakeHttp("failed"), run=run)
        self.assertEqual({token for _, token in seen}, {"secret-token"})
        self.assertEqual([args for args, _ in seen], [
            ["reset-home", "-y", "--speed", "200",
             "--left-clearance-z", "600", "--left-clearance-y", "400"]])
        self.assertIn("Cleared the failed gateway queue", message)
        self.assertIn("sideways", message)

    def test_reset_home_failures_explain_the_usual_causes(self):
        for output, hint in (("Error: HTTP 403 robot.program", "admin token"),
                             ("Error: HTTP 409 ... 0xc004841a", "AUTO")):
            with self.subTest(hint=hint), self.assertRaisesRegex(ResetError, hint):
                reset_and_home(API, HEADERS, http=FakeHttp("idle"), run=finished(1, output))

    def test_timeout_reports_interrupted_sequence_without_retrying(self):
        run = unittest.mock.Mock(side_effect=subprocess.TimeoutExpired("gatewayctl", RESET_TIMEOUT_S))
        with self.assertRaisesRegex(ResetError, "Check the robot"):
            reset_and_home(API, HEADERS, http=FakeHttp("idle"), run=run)
        run.assert_called_once()


class ResetSequenceTests(unittest.TestCase):
    """The reset, pose read and every move must share one lease; never drive a robot."""

    def sequence(self, *, pose=(547, 223, 245), fail_at=None, clearance=True):
        calls, held = [], False

        @contextmanager
        def control():
            nonlocal held
            self.assertFalse(held)
            held = True
            calls.append("acquire")
            try:
                yield
            finally:
                held = False
                calls.append("release")

        def reset(*args, **kwargs):
            self.assertTrue(held)
            calls.append("reset")

        def read(*args):
            self.assertTrue(held)
            calls.append("pose")
            return dict(zip("xyz", pose))

        jobs = []
        def job(gateway, path, body):
            self.assertTrue(held)
            jobs.append((path, body.copy()))
            return {"message": "ERR" if len(jobs) == fail_at else "DONE"}

        args = SimpleNamespace(yes=True, speed=200, left_clearance_z=600 if clearance else None,
                               left_clearance_y=400 if clearance else None)
        with patch.object(gatewayctl, "reset_rapid", reset), patch.object(gatewayctl, "get_pose", read), \
             patch.object(gatewayctl, "run_job", job), patch.object(gatewayctl, "confirm"), \
             patch("builtins.print"):
            error = None
            try:
                gatewayctl.command_reset_home(SimpleNamespace(control=control), args)
            except gatewayctl.GatewayError as caught:
                error = caught
        return calls, jobs, error

    def test_clearance_then_home_and_grips_share_one_lease(self):
        calls, jobs, error = self.sequence()
        self.assertIsNone(error)
        self.assertEqual(calls, ["acquire", "reset", "pose", "release"])
        self.assertEqual(jobs, [
            ("/robot/rws/move", {"x": 547., "y": 223., "z": 600, "arm": "left", "speed": 100, "wait": True}),
            ("/robot/rws/move", {"x": 547., "y": 400, "z": 600, "arm": "left", "speed": 100, "wait": True}),
            ("/robot/rws/home", {"arm": "left", "speed": 200}),
            ("/robot/rws/home", {"arm": "right", "speed": 200}),
            ("/robot/rws/gripper", {"arm": "left", "action": "grip"}),
            ("/robot/rws/gripper", {"arm": "right", "action": "grip"}),
        ])

    def test_already_clear_does_not_lower_or_move_backwards(self):
        _, jobs, error = self.sequence(pose=(400, 450, 620))
        self.assertIsNone(error)
        self.assertEqual([path for path, _ in jobs], ["/robot/rws/home"] * 2 + ["/robot/rws/gripper"] * 2)

    def test_failed_step_prevents_all_later_steps(self):
        for step in range(1, 7):
            with self.subTest(step=step):
                calls, jobs, error = self.sequence(fail_at=step)
                self.assertIsNotNone(error)
                self.assertEqual(len(jobs), step)
                self.assertEqual(calls[-1], "release")

    def test_invalid_pose_sends_no_motion(self):
        for invalid in (float("nan"), float("inf"), None, "invalid"):
            with self.subTest(invalid=invalid):
                calls, jobs, error = self.sequence(pose=(invalid, 200, 300))
                self.assertIn("invalid left arm position", str(error))
                self.assertEqual(jobs, [])
                self.assertEqual(calls[-1], "release")

    def test_direct_cli_homing_retains_existing_path(self):
        calls, jobs, error = self.sequence(clearance=False)
        self.assertIsNone(error)
        self.assertEqual(calls, ["acquire", "reset", "release"])
        self.assertEqual(len(jobs), 4)


if __name__ == "__main__":
    unittest.main()
