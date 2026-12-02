"""Offline tests for the web app's Reset & home (robot_reset.py); no gateway or robot."""

import subprocess
import unittest

from robot_reset import ResetError, clear_queue, reset_and_home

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
            return finished()(command)
        message = reset_and_home(API, HEADERS, http=FakeHttp("failed"), run=run)
        self.assertEqual({token for _, token in seen}, {"secret-token"})
        self.assertEqual([args for args, _ in seen], [
            ["rapid", "reset", "-y"],
            ["move", "--arm", "left", "--z", "600", "--speed", "100"],
            ["move", "--arm", "left", "--y", "400", "--speed", "100"],
            ["home", "--arm", "left", "--speed", "200"],
            ["home", "--arm", "right", "--speed", "200"],
            ["grip", "--arm", "left"],
            ["grip", "--arm", "right"]])
        self.assertIn("Cleared the failed gateway queue", message)
        self.assertIn("sideways", message)

    def test_left_arm_already_high_and_left_goes_straight_home(self):
        seen = []
        run = lambda command, **kwargs: (seen.append(command[command.index(API) + 1]), finished()(command))[1]
        reset_and_home(API, HEADERS, http=FakeHttp("idle", pose=(400, 450, 620)), run=run)
        self.assertNotIn("move", seen)

    def test_a_failed_raise_sends_nothing_more(self):
        seen = []
        def run(command, **kwargs):
            args = command[command.index(API) + 1:]
            seen.append(args[0])
            return finished(1 if args[0] == "move" else 0, "Error: ERR move failed")(command)
        with self.assertRaisesRegex(ResetError, "left arm up"):
            reset_and_home(API, HEADERS, http=FakeHttp("idle"), run=run)
        self.assertEqual(seen, ["rapid", "move"])

    def test_reset_home_failures_explain_the_usual_causes(self):
        for output, hint in (("Error: HTTP 403 robot.program", "admin token"),
                             ("Error: HTTP 409 ... 0xc004841a", "AUTO")):
            with self.subTest(hint=hint), self.assertRaisesRegex(ResetError, hint):
                reset_and_home(API, HEADERS, http=FakeHttp("idle"), run=finished(1, output))


if __name__ == "__main__":
    unittest.main()
