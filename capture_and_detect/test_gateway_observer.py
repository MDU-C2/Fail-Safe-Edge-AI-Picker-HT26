"""Observer boundary and disconnect tests. No real gateway or robot calls."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from gateway_observer import (DemoObserver, ENDPOINTS, GatewayObserver, MAX_RESPONSE,
                              OVERVIEW_KEYS, RWS_KEYS, diagnostics_token, normalize_url, observer_from_options, public_data)
from observer_app import OBSERVER_ASSETS, create_observer_app, scene_projection


class Response:
    def __init__(self, data, status=200):
        self.status_code = status
        self.raw = json.dumps(data).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        yield self.raw


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.monitor = GatewayObserver("http://offline.invalid:8000", "private-token", clock=lambda: self.now)
        self.monitor._stop = Mock(is_set=lambda: False, wait=lambda _: None)
        self.calls = []
        self.values = {key: copy.deepcopy(value["data"]) for key, value in DemoObserver().snapshot()["sections"].items()}
        self.overrides = {}
        self.monitor._session = Mock(get=self.get)
        self.monitor.snapshot()  # A viewer creates demand, without doing IO.

    def get(self, url, **options):
        key = next(key for key, path in ENDPOINTS.items() if url == self.monitor.url + path)
        self.calls.append((key, options))
        result = self.overrides.get(key, Response(self.values[key]))
        if isinstance(result, Exception):
            raise result
        return result

    def test_fixed_gets_use_diagnostics_and_never_redirect_credentials(self):
        self.monitor._poll_once()
        self.assertEqual([key for key, _ in self.calls], list(ENDPOINTS))
        for key, options in self.calls:
            self.assertIs(options["allow_redirects"], False)
            self.assertEqual(options["headers"]["X-Dev-Client"], "diagnostics")
            self.assertEqual(options["headers"]["Connection"], "close")
        state = self.monitor.snapshot()
        self.assertEqual(state["status"], "live")
        self.assertNotIn("private-token", json.dumps(state))

    def test_many_browser_reads_share_cache_and_do_not_poll_gateway(self):
        for _ in range(20):
            self.monitor.snapshot()
        self.assertEqual(self.calls, [])
        self.monitor._poll_once()
        before = len(self.calls)
        for _ in range(20):
            self.monitor.snapshot()
        self.assertEqual(len(self.calls), before)

    def test_overview_excludes_retained_details_and_does_not_request_rws(self):
        self.monitor._poll_once()  # A previous detailed diagnostic populated the cache.
        self.now += 4
        self.calls.clear()
        state = self.monitor.snapshot(overview=True)
        self.monitor._poll_once()
        self.assertEqual(set(state["sections"]), set(OVERVIEW_KEYS))
        self.assertEqual([key for key, _ in self.calls], list(OVERVIEW_KEYS))

    def test_no_requests_without_viewer_demand(self):
        self.now += self.monitor.DEMAND_WINDOW + 1
        self.monitor._poll_once()
        self.assertEqual(self.calls, [])

    def test_health_failure_preserves_last_sample_and_backs_off(self):
        self.monitor._poll_once()
        before = self.monitor.snapshot()["sections"]["health"]["updated_at"]
        self.now += 3
        self.overrides["health"] = requests.Timeout("secret private-token")
        self.calls.clear()
        self.monitor._poll_once()
        state = self.monitor.snapshot()
        self.assertEqual(state["status"], "offline")
        self.assertEqual(state["sections"]["health"]["updated_at"], before)
        self.assertEqual(state["sections"]["health"]["age_seconds"], 3)
        self.assertTrue(state["sections"]["health"]["stale"])
        self.assertEqual([key for key, _ in self.calls], ["health"])
        self.assertGreaterEqual(self.monitor._retry_at, self.now + 12)
        self.assertNotIn("private-token", json.dumps(state))

    def test_reconnect_and_takeover_do_not_reassign_accepted_queue_owner(self):
        self.monitor._poll_once()
        self.values["control"].update(client_id="secondary", priority=200)
        self.monitor._poll_once()
        state = self.monitor.snapshot()
        self.assertEqual(state["sections"]["control"]["data"]["client_id"], "secondary")
        self.assertEqual(state["sections"]["queue"]["data"]["owner"], "primary")
        self.assertIn("Control held by secondary", [e["message"] for e in state["events"]])

    def test_rejected_credentials_never_become_idle_or_healthy(self):
        self.overrides["control"] = Response({"detail": "private-token"}, 403)
        self.monitor._poll_once()
        state = self.monitor.snapshot()
        self.assertEqual(state["status"], "auth_error")
        self.assertEqual(state["sections"]["control"]["state"], "auth_error")
        self.assertNotIn("private-token", json.dumps(state))
        self.assertEqual(len(self.calls), 2)

    def test_unreachable_controller_skips_rws_but_keeps_gateway_status(self):
        self.values["health"]["robot_controller"]["reachable"] = False
        self.values["health"]["status"] = "degraded"
        self.monitor._poll_once()
        self.assertFalse(set(RWS_KEYS).intersection(key for key, _ in self.calls))
        self.assertEqual(self.monitor.snapshot()["sections"]["arms"]["state"], "skipped")

    def test_old_unsupported_queue_does_not_hide_camera_or_arms(self):
        self.overrides["queue"] = Response({}, 404)
        self.monitor._poll_once()
        state = self.monitor.snapshot()
        self.assertEqual(state["sections"]["queue"]["state"], "unsupported")
        self.assertEqual(state["sections"]["arms"]["state"], "ok")

    def test_stale_snapshot_does_not_invent_new_timestamp(self):
        self.monitor._poll_once()
        self.now += 25
        state = self.monitor.snapshot()
        self.assertEqual(state["status"], "offline")
        self.assertTrue(all(s["stale"] for s in state["sections"].values()))

    def test_response_limit_and_malformed_health_fail_closed(self):
        for value in ({"detail": "x" * MAX_RESPONSE}, [], {"status": "invented"}, {"status": "ok", "uptime_seconds": 10**400}):
            self.overrides["health"] = Response(value)
            self.assertEqual(self.monitor._get("health")["state"], "unavailable")

    def test_public_projection_removes_jobs_and_redacts_token(self):
        projected = public_data("queue", {"state": "running", "owner": "private-token", "token": "secret",
                                          "jobs": [{"body": "secret"}], "steps": [{"name": "cup", "body": "secret"}]}, "private-token")
        self.assertEqual(projected["owner"], "[redacted]")
        self.assertNotIn("secret", json.dumps(projected))

    def test_quaternion_normalization_and_missing_pose(self):
        pose = public_data("arms", {"left": {"q1": 0, "q2": 2, "q3": 0, "q4": 0}})
        self.assertAlmostEqual(pose["left"]["rotation"][0], 180)
        self.assertEqual(pose["right"], {})

    def test_url_rejects_embedded_credentials_and_arbitrary_paths(self):
        self.assertEqual(normalize_url("http://localhost:8000/api/v1/"), "http://localhost:8000/api/v1")
        for url in ("http://user:secret@host", "file:///tmp/token", "http://host/control", "http://host?token=secret"):
            with self.assertRaises(ValueError):
                normalize_url(url)

    def test_token_file_precedes_environment_and_is_never_required_for_demo(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"GATEWAY_DIAG_TOKEN": "environment"}):
            path = Path(directory) / "diagnostics-token"
            path.write_text("file-token\n")
            self.assertEqual(diagnostics_token(path), "file-token")
            self.assertEqual(diagnostics_token(), "environment")

    def test_main_dashboard_can_reuse_its_existing_read_credential(self):
        args = SimpleNamespace(gateway="http://offline.invalid", device_config=None, observer_token_file=None)
        with patch("gateway_observer.diagnostics_token", return_value=None), patch("active_device_status._environment_token", return_value="existing-ui-token"):
            monitor = observer_from_options(args, mode="live")
        self.assertEqual(monitor._token, "existing-ui-token")
        self.assertIsNone(monitor._thread)

    def test_device_configuration_uses_main_observer_gateway_not_remote_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "devices.json"
            path.write_text(json.dumps({"devices": {
                "mac": {"backend": "local", "gateway": "http://observer.invalid:8000"},
                "pi": {"backend": "remote", "gateway": "http://worker.invalid:8000"}}}))
            args = SimpleNamespace(gateway="http://ignored.invalid", device_config=path, observer_token_file=None)
            with patch("gateway_observer.diagnostics_token", return_value="diagnostics-only"):
                monitor = observer_from_options(args, mode="live")
            self.assertEqual(monitor.url, "http://observer.invalid:8000/api/v1")
            self.assertEqual(monitor._token, "diagnostics-only")
            monitor.close()

    def test_standalone_token_lookup_never_uses_primary_environment(self):
        with patch.dict(os.environ, {"GATEWAY_TOKEN": "primary-secret"}, clear=True), patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertIsNone(diagnostics_token())


class ObserverHTTPTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        self.monitor = DemoObserver()
        self.client = TestClient(create_observer_app(self.monitor), base_url="http://127.0.0.1:8088", client=("127.0.0.1", 40000))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_standalone_page_has_no_picker_scripts_and_only_read_routes(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('/static/app.js', page.text)
        self.assertNotIn('stop-button', page.text)
        self.assertIn('id="view-observer"', page.text)
        for path in ("/api/stop", "/api/confirm", "/api/control_preview", "/api/observer", "/api/observer/pose", "/api/observer/scene-state", "/observer/scene"):
            self.assertEqual(self.client.post(path, json={}).status_code, 405)
        self.assertEqual(self.client.get("/api/state").status_code, 404)

    def test_snapshot_and_assets_are_no_store_and_demo_is_explicit(self):
        for path in ("/", "/observer", "/static/observer.js", "/static/observer.css", "/api/observer"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
        data = self.client.get("/api/observer").json()
        self.assertTrue(data["demo"])
        self.assertTrue(data["read_only"])
        self.assertEqual(data["status"], "demo")
        self.assertEqual(set(data["sections"]), set(OVERVIEW_KEYS))

    def test_scene_and_vendored_assets_are_same_origin_only_and_read_only(self):
        for path in ("/observer/scene", "/api/observer/pose", "/api/observer/scene-state", *("/static/" + name for name in OBSERVER_ASSETS)):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(self.client.head(path).status_code, 200)
                self.assertEqual(self.client.put(path).status_code, 405)
                self.assertEqual(self.client.get(path, headers={"Origin": "https://evil.invalid"}).status_code, 403)
        scene = self.client.get("/observer/scene")
        self.assertIn("frame-ancestors 'self'", scene.headers["content-security-policy"])
        self.assertIn("frame-src 'self'", self.client.get("/").headers["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", self.client.get("/").headers["content-security-policy"])
        for asset in ("3d/other.js", "3d/../web_app.py", "..%2Fgateway_observer.py", "observer_scene.html"):
            self.assertEqual(self.client.get("/static/" + asset).status_code, 404)

    def test_pose_is_simulated_only_in_explicit_demo_and_matches_home(self):
        from robot_client import RobotClient
        payload = self.client.get("/api/observer/pose").json()
        self.assertEqual(payload["source"], "simulated")
        for arm, reading in payload["arms"].items():
            self.assertEqual(reading["joints"], list(RobotClient.HOME_JOINTS))
            self.assertEqual(reading["arm_angle"], RobotClient.HOME_ARM_ANGLES[arm])
        from fastapi.testclient import TestClient
        with TestClient(create_observer_app(None), base_url="http://127.0.0.1:8088", client=("127.0.0.1", 40001)) as client:
            unavailable = client.get("/api/observer/pose").json()
            self.assertEqual(unavailable["source"], "unavailable")
            self.assertEqual(unavailable["arms"], {"left": None, "right": None})
            self.assertEqual(client.get("/api/observer").json()["status"], "unconfigured")

    def test_demo_cycles_all_control_roles_without_changing_original_queue_owner(self):
        for elapsed, role in ((1, "primary"), (16, "secondary"), (31, "tertiary"), (46, "primary")):
            with patch("gateway_observer.time.monotonic", return_value=self.monitor.started + elapsed):
                data = self.client.get("/api/observer").json()["sections"]
                self.assertEqual(data["control"]["data"]["client_id"], role)
                self.assertEqual(data["queue"]["data"]["owner"], "primary")

    def test_cross_origin_bad_hosts_and_unlisted_assets_are_rejected(self):
        self.assertEqual(self.client.get("/api/observer", headers={"Origin": "https://evil.invalid"}).status_code, 403)
        self.assertEqual(self.client.get("/api/observer", headers={"Host": "evil.invalid"}).status_code, 403)
        self.assertEqual(self.client.get("/static/app.js").status_code, 404)
        from fastapi.testclient import TestClient
        with TestClient(self.client.app, base_url="http://127.0.0.1:8088", client=("192.0.2.1", 40001)) as remote:
            self.assertEqual(remote.get("/api/observer/pose").status_code, 403)

    def test_main_dashboard_exposes_same_tab_with_existing_authentication(self):
        from fastapi.testclient import TestClient
        from web_app import create_app
        controller = Mock()
        controller.astra_named_matching = False
        controller.state.return_value = {"csrf_token": "test-csrf"}
        controller.robot_pose.return_value = self.monitor.pose_snapshot()
        app = create_app(controller, observer_monitor=self.monitor)
        with TestClient(app, base_url="http://127.0.0.1:8080") as client:
            self.assertEqual(client.get("/api/observer").status_code, 200)
            self.assertIn('id="nav-observer"', client.get("/").text)
            self.assertEqual(client.get("/observer").status_code, 200)
            self.assertEqual(client.get("/api/observer/pose").json()["source"], "simulated")
            self.assertIn("frame-ancestors 'self'", client.get("/observer/scene").headers["content-security-policy"])
            self.assertIn("frame-ancestors 'none'", client.get("/").headers["content-security-policy"])
            self.assertEqual(client.get("/api/observer", headers={"Origin": "https://evil.invalid"}).status_code, 403)
        controller.start.assert_called_once()
        controller.close.assert_called_once()


class ObserverPoseTests(unittest.TestCase):
    def setUp(self):
        self.reading = {"joints": [0, -130, 30, 0, 40, 0], "arm_angle": 135, "gripper": 10, "t": 95}
        self.reader = Mock()
        self.reader.snapshot.return_value = {"arms": {"left": self.reading, "right": None}, "now": 100,
                                             "error": "private-token http://private.invalid"}
        self.factory = Mock(return_value=self.reader)
        self.monitor = GatewayObserver("http://observer.invalid:8000", "private-token", telemetry_factory=self.factory)
        self.addCleanup(self.monitor.close)

    def test_pose_reader_is_lazy_shared_fixed_to_observer_gateway_and_sanitized(self):
        scene = self.monitor.scene_snapshot()
        self.assertFalse(scene["scene_available"])
        self.assertIsNone(scene["inventory"])
        self.monitor.snapshot(overview=True)
        self.factory.assert_not_called()
        first = self.monitor.pose_snapshot()
        self.assertEqual(scene["pose_clock_id"], first["clock_id"])
        for _ in range(10):
            result = self.monitor.pose_snapshot()
            self.assertEqual(result["clock_id"], first["clock_id"])
        self.factory.assert_called_once()
        self.assertEqual(self.factory.call_args.args,
                         ("http://observer.invalid:8000/api/v1", {"X-Dev-Client": "diagnostics", "Authorization": "Bearer private-token"}))
        self.assertNotIn("private", json.dumps(first))
        self.assertEqual(first["arms"]["left"]["t"], 95, "Failures retain the actual observation time")
        self.assertEqual(first["arms"]["right"], None, "Never fill missing readings with a home pose")
        self.assertEqual(self.monitor._detail_until, 0)
        self.monitor.close()
        self.monitor.close()
        self.reader.close.assert_called_once()
        self.assertEqual(self.monitor.pose_snapshot()["source"], "unavailable")
        self.assertEqual(self.factory.call_count, 1, "A closed observer cannot restart its reader")

    def test_standalone_lifespan_closes_shared_reader(self):
        from fastapi.testclient import TestClient
        with patch.object(self.monitor, "start") as start:
            with TestClient(create_observer_app(self.monitor), base_url="http://127.0.0.1:8088", client=("127.0.0.1", 40000)) as client:
                client.get("/api/observer/pose")
                client.get("/api/observer/pose")
                self.reader.close.assert_not_called()
            start.assert_called_once()
        self.reader.close.assert_called_once()
        self.factory.assert_called_once()

    def test_main_observer_pose_shares_selected_worker_and_respects_access(self):
        from fastapi.responses import JSONResponse
        from fastapi.testclient import TestClient
        from web_app import create_app
        controller = Mock(astra_named_matching=False)
        controller.robot_pose.return_value = {"source": "live", "clock_id": "worker-clock", "arms": {"left": self.reading, "right": None}}
        access = Mock(check=Mock(return_value=None))
        with patch.object(self.monitor, "start"):
            with TestClient(create_app(controller, observer_monitor=self.monitor, access=access),
                            base_url="http://127.0.0.1:8080") as client:
                self.assertEqual(client.get("/api/observer/pose").json()["clock_id"], "worker-clock")
                access.check.return_value = JSONResponse({"detail": "Pairing required"}, status_code=401)
                for path in ("/api/observer/pose", "/api/observer/scene-state", "/observer/scene", "/static/observer_scene.js"):
                    self.assertEqual(client.get(path).status_code, 401)
        controller.robot_pose.assert_called_once()
        self.factory.assert_not_called()

    def test_other_monitor_shutdown_failure_does_not_leave_pose_reader_open(self):
        from fastapi.testclient import TestClient
        from web_app import create_app
        controller = Mock(astra_named_matching=False)
        devices = Mock()
        devices.close.side_effect = RuntimeError("device monitor failed")
        self.monitor.pose_snapshot()
        with patch.object(self.monitor, "start"):
            with self.assertRaisesRegex(RuntimeError, "device monitor failed"):
                with TestClient(create_app(controller, device_monitor=devices, observer_monitor=self.monitor),
                                base_url="http://127.0.0.1:8080") as client:
                    client.get("/api/observer/pose")
        self.reader.close.assert_called_once()


class ObserverSceneTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from web_app import create_app
        self.state = {"instance_id": "dashboard-clock", "pose_clock_id": "pi-clock", "device_epoch": "epoch-7",
                      "devices": {"active_id": "pi", "private_config": "hidden-secret"},
                      "csrf_token": "test-csrf", "assistant": {"api_key": "hidden-secret"},
                      "motion": {"tag_offset_mm": [5, -2, 0], "private_config": "hidden-secret"},
                      "inventory": {"capture": "scan-123", "images": {"rgb": "/private/hidden-secret"},
                                    "cups": [{"id": 1, "robot_mm": {"x": 310, "y": 20, "z": 80}, "diameter": 65,
                                              "status": "placed", "pick_available": False, "private_config": "hidden-secret",
                                              "motion": {"completed_steps": ["grip_cup", "right_grip", "left_release", "right_release"],
                                                         "done_at": {"grip_cup": 90, "right_grip": 95, "left_release": 96, "right_release": 100},
                                                         "placement": {"id": 2, "x": 600, "y": -200, "z": 40, "private_config": "hidden-secret"},
                                                         "receipt": "hidden-secret"}}],
                                    "tray": {"corners": [[270, -140], [280, 370], [740, 370], [730, -160]],
                                             "wall_height_mm": 100, "pin_height_mm": 60, "pin_spacing_mm": 30,
                                             "pin_rows": [{"pins": [[271.3, 29.9], [307.5, 27.6], [348.7, 28.5]],
                                                           "private_config": "hidden-secret"}], "about": "hidden-secret"}},
                      "placement_grid": {"locations": [{"id": 2, "x": 600, "y": -200, "occupied": True,
                                                        "reserved": False, "vision_blocked": False, "receipt": "hidden-secret"}],
                                         "private_config": "hidden-secret"}}
        self.pose = {"source": "live", "clock_id": "pi-clock", "device_id": "pi", "device_epoch": "epoch-7", "now": 101,
                     "arms": {"left": {"joints": [0, -130, 30, 0, 40, 0], "arm_angle": 135,
                                       "gripper": 10, "t": 100.5, "private_config": "hidden-secret"}, "right": None},
                     "error": "upstream hidden-secret", "private_config": "hidden-secret"}
        self.controller = Mock(astra_named_matching=False)
        self.controller.state.side_effect = lambda: copy.deepcopy(self.state)
        self.controller.robot_pose.side_effect = lambda: copy.deepcopy(self.pose)
        self.monitor = Mock(spec=DemoObserver)
        self.monitor.pose_snapshot.side_effect = AssertionError("Do not start a second gateway pose reader")
        self.client = TestClient(create_app(self.controller, observer_monitor=self.monitor), base_url="http://127.0.0.1:8080")
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_scene_preserves_cups_grip_timestamps_tray_and_grid_without_private_state(self):
        response = self.client.get("/api/observer/scene-state")
        self.assertEqual(response.status_code, 200)
        scene = response.json()
        self.assertTrue(scene["read_only"])
        self.assertTrue(scene["scene_available"])
        self.assertEqual(scene["inventory"]["capture"], "scan-123")
        cup = scene["inventory"]["cups"][0]
        self.assertEqual(cup["robot_mm"], self.state["inventory"]["cups"][0]["robot_mm"])
        self.assertEqual(cup["motion"]["done_at"], self.state["inventory"]["cups"][0]["motion"]["done_at"])
        self.assertEqual(cup["motion"]["placement"], {"x": 600, "y": -200, "z": 40})
        self.assertEqual(scene["motion"], {"tag_offset_mm": [5, -2, 0]})
        self.assertEqual(scene["inventory"]["tray"]["pin_rows"], [{"pins": [[271.3, 29.9], [307.5, 27.6], [348.7, 28.5]]}])
        self.assertEqual(scene["placement_grid"]["locations"][0]["occupied"], True)
        self.assertNotIn("hidden-secret", response.text)
        self.assertNotIn("csrf", response.text)
        self.assertNotIn("assistant", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_scene_and_pose_keep_same_main_worker_identity_across_selection_changes(self):
        for device, epoch, clock in (("pi", "epoch-7", "pi-clock"), ("lynx", "epoch-8", "lynx-clock")):
            self.state.update(pose_clock_id=clock, device_epoch=epoch, devices={"active_id": device})
            self.pose.update(clock_id=clock, device_id=device, device_epoch=epoch)
            scene = self.client.get("/api/observer/scene-state").json()
            pose = self.client.get("/api/observer/pose").json()
            ordinary = self.client.get("/api/robot-pose").json()
            self.assertEqual((scene["devices"]["active_id"], scene["device_epoch"], scene["pose_clock_id"]),
                             (pose["device_id"], pose["device_epoch"], pose["clock_id"]))
            self.assertEqual(scene["device_epoch"], epoch)
            self.assertEqual(pose["device_epoch"], epoch)
            self.assertEqual(pose["device_id"], device)
            self.assertEqual(pose["clock_id"], ordinary["clock_id"])
            self.assertEqual(pose["arms"]["left"]["t"], ordinary["arms"]["left"]["t"])
            self.assertNotIn("hidden-secret", json.dumps(pose))
        self.monitor.pose_snapshot.assert_not_called()

    def test_pose_preserves_independent_gripper_time_and_legacy_absence(self):
        reading = self.pose["arms"]["left"]
        legacy = self.client.get("/api/observer/pose").json()["arms"]["left"]
        self.assertNotIn("gripper_t", legacy, "Older workers use the frontend's joint-time compatibility path")
        for stamp in (None, 99.25):
            reading["gripper_t"] = stamp
            projected = self.client.get("/api/observer/pose").json()["arms"]["left"]
            self.assertIn("gripper_t", projected)
            self.assertEqual(projected["gripper_t"], stamp)
            self.assertEqual(projected["t"], 100.5)
        reading["gripper"] = 26
        self.assertIsNone(self.client.get("/api/observer/pose").json()["arms"]["left"]["gripper"])

    def test_main_before_scan_and_full_monitor_do_not_invent_inventory(self):
        self.state.update(inventory=None, placement_grid=None, motion=None)
        scene = self.client.get("/api/observer/scene-state").json()
        self.assertTrue(scene["scene_available"])
        self.assertIsNone(scene["inventory"])
        self.assertIsNone(scene["placement_grid"])
        self.state.pop("pose_clock_id")
        self.state.pop("devices")
        self.state.pop("device_epoch")
        self.pose.update(clock_id="dashboard-clock", device_id=None, device_epoch=None)
        scene = self.client.get("/api/observer/scene-state").json()
        pose = self.client.get("/api/observer/pose").json()
        self.assertEqual(scene["pose_clock_id"] or scene["instance_id"], pose["clock_id"])

    def test_routes_are_get_head_only_and_state_failure_is_explicit_and_sanitized(self):
        headers = {"Origin": "http://127.0.0.1:8080", "X-CSRF-Token": "test-csrf"}
        for path in ("/api/observer/scene-state", "/api/observer/pose"):
            self.assertEqual(self.client.head(path).status_code, 200)
            for method in ("POST", "PUT", "DELETE"):
                self.assertEqual(self.client.request(method, path, headers=headers).status_code, 405)
            self.assertEqual(self.client.get(path, headers={"Origin": "https://foreign.invalid"}).status_code, 403)
        self.controller.state.side_effect = RuntimeError("hidden-secret")
        response = self.client.get("/api/observer/scene-state")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("hidden-secret", response.text)
        self.controller.robot_pose.side_effect = RuntimeError("hidden-secret")
        response = self.client.get("/api/observer/pose")
        self.assertEqual(response.json()["source"], "unavailable")
        self.assertEqual(response.json()["arms"], {"left": None, "right": None})
        self.assertNotIn("hidden-secret", response.text)

    def test_standalone_empty_scene_shares_pose_clock_without_starting_pose_reader(self):
        from fastapi.testclient import TestClient
        demo = DemoObserver()
        with TestClient(create_observer_app(demo), base_url="http://127.0.0.1:8088", client=("127.0.0.1", 40001)) as client:
            scene = client.get("/api/observer/scene-state").json()
            pose = client.get("/api/observer/pose").json()
            self.assertEqual(scene["pose_clock_id"], pose["clock_id"])
            self.assertFalse(scene["scene_available"])
            self.assertIsNone(scene["inventory"])
            self.assertIsNone(scene["placement_grid"])

    def test_invalid_visual_values_do_not_escape_as_nested_data_or_nonfinite_json(self):
        self.state["motion"]["tag_offset_mm"] = {"token": "hidden-secret"}
        self.state["inventory"]["cups"][0]["diameter"] = float("nan")
        self.state["inventory"]["cups"][0]["robot_mm"]["x"] = {"token": "hidden-secret"}
        self.state["inventory"]["tray"]["pin_rows"][0]["pins"] = [[float("inf"), 0], [1, {"token": "hidden-secret"}]]
        projected = scene_projection(self.state)
        encoded = json.dumps(projected, allow_nan=False)
        self.assertNotIn("hidden-secret", encoded)
        self.assertEqual(projected["inventory"]["tray"]["pin_rows"], [])

    def test_tray_projection_preserves_legacy_rows_during_worker_rollout(self):
        self.state["inventory"]["tray"]["pin_rows"] = [
            {"start": [272, 40], "end": [704, 29], "half_width_mm": 19, "private_config": "hidden-secret"}]
        projected = scene_projection(self.state)["inventory"]["tray"]
        self.assertEqual(projected["pin_rows"], [{"start": [272, 40], "end": [704, 29], "half_width_mm": 19}])

    def test_actual_demo_scene_matches_main_cups_tray_and_three_axis_offset(self):
        from contextlib import redirect_stdout
        import io
        from fastapi.testclient import TestClient
        from web_app import create_app, demo_factory
        from web_controller import WebController
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), \
                patch("requests.Session.request", side_effect=AssertionError("Offline demo must not contact a robot")):
            controller = WebController(demo_factory(Path(directory)), mode="demo")
            try:
                with TestClient(create_app(controller, observer_monitor=DemoObserver()),
                                base_url="http://127.0.0.1:8080") as client:
                    # Lifespan starts the controller normally; wait for its
                    # initialization and scan once using synthetic data only.
                    controller._worker.submit(lambda: None).result(timeout=3)
                    controller.session.scan()
                    controller.publish_session()
                    state = client.get("/api/state").json()
                    scene = client.get("/api/observer/scene-state").json()
                    pose = client.get("/api/observer/pose").json()
                    self.assertEqual(scene["motion"]["tag_offset_mm"], [-115.0, 0.0, 40.0])
                    self.assertEqual(scene["motion"]["tag_offset_mm"], state["motion"]["tag_offset_mm"])
                    self.assertEqual(scene["instance_id"], state["instance_id"])
                    self.assertEqual(scene["instance_id"], pose["clock_id"])
                    self.assertEqual(pose["source"], "simulated")
                    self.assertEqual(len(scene["inventory"]["cups"]), len(state["inventory"]["cups"]))
                    for shown, ordinary in zip(scene["inventory"]["cups"], state["inventory"]["cups"]):
                        for key in ("id", "robot_mm", "diameter", "status", "pick_available", "motion"):
                            self.assertEqual(shown[key], ordinary[key])
                    self.assertEqual(scene["inventory"]["tray"]["corners"], state["inventory"]["tray"]["corners"])
                    self.assertEqual([len(row["pins"]) for row in scene["inventory"]["tray"]["pin_rows"]], [11, 17, 16])
                    for shown, ordinary in zip(scene["inventory"]["tray"]["pin_rows"], state["inventory"]["tray"]["pin_rows"]):
                        self.assertEqual(shown["pins"], ordinary["pins"])
            finally:
                controller.close()


if __name__ == "__main__":
    unittest.main()
