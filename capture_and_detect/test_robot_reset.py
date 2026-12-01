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
    def __init__(self, queue_state="failed", delete_status=200):
        self.queue_state, self.delete_status, self.calls = queue_state, delete_status, []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url.removeprefix(API)))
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
        seen = {}
        def run(command, **kwargs):
            seen.update(command=command, token=kwargs["env"]["GATEWAY_TOKEN"])
            return finished()(command)
        message = reset_and_home(API, HEADERS, http=FakeHttp("failed"), run=run)
        self.assertEqual(seen["command"][-4:], ["--url", API, "reset-home", "-y"])
        self.assertEqual(seen["token"], "secret-token")
        self.assertIn("Cleared the failed gateway queue", message)
        self.assertIn("both arms home", message)

    def test_reset_home_failures_explain_the_usual_causes(self):
        for output, hint in (("Error: HTTP 403 robot.program", "admin token"),
                             ("Error: HTTP 409 ... 0xc004841a", "AUTO")):
            with self.subTest(hint=hint), self.assertRaisesRegex(ResetError, hint):
                reset_and_home(API, HEADERS, http=FakeHttp("idle"), run=finished(1, output))


if __name__ == "__main__":
    unittest.main()
