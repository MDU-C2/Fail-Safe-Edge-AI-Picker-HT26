"""Single-owner web adapter. Browser requests never call the robot directly."""

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
import re
import secrets
import sys
import threading
import time
import uuid

from cup_inventory import SelectionError, hover_moves
from handover_plan import (CAMERA_Z_FLOOR, CAMERA_Z_OFFSET, DEPTH_Z_MAX, DEPTH_Z_MIN, PICK_Z, depth_trusted, FLIP_ACCELERATION, FLIP_SPEED,
                           SMOOTH_ACCELERATION, SMOOTH_RAMP, CARRY_MAX_ACC, handover_jobs,
                           pick_position_problem, pick_tcp_z, LEFT_GAP_CLOSED, left_gripper_position,
                           normalize_phase_speeds, effective_phase_speeds)
from tray import load_tray
from operator_commands import COMMAND_HELP, START_COMMANDS, STOP_COMMANDS
from robot_controls import RobotControls, control_plan, valid_speed


class WebError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class WebController:
    """One worker owns all session/model/camera mutations; readers see copies.

    There is no movement queue, request retry, or direct robot route. Request IDs
    live for this server instance; a restart changes its CSRF capability and has
    no scan or proposal. The existing persistent robot recovery journal survives.
    """

    def __init__(self, factory, *, mode="demo", model="gpt-6-astra", llm_enabled=True):
        if mode not in ("demo", "dry_run", "live"):
            raise ValueError("Invalid mode")
        self.factory = factory
        self.session = self.language = None
        self.controls = None
        self._astra_client = self._astra_settings = None
        self.mode = mode
        self._lock = threading.RLock()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cup-controller")
        self._stop_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cup-stop")
        self._pose_lock = threading.Lock()  # 3D view telemetry, separate from command state
        self._telemetry = None
        self._steps_capture, self._steps_seen = None, {}  # 3D view: when each step was first seen
        self._normal_busy = self._stop_busy = False
        self._normal_operation = None
        self._generation = 0
        self._started = self._closed = False
        self._request_ids = set()
        self._images = {}
        self._resources = []
        self._proposal_deadline = None
        self._assistant_proposal_source = None
        self._control_deadline = None
        self._execution_capture = None
        self._execution_totals = {}
        self._state = {
            "instance_id": uuid.uuid4().hex, "csrf_token": secrets.token_urlsafe(32),
            "mode": mode, "ready": False, "busy": False, "operation": None,
            "revision": 0, "scan_usable": False, "recovery_required": False,
            "llm_enabled": llm_enabled, "model": model, "inventory": None,
            "proposal": None, "message": "Starting local controller…", "error": None,
            "progress": None, "batch": None, "motion": None, "placement_grid": None, "events": [],
            "stop_requested": False, "stop_in_flight": False, "stop": None,
            "robot_controls": {"status": None, "proposal": None, "home_speed": None},
            "saved_cups": {"enabled": False, "matcher_enabled": False, "cups": []},
            "inference": None,
        }
        self._event_id = 0

    def _update(self, **fields):
        with self._lock:
            if "proposal" in fields and fields["proposal"] is None:
                self._clear_assistant_source()
            self._state.update(copy.deepcopy(fields))
            self._state["revision"] += 1

    def _clear_assistant_source(self):
        """Caller holds the controller lock; source never authorizes movement."""
        self._assistant_proposal_source = None
        if self._state["proposal"] is not None:
            self._state["proposal"].pop("assistant_request_id", None)

    def attach_resource(self, resource):
        """Register bounded workers even if later initialization fails."""
        with self._lock:
            if self._closed:
                resource.close()
                raise WebError("Controller is closed.")
            self._resources.append(resource)

    def configure_astra(self, client, settings):
        """Bind one Mac-side client before startup; UI edits share its settings."""
        with self._lock:
            if self._started or self._closed:
                raise WebError("Configure the Assistant before starting the MacBook controller.")
            self._astra_client, self._astra_settings = client, settings

    def publish_inference(self, snapshot):
        # Worker callbacks publish only cached data. Polling the dashboard never
        # waits for network inference, camera capture, or a model lock.
        with self._lock:
            current = self._state.get("inference")
            if (current and current.get("session_id") == snapshot.get("session_id")
                    and current.get("revision", -1) > snapshot.get("revision", -1)):
                return
            self._update(inference=snapshot)

    def event(self, message, level="info"):
        with self._lock:
            self._event_id += 1
            self._state["events"].append({"id": self._event_id,
                "time": datetime.now(timezone.utc).isoformat(),
                "level": level, "message": str(message)[:2000]})
            self._state["events"] = self._state["events"][-100:]
            self._state["revision"] += 1

    def _publish_busy(self):
        """Call with the controller lock held; both workers must finish before idle."""
        self._update(busy=self._normal_busy or self._stop_busy,
                     operation=self._normal_operation if self._normal_busy else "stop" if self._stop_busy else None,
                     stop_in_flight=self._stop_busy)

    def _check_generation(self, generation):
        with self._lock:
            if generation != self._generation:
                raise SelectionError("This request was cancelled by Stop. Inspect and acknowledge recovery before continuing.")

    def status(self):
        """Only copied application state: never wait for a camera/model/robot call."""
        state = self.state()
        keys = ("mode", "ready", "busy", "operation", "scan_usable", "recovery_required",
                "stop_requested", "stop_in_flight", "stop", "progress", "batch", "motion", "message", "error", "inference")
        result = {key: state[key] for key in keys}
        result["capture_id"] = (state.get("inventory") or {}).get("capture")
        result["source"] = "Cached application state; not a live robot status query."
        return result

    def robot_pose(self):
        """Read-only arm telemetry for the 3D view; never touches controller state.

        Live readings come from one shared RobotTelemetry reader (one gateway
        connection, one request at a time, see robot_telemetry.py). This call
        never waits for the gateway. Demo/dry-run reports the home pose, marked
        as simulated.
        """
        with self._lock:
            robot = getattr(self.session, "robot", None)
            closed = self._closed
            clock_id = self._state["instance_id"]
        if robot is None or closed:
            return {"source": "unavailable", "clock_id": clock_id, "arms": {"left": None, "right": None}}
        if getattr(robot, "dry_run", False) is True:
            from robot_client import RobotClient
            joints = getattr(robot, "HOME_JOINTS", RobotClient.HOME_JOINTS)
            angles = getattr(robot, "HOME_ARM_ANGLES", RobotClient.HOME_ARM_ANGLES)
            home = lambda arm: {"joints": list(joints), "arm_angle": angles[arm], "gripper": None, "t": 0.0}
            return {"source": "simulated", "clock_id": clock_id, "arms": {"left": home("left"), "right": home("right")},
                    "now": time.monotonic()}
        api, headers = getattr(robot, "api", None), getattr(robot, "headers", None)
        if not isinstance(api, str) or not isinstance(headers, dict):
            return {"source": "unavailable", "clock_id": clock_id, "arms": {"left": None, "right": None}}
        with self._pose_lock:
            if self._closed:
                return {"source": "unavailable", "clock_id": clock_id, "arms": {"left": None, "right": None}}
            if self._telemetry is None or self._telemetry.api != api.rstrip("/"):
                if self._telemetry is not None:
                    self._telemetry.close()
                from robot_telemetry import RobotTelemetry
                self._telemetry = RobotTelemetry(api, headers)
            return {"source": "live", "clock_id": clock_id, **self._telemetry.snapshot()}

    @staticmethod
    def help():
        return {"message": COMMAND_HELP}

    def start(self):
        with self._lock:
            if self._started:
                return
            if self._closed:
                raise WebError("Controller is closed.")
            self._started = True
            self._normal_busy, self._normal_operation = True, "startup"
            self._publish_busy()
            self._worker.submit(self._initialize)

    def _initialize(self):
        try:
            self.session, self.language = self.factory(self)
            self.session.on_cup_progress = self.observe_cup_progress
            if self._astra_client is not None and self.mode != "demo":
                self.language.cup_matcher = self._astra_client
            if bool(self.session.robot.dry_run) != (self.mode != "live"):
                raise ValueError("Controller mode and robot mode disagree; startup refused.")
            self.controls = RobotControls(self.session)
            self.publish_session()
            message = ("Demo ready. Sample cups; no camera or robot connection."
                       if self.mode == "demo" else "Ready. Scan the table to begin.")
            self._update(ready=True, message=message)
            self.event(message)
        except BaseException as error:
            # Startup helpers historically use SystemExit for missing weights/token.
            detail = str(error) or type(error).__name__
            for name in ("GATEWAY_TOKEN", "INFERENCE_TOKEN"):
                token = os.environ.get(name)
                if token:
                    detail = detail.replace(token, "[redacted]")
            detail = re.sub(r"(?i)(\bBearer\s+)[^\s'\"<>]+", r"\1[redacted]", detail)
            self._update(ready=False, error=detail, message="Startup failed. Check the terminal and restart.")
            self.event(f"Startup failed: {detail}", "error")
            print(f"Startup failed: {detail}", file=sys.stderr, flush=True)
        finally:
            with self._lock:
                self._normal_busy, self._normal_operation = False, None
                self._publish_busy()
        runner = getattr(self.session, "failover", None)
        if runner is not None and self._state["ready"] and not self._closed:
            try:
                runner.start_monitor(self.resume_failover)
            except Exception as error:
                self._update(ready=False, error=str(error), message="Failover monitoring could not start.")
                self.event("Failover monitoring could not start.", "error")

    def resume_failover(self, run_id):
        """Schedule a coordinator-authorized continuation on the sole worker.

        This internal callback is not exposed as a browser operation. Busy,
        stopped or closed controllers reject it so monitoring can try later.
        """
        with self._lock:
            if (not isinstance(run_id, str) or not 1 <= len(run_id) <= 128
                    or self._closed or self.mode != "live" or not self._state["ready"]
                    or self._state["busy"] or self._state["stop_requested"]
                    or getattr(self.session, "failover", None) is None):
                return False
            self._normal_busy, self._normal_operation = True, "failover_resume"
            self._clear_assistant_source()
            self._update(error=None, proposal=None, message="Continuing the active batch on this computer…")
            self._publish_busy()
            self._worker.submit(self._run, "failover_resume", {"run_id": run_id}, self._generation)
            return True

    def _can_reset_home(self):
        return self.mode == "live" and callable(getattr(self.session, "reset_home", None))

    def state(self):
        with self._lock:
            if (self._assistant_proposal_source is not None and self._proposal_deadline is not None
                    and self._proposal_deadline <= time.monotonic()):
                self._clear_assistant_source()
                self._state["revision"] += 1
            result = copy.deepcopy(self._state)
            result["reset_home_available"] = self._can_reset_home()
            if self._astra_settings is not None and self.mode != "demo":
                result["saved_cups"]["matcher_enabled"] = bool(
                    result["saved_cups"]["enabled"] and self._astra_settings.status()["configured"])
                result["saved_cups"]["matcher_model"] = "gpt-6-astra"
            if result["proposal"] is not None:
                result["proposal"]["expires_in"] = max(0, self._proposal_deadline - time.monotonic())
            if result["robot_controls"]["proposal"] is not None:
                result["robot_controls"]["proposal"]["expires_in"] = max(0, self._control_deadline - time.monotonic())
            return result

    def image(self, capture_id):
        """Only serve an explicitly registered active scan image, never a path."""
        with self._lock:
            return self._images.get(capture_id)

    def saved_image(self, cup_id):
        if not isinstance(cup_id, str) or not re.fullmatch(r"[0-9a-f]{32}", cup_id):
            return None
        try:
            if self.language is not None and self.language.named_cups is not None:
                return self.language.named_cups.get_id(cup_id)["image_bytes"]
        except (OSError, ValueError):
            pass
        return None

    def _public_motion(self, capture, cup_id, execution, observed=()):
        """Finished step names and when this dashboard first saw each one (time.monotonic,
        the clock of the 3D view's joint readings), so the view can move a cup from
        the table to a gripper at the right moment of its delayed arm playback."""
        with self._lock:
            if capture != self._steps_capture:
                self._steps_capture, self._steps_seen = capture, {}
            # A cup may have several executions in one scan (e.g. hover, then pick).
            previous = self._steps_seen.get(cup_id)
            if previous is None or previous[0] is not execution:
                self._steps_seen[cup_id] = (execution, {})
            times = self._steps_seen[cup_id][1]
            now = time.monotonic()
            for job in execution.get("completed_steps", []):
                if isinstance(job, dict) and isinstance(job.get("name"), str):
                    times.setdefault(job["name"], now)
            for name in observed:
                times.setdefault(name, now)
            place = execution.get("placement")
            return {"state": execution.get("state"), "completed_steps": list(times), "done_at": times.copy(),
                    "placement": ({k: place[k] for k in ("id", "x", "y", "z") if k in place}
                                  if isinstance(place, dict) else None)}

    def observe_cup_progress(self, capture, cup_id, execution, names):
        """Publish DONE steps from the active receipt on the joint telemetry clock."""
        with self._lock:
            inventory = self._state.get("inventory")
            seen = self._steps_seen.get(cup_id)
            if (self._closed or not inventory or inventory["capture"] != capture
                    or seen is None or seen[0] is not execution):
                return
            for cup in inventory["cups"]:
                if cup["id"] == cup_id:
                    cup["motion"] = self._public_motion(capture, cup_id, execution, names)
                    self._state["revision"] += 1
                    return

    def publish_session(self, session=None):
        """Called by the worker after state changes, including persisted job steps."""
        session = session or self.session
        if session is None:
            return
        inventory = session.inventory
        public_inventory = None
        progress = None
        public_batch = None
        images = {}
        saved_cups = {"enabled": False, "matcher_enabled": False, "cups": []}
        if self.language is not None:
            try:
                saved_cups = self.language.saved_cups()
                for saved in saved_cups["cups"]:
                    saved["thumbnail_url"] = f"/api/saved-image/{saved['id']}"
            except (OSError, ValueError) as error:
                saved_cups["error"] = str(error)
        settings = session.motion_settings()
        phases = settings["effective_phase_speeds"]
        motion = {"speed": session.speed, "home_speed": session.home_speed,
                  # The plans grip a cup at its scanned x/y plus this offset (3D view).
                  "tag_offset_mm": [float(value) for value in session.tag_offset],
                  "home_after_cup": settings["home_after_cup"],
                  "workflow": settings.get("workflow", "v4_snapshot"),
                  "between_cup_check": settings.get("between_cup_check", False),
                  "dynamic_batch": settings.get("dynamic_batch", False),
                  "continuous_batch": settings.get("continuous_batch", False),
                  "right_park_pose": copy.deepcopy(settings.get("right_park_pose")),
                  "between_cup_grid_check": settings.get("between_cup_grid_check", False),
                  "handover_motion": settings["handover_motion"],
                  "handover_plan": settings["handover_plan"],
                  "camera_z": session.camera_z, "pick_height_supported": True,
                  "flip_speed": phases["flip"],
                  "phase_speeds_supported": True,
                  "phase_speed_defaults": normalize_phase_speeds(),
                  "phase_speed_settings": settings["phase_speeds"], "phase_speeds": phases,
                  "acceleration": 100 if session.left_only else SMOOTH_ACCELERATION,
                  "ramp": 100 if session.left_only else SMOOTH_RAMP,
                  "carry_max_acceleration": None if session.left_only else CARRY_MAX_ACC,
                  "flip_acceleration": FLIP_ACCELERATION,
                  "handover": settings["handover"]}
        runner = getattr(session, "failover", None)
        if getattr(runner, "supports_device_speeds", False) is True:
            motion.update(device_speeds_supported=True,
                          device_speeds=runner.device_speed_settings())
        grid = None
        if session.placing_grid is not None:
            try:
                snapshot = session.placing_grid.snapshot()
                grid = {"fingerprint": snapshot["fingerprint"],
                        "locations": [{key: copy.deepcopy(place[key]) for key in
                        ("id", "x", "y", "z", "occupied", "reserved", "vision_blocked") if key in place}
                        for place in snapshot["locations"]]}
            except ValueError as error:
                # A bad grid blocks picking through the session; hover and the
                # status screen remain available so the operator can inspect it.
                grid = {"locations": [], "error": str(error)}
        if inventory:
            cups = []
            for cup in inventory["cups"]:
                reason = cup.get("blocked_reason") or pick_position_problem(cup, session.tag_offset)
                completed = cup.get("status") in ("placed", "replaced")
                if completed:
                    reason = "This cup has already been processed from this scan."
                visible = {key: copy.deepcopy(cup.get(key)) for key in
                           ("id", "confidence", "pixel", "bbox_xyxy", "selectable", "status",
                            "robot_mm", "diameter", "aperture", "neighbour_count",
                            "grip_clearance", "grip_safe", "rz")}
                visible.update(selectable=bool(cup.get("selectable")) and not completed,
                               pick_available=bool(cup.get("selectable")) and reason is None,
                               blocked_reason=reason,
                               can_save=(cup.get("cup_detection_id") is not None
                                         and (bool(inventory.get("images", {}).get("rgb"))
                                              or (self.mode == "demo" and cup.get("demo_identity")
                                                  in ("teal", "white", "orange")))))
                # UI cup card: base height from the camera and the planned grip height (TCP).
                try:
                    visible["pick_z"] = pick_tcp_z(cup, camera_z=session.camera_z)
                except SelectionError:
                    visible["pick_z"] = None
                visible["camera_z"] = session.camera_z
                visible["depth_rejected"] = bool(session.camera_z) and not depth_trusted(cup)
                try:
                    position = left_gripper_position(cup.get("aperture"))
                    visible["gripper_position_mm"] = position
                    visible["gripper_opening_mm"] = round(LEFT_GAP_CLOSED + 2 * position, 1)
                except SelectionError:
                    visible["gripper_position_mm"] = visible["gripper_opening_mm"] = None
                cups.append(visible)
                execution = cup.get("execution")
                # 3D view: which gripper holds the cup follows from the
                # finished step names (grip_cup, right_grip, left_release, ...).
                visible["motion"] = (self._public_motion(inventory.get("capture"), cup.get("id"), execution)
                                     if isinstance(execution, dict) else None)
                if execution:
                    completed = len(execution.get("completed_steps", []))
                    pending = self._pending_steps(execution)
                    progress = {"step": " + ".join(pending) or execution.get("last_completed_step"),
                                "pending_steps": pending,
                                "completed": completed, "total": execution.get("total_steps", completed),
                                "state": execution["state"]}
            batch = session.batch_progress
            if batch:
                ids = batch["cup_ids"]
                current_id = batch.get("current_cup_id")
                completed_cups = batch.get("completed_cups", [])
                public_batch = {"current": ids.index(current_id) + 1 if current_id in ids else 0,
                                "total": len(ids), "cup_id": current_id,
                                "completed_cups": list(completed_cups), "state": batch["state"],
                                "dynamic_batch": settings.get("dynamic_batch", False),
                                "continuous_batch": settings.get("continuous_batch", False),
                                "between_cup_grid_check": settings.get("between_cup_grid_check", False),
                                "pending_cups": list(batch.get("pending_cups", [cup_id for cup_id in ids
                                                                             if cup_id not in completed_cups])),
                                "waiting_cup_ids": list(batch.get("waiting_cup_ids", [])),
                                "arms_home": batch.get("arms_home", False),
                                "home_cycles": batch.get("home_cycles", 0),
                                "idle_home": {key: copy.deepcopy(batch["idle_home"][key]) for key in
                                              ("state", "completed_steps", "pending_job", "total_steps")
                                              if key in (batch.get("idle_home") or {})},
                                "revision": batch.get("revision", 0),
                                "completion_reason": batch.get("completion_reason")}
                by_id = {cup["id"]: cup for cup in inventory["cups"]}
                planned_steps = batch.get("planned_steps", {})
                total = completed = 0
                for cup_id in ids:
                    cup = by_id.get(cup_id, {})
                    execution = cup.get("execution", {})
                    verified_jobs = cup.get("last_verification", {}).get("jobs", [])
                    planned = planned_steps.get(cup_id, planned_steps.get(str(cup_id)))
                    if planned is None:
                        planned = (self._execution_totals.get(cup_id, 0)
                                   if self._execution_capture == inventory["capture"] else 0)
                        planned = execution.get("total_steps", planned or len(verified_jobs))
                    total += planned
                    completed += (planned if cup_id in completed_cups
                                  else len(execution.get("completed_steps", [])))
                current_execution = by_id.get(current_id, {}).get("execution", {})
                pending = self._pending_steps(current_execution)
                step = " + ".join(pending) or current_execution.get("last_completed_step")
                if batch["state"] in ("waiting_for_grid", "waiting_for_cups", "homing_when_empty"):
                    step = batch["state"]
                progress = {"step": step or ("preview_complete" if batch["state"] == "previewed" else "checking_cup"),
                            "pending_steps": pending,
                            "completed": completed, "total": total, "state": batch["state"],
                            "batch": public_batch}
            image = inventory.get("images", {}).get("annotated")
            image_capture = inventory.get("image_capture", inventory["capture"])
            if image:
                images[image_capture] = image
            public_inventory = {key: inventory.get(key) for key in ("capture", "saved_at", "id_scope")}
            public_inventory["image_capture"] = image_capture
            if "workspace_check" in inventory:
                public_inventory["workspace_check"] = copy.deepcopy(inventory["workspace_check"])
                if inventory["workspace_check"].get("state") == "capturing":
                    progress = dict(progress or {}, state="checking_workspace", step="checking_workspace")
            if "placement_observation" in inventory:
                observation = inventory["placement_observation"]
                public_inventory["placement_observation"] = {key: copy.deepcopy(observation[key]) for key in
                    ("frame_count", "applied", "message", "released_ids", "slots", "cup_summary") if key in observation}
            public_inventory["tray"] = copy.deepcopy(inventory.get("tray")) or load_tray()   # 3D view (tray.json)
            public_inventory.update(cups=cups, image_url=(f"/api/image/{image_capture}" if image else None))
        proposal = None
        deadline = None
        if self.language is not None and self.language.pending:
            pending = self.language.pending
            record = pending["record"]
            remaining = self.language.proposal_ttl - (self.language.clock() - pending["created"])
            deadline = time.monotonic() + max(0, remaining)
            proposal = {"token": pending["token"], "capture_id": record["capture_id"],
                        "cup_id": record["cup_id"], "action": record["action"],
                        "cup_ids": list(record.get("cup_ids", [record["cup_id"]])),
                        "placements": [{key: copy.deepcopy(place[key]) for key in ("id", "x", "y", "z")}
                                       for place in (record.get("placement") or {}).get("locations", [])],
                        "excluded_cup_ids": list(record.get("excluded_cup_ids", [])),
                        "dynamic_batch": record.get("dynamic_batch", False),
                        "continuous_batch": record.get("continuous_batch", False),
                        "between_cup_check": record.get("motion_settings", {}).get("between_cup_check", False),
                        "between_cup_grid_check": record.get("motion_settings", {}).get("between_cup_grid_check", False),
                        "right_park_pose": copy.deepcopy(record.get("motion_settings", {}).get("right_park_pose")),
                        "speed": record.get("speed", session.speed),
                        "home_speed": record.get("home_speed", session.home_speed),
                        "home_after_cup": record.get("motion_settings", {}).get("home_after_cup", session.home_after_cup),
                        "camera_z": record.get("motion_settings", {}).get("camera_z", session.camera_z),
                        "acceleration": (100 if record["action"] == "hover" or
                                         record.get("motion_settings", {}).get("left_only", session.left_only)
                                         else SMOOTH_ACCELERATION),
                        "flip_speed": record.get("flip_speed", min(session.speed, FLIP_SPEED)),
                        "phase_speeds": copy.deepcopy(record.get("phase_speeds") or effective_phase_speeds(
                            record.get("speed", session.speed), record.get("motion_settings", {}).get("phase_speeds"))),
                        "handover": copy.deepcopy(record.get("handover")),
                        "description": record.get("description") or (
                            "Pick with the left arm, transfer to the right, place, then "
                            + ("return both arms home." if session.home_after_cup else
                               "finish with both arms at clearance poses.")
                            if record["action"] in ("goto", "goto_all") else
                            "Move the left arm above this cup without gripping."),
                        "expires_in": max(0, remaining)}
            if proposal["camera_z"] and record["action"] in ("goto", "goto_all"):
                direction = "minus" if CAMERA_Z_OFFSET < 0 else "plus"
                proposal["description"] += (f" Pick height follows the measured cup base {direction} {abs(CAMERA_Z_OFFSET)} mm, "
                                             f"with a {CAMERA_Z_FLOOR} mm minimum TCP height; a cup base outside "
                                             f"{DEPTH_Z_MIN}..{DEPTH_Z_MAX} mm is not trusted and is gripped at {PICK_Z} mm.")
            if "saved_cup" in record:
                proposal["saved_cup"] = copy.deepcopy(record["saved_cup"])
                proposal["saved_cup"]["thumbnail_url"] = f"/api/saved-image/{record['saved_cup']['id']}"
        with self._lock:
            previous = self._state["progress"]
            stopped = self._state["stop_requested"] or session.stop_requested
            controls = self.controls.snapshot() if self.controls else self._state["robot_controls"]
            if stopped:
                # A model/camera callback can finish after Stop. Its old result
                # is never exposed as a fresh proposal or authorization to move.
                proposal = None
                deadline = None
                controls["proposal"] = None
            source = self._assistant_proposal_source
            if (proposal is not None and proposal["expires_in"] > 0 and source is not None
                    and proposal["token"] == source[0]):
                proposal["assistant_request_id"] = source[1]
            else:
                self._clear_assistant_source()
            self._control_deadline = (time.monotonic() + controls["proposal"]["expires_in"]
                                      if controls["proposal"] else None)
            self._images = images
            self._proposal_deadline = deadline
            self._update(inventory=public_inventory, proposal=proposal,
                         scan_usable=session.scan_usable and not stopped,
                         recovery_required=session.motion_uncertain or stopped,
                         stop_requested=stopped,
                         progress=progress, batch=public_batch, motion=motion, placement_grid=grid,
                         robot_controls=controls, saved_cups=saved_cups)
            if progress and progress != previous:
                self.event(f"{progress['state'].capitalize()}: {(progress['step'] or 'sequence').replace('_', ' ')} "
                           f"({progress['completed']}/{progress['total']} steps "
                           f"{'confirmed' if self.mode == 'live' else 'previewed'})")

    @staticmethod
    def _pending_steps(execution):
        pending = execution.get("pending_steps")
        if isinstance(pending, list):
            return list(pending)
        return [execution["pending_step"]] if execution.get("pending_step") else []

    def _prepare_progress(self, record):
        """Count the bound pure plans before dispatch, including not-yet-started cups."""
        inventory = self.session.inventory
        if inventory is None or inventory["capture"] != record["capture_id"]:
            raise SelectionError("The scan changed. Select the cup again.")
        cups = {cup["id"]: cup for cup in inventory["cups"]}
        ids = record.get("cup_ids", [record["cup_id"]])
        if record["action"] == "hover":
            totals = {record["cup_id"]: len(hover_moves(cups[record["cup_id"]],
                      tag_offset=self.session.tag_offset, speed=self.session.speed))}
        else:
            places = (record.get("placement") or {}).get("locations", [])
            if len(places) != len(ids):
                raise SelectionError("The proposal has no matching placement destinations. Select again.")
            totals = {cup_id: len(handover_jobs(cups[cup_id], place=place,
                      tag_offset=self.session.tag_offset, speed=self.session.speed,
                      home_speed=self.session.home_speed, handover_offset=self.session.handover_offset,
                      camera_z=self.session.camera_z, phase_speeds=self.session.phase_speeds,
                      home_after_cup=self.session.home_after_cup,
                      right_park_pose=getattr(self.session, "right_park_pose", None)))
                      for cup_id, place in zip(ids, places)}
        self._execution_capture = record["capture_id"]
        self._execution_totals = totals

    @staticmethod
    def _validate(operation, payload):
        fields = {"scan": set(), "start": set(), "stop": set(), "status": set(), "help": set(), "command": {"text"},
                  "select": {"capture_id", "cup_id", "action"}, "batch": {"capture_id"},
                  "confirm": {"capture_id", "cup_id", "action", "token"},
                  "cancel": set(), "recovery": {"acknowledged"}, "reset_home": {"acknowledged"},
                  "robot_status": set(), "speed": {"speed"},
                  "phase_speeds": {"pick_lift", "handover", "flip", "placement"},
                  "device_speeds": {"primary", "secondary", "tertiary"},
                  "pick_height": {"camera_z"},
                  "control_preview": {"action", "arm"}, "control_confirm": {"token", "acknowledged"},
                  "control_cancel": set(),
                  "release_locations": {"fingerprint", "acknowledged"},
                  "save_cup": {"capture_id", "cup_id", "name"},
                  "pick_saved": {"id"}, "forget_cup": {"id"}}
        if operation == "cancel" and isinstance(payload, dict) and "token" in payload:
            fields["cancel"].add("token")
        if operation not in fields or not isinstance(payload, dict) or set(payload) != fields[operation] | {"request_id"}:
            raise WebError("Invalid request fields.", 422)
        rid = payload["request_id"]
        if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", rid):
            raise WebError("A valid unique request ID is required.", 422)
        if operation == "command" and (not isinstance(payload["text"], str)
                or not 1 <= len(payload["text"].strip()) <= 2000):
            raise WebError("Enter a command of 1–2000 characters.", 422)
        if operation in ("select", "batch", "confirm", "save_cup"):
            if (not isinstance(payload["capture_id"], str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,150}", payload["capture_id"])):
                raise WebError("Choose a cup and action from the current scan.", 422)
        if operation == "save_cup":
            from named_cups import _name
            if type(payload["cup_id"]) is not int or payload["cup_id"] < 1:
                raise WebError("Choose a cup from the current scan.", 422)
            try:
                _name(payload["name"])
            except ValueError as error:
                raise WebError(str(error), 422) from None
        if operation in ("pick_saved", "forget_cup") and (not isinstance(payload["id"], str)
                or not re.fullmatch(r"[0-9a-f]{32}", payload["id"])):
            raise WebError("Choose a saved cup from this library.", 422)
        if operation in ("select", "confirm"):
            batch = operation == "confirm" and payload["action"] == "goto_all"
            valid = (payload["cup_id"] is None if batch else
                     type(payload["cup_id"]) is int and payload["cup_id"] > 0
                     and payload["action"] in ("goto", "hover"))
            if not valid:
                raise WebError("Choose a cup and action from the current scan.", 422)
        if operation == "confirm" and (not isinstance(payload["token"], str)
                or not re.fullmatch(r"[0-9a-f]{8}", payload["token"])):
            raise WebError("Invalid confirmation code.", 422)
        if operation == "cancel" and "token" in payload and (not isinstance(payload["token"], str)
                or not re.fullmatch(r"[0-9a-f]{8}", payload["token"])):
            raise WebError("Invalid preview token.", 422)
        if operation == "reset_home" and payload["acknowledged"] is not True:
            raise WebError("Check that the area around both arms is clear and acknowledge before Reset & home.", 422)
        if operation == "recovery" and payload["acknowledged"] is not True:
            raise WebError("Inspect the robot and explicitly acknowledge recovery first.", 422)
        if operation == "release_locations" and (payload["acknowledged"] is not True
                or not isinstance(payload["fingerprint"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", payload["fingerprint"])):
            raise WebError("Review the placement locations and confirm they are empty and both arms are stopped.", 422)
        if operation in ("speed", "control_preview"):
            try:
                if operation == "speed":
                    valid_speed(payload["speed"])
                else:
                    control_plan(payload["action"], payload["arm"], 50)
            except (ValueError, TypeError, OverflowError) as error:
                raise WebError(str(error), 422) from error
        if operation == "phase_speeds":
            try:
                normalize_phase_speeds({key: payload[key] for key in ("pick_lift", "handover", "flip", "placement")})
            except (ValueError, TypeError, OverflowError) as error:
                raise WebError(str(error), 422) from error
        if operation == "pick_height" and type(payload["camera_z"]) is not bool:
            raise WebError("Choose fixed height or camera depth.", 422)
        if operation == "device_speeds":
            try:
                for role in ("primary", "secondary", "tertiary"):
                    valid_speed(payload[role])
            except (ValueError, TypeError, OverflowError) as error:
                raise WebError(str(error), 422) from error
        if operation == "control_confirm" and (payload["acknowledged"] is not True
                or not isinstance(payload["token"], str)
                or not re.fullmatch(r"[0-9a-f]{16}", payload["token"])):
            raise WebError("Review the action and explicitly acknowledge inspection before confirming.", 422)

    def submit(self, operation, payload, *, assistant_request_id=None, assistant_camera=False):
        self._validate(operation, payload)
        if type(assistant_camera) is not bool or (assistant_camera and operation != "scan"):
            raise WebError("Invalid assistant camera request.", 422)
        # This keyword is supplied only by RobotAssistant after validating its
        # server-side draft. HTTP payloads cannot set it or bypass confirmation.
        if assistant_request_id is not None and (
                operation not in ("select", "batch", "pick_saved")
                or not isinstance(assistant_request_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", assistant_request_id)):
            raise WebError("Invalid assistant preview source.", 422)
        if operation == "command":
            direct = re.sub(r"\s+", " ", payload["text"].strip().lower())
            if direct in STOP_COMMANDS:
                operation = "stop"
            elif direct in ("status", "help"):
                operation = direct
        with self._lock:
            if self._closed or not self._state["ready"]:
                raise WebError("Controller is not ready.", 503)
            if operation == "reset_home" and self.mode == "live" and not self._can_reset_home():
                raise WebError("Reset & home is unavailable for this controller.")
            request_id = payload["request_id"]
            if request_id in self._request_ids:
                raise WebError("This request was already received; it will not be repeated.")
            if operation in ("status", "help"):
                # Read-only quick commands remain available while either worker
                # is running and never change a pending selection or its expiry.
                return {"accepted": True, operation: self.status() if operation == "status" else self.help()}
            if operation == "stop":
                if self._stop_busy:
                    raise WebError("A software stop request is already in progress.")
                self._request_ids.add(request_id)
                self._generation += 1
                self._stop_busy = True
                self.session.latch_stop()  # Must remain instant and free of network/disk I/O.
                message = "Software stop requested. Further commands are blocked; waiting for the controller response."
                self._update(proposal=None, scan_usable=False, recovery_required=True, stop_requested=True,
                             stop={"state": "requested", "stopped": None, "dry_run": self.mode != "live", "message": message},
                             message=message)
                self._proposal_deadline = None
                self._control_deadline = None
                self._state["robot_controls"]["proposal"] = None
                self._publish_busy()
                self.event(message, "warning")
                self._stop_worker.submit(self._run_stop)
                return {"accepted": True}
            if (operation == "reset_home" and self._normal_busy and not self._stop_busy
                    and self._state["stop_requested"]):
                # The normal worker is still stuck in its operation after Stop: run Reset & home
                # on the (idle) stop worker. Stop already bumped the generation, so the stuck
                # operation cannot send anything more when it wakes up.
                self._request_ids.add(request_id)
                self._stop_busy = True
                self._publish_busy()
                self._update(error=None, message="Resetting RAPID and sending both arms home…")
                self._stop_worker.submit(self._run_reset_after_stop, self._generation)
                return {"accepted": True}
            if self._state["busy"]:
                raise WebError("The controller is busy. No extra action was queued.")
            if assistant_camera and (self._state["stop_requested"] or self._state["recovery_required"]
                    or self.session.stop_requested or self.session.motion_uncertain
                    or self.language.pending is not None
                    or self._state["robot_controls"]["proposal"] is not None):
                raise WebError("Finish the current preview or recovery before the Assistant takes a new scan.")
            if operation == "cancel" and "token" in payload:
                # The idle worker cannot replace pending after this check: the
                # same lock marks this request busy before another can submit.
                pending = self.language.pending
                if pending is None or payload["token"] != pending["token"]:
                    raise WebError("This preview changed. Nothing was cancelled.")
            if self._state["stop_requested"] and operation not in ("recovery", "reset_home", "cancel", "robot_status", "control_cancel", "release_locations"):
                raise WebError("Software stop is latched. Inspect the robot and acknowledge recovery before a new action.")
            if len(self._request_ids) >= 10000:
                raise WebError("Request limit reached. Restart the app when the robot is idle.")
            self._request_ids.add(request_id)
            if operation != "robot_status":
                self._clear_assistant_source()
            self._normal_busy, self._normal_operation = True, operation
            self._publish_busy()
            self._update(error=None,
                         message={"scan": "Capturing and detecting cups…", "command": "Interpreting your command…",
                                  "start": "Scanning now to prepare a pick-all preview…",
                                  "select": "Checking the selected cup…", "confirm": "Executing the reviewed snapshot selection…",
                                  "batch": "Checking cups and available placement locations…",
                                  "cancel": "Cancelling the proposal…", "recovery": "Recording your acknowledgement…",
                                  "reset_home": "Resetting RAPID and sending both arms home…",
                                  "robot_status": "Reading controller status…", "speed": "Updating future movement speed…",
                                  "phase_speeds": "Updating future movement phase speeds…",
                                  "device_speeds": "Saving speeds for the next batch…",
                                  "pick_height": "Setting pickup height for the next batch…",
                                  "release_locations": "Releasing inspected placement locations…",
                                  "save_cup": "Saving a local cup reference…",
                                  "pick_saved": "Comparing the saved cup with the workspace snapshot…",
                                  "forget_cup": "Removing the saved reference…",
                                  "control_preview": "Preparing robot control preview…",
                                  "control_confirm": "Executing the reviewed robot control action…",
                                  "control_cancel": "Cancelling robot control preview…"}[operation])
            self._worker.submit(self._run, operation, copy.deepcopy(payload), self._generation, assistant_request_id)
        result = {"accepted": True}
        if assistant_request_id is not None:
            result["assistant_request_id"] = assistant_request_id
        return result

    def _run_stop(self):
        """Independent of the movement/model worker and its language lock."""
        shared_done = threading.Event()
        shared_failed = []
        shared_stop_error = "The shared failover stop was not confirmed; other workers may still be armed."
        runner = getattr(self.session, "failover", None)
        if runner is not None:
            def stop_shared():
                try:
                    runner.stop_batch()
                except BaseException:
                    shared_failed.append(True)
                finally:
                    shared_done.set()
            try:
                threading.Thread(target=stop_shared, name="cup-shared-stop", daemon=True).start()
            except RuntimeError:
                shared_failed.append(True)
                shared_done.set()

        def shared_failure():
            # Physical Stop has already been dispatched before this bounded
            # wait. A disconnected auxiliary service must not delay it.
            if runner is not None and (not shared_done.wait(timeout=1.0) or shared_failed):
                return shared_stop_error
            return None

        try:
            result = self.session.request_stop()
            shared_stop_error = shared_failure()
            dry_run = result.get("dry_run") is True
            stopped = result.get("stopped") is True
            state = "previewed" if dry_run else "confirmed" if stopped else "unconfirmed"
            message = result.get("message") or (
                "Software stop previewed; no robot request sent. New commands remain blocked." if dry_run else
                "The controller confirmed its software stop. Inspect the robot before recovery." if stopped else
                "Software stop is unconfirmed. Use the robot's physical emergency stop if needed.")
            if shared_stop_error:
                message += " " + shared_stop_error
            with self._lock:
                fields = {"stop": {"state": state, "dry_run": dry_run, "stopped": stopped, "message": message},
                          "message": message, "proposal": None, "scan_usable": False,
                          "recovery_required": True, "stop_requested": True}
                if state == "unconfirmed" or shared_stop_error:
                    fields["error"] = message
                self._update(**fields)
                self.event(message, "warning" if state != "unconfirmed" and not shared_stop_error else "error")
        except BaseException as error:
            shared_stop_error = shared_failure()
            message = f"Software stop is unconfirmed: {error}. Use the robot's physical emergency stop if needed."
            if shared_stop_error:
                message += " " + shared_stop_error
            self._update(stop={"state": "unconfirmed", "dry_run": self.mode != "live", "stopped": False, "message": message},
                         error=message, message=message, proposal=None, scan_usable=False,
                         recovery_required=True, stop_requested=True)
            self.event(message, "error")
        finally:
            with self._lock:
                self._stop_busy = False
                self._publish_busy()

    def _command(self, text):
        lower = text.strip().lower()
        if lower in ("scan", "capture"):
            self.language.cancel()
            return {"kind": "inventory", "inventory": self.session.scan()}
        if re.sub(r"\s+", " ", lower) in START_COMMANDS:
            return self.language.start()
        if lower == "cancel":
            self.language.cancel()
            return {"message": "Pending request cancelled. This does not stop an active robot movement."}
        if lower == "list":
            return {"kind": "inventory", "inventory": self.session.inventory}
        if re.sub(r"\s+", " ", lower) in ("goto all", "pick all", "pick all cups", "pick all available cups"):
            capture = self.session.inventory["capture"] if self.session.inventory else ""
            return self.language.propose_batch(capture_id=capture)
        match = re.fullmatch(r"(goto|hover)\s+([0-9]+)", lower)
        if match:
            capture = self.session.inventory["capture"] if self.session.inventory else ""
            return self.language.propose_selection(action=match[1], capture_id=capture, cup_id=int(match[2]))
        if lower.split()[0] in ("confirm", "reset", "home", "quit", "exit", "q"):
            raise SelectionError("Use the displayed controls for confirmation or recovery. Home is not a web command; use Robot controls.")
        named = self.language.named_command(text)
        if named is not None:
            return named
        if not self._state["llm_enabled"]:
            raise SelectionError("Free-form language is disabled in this command box. Use the Assistant tab for GPT-6 Astra.")
        return self.language.propose(text)

    def _run(self, operation, payload, generation, assistant_request_id=None):
        try:
            self._check_generation(generation)
            result = None
            if operation not in ("control_confirm", "robot_status"):
                self.controls.cancel()
            if operation in ("speed", "phase_speeds", "device_speeds", "pick_height", "control_preview", "control_confirm", "release_locations"):
                self.language.cancel()
            if operation == "start":
                result = self.language.start()
            elif operation == "failover_resume":
                self.language.cancel()
                result = self.session.failover.resume(payload["run_id"])
                if isinstance(result, str):
                    result = {"message": result}
            elif operation == "scan":
                self.language.cancel()
                result = {"kind": "inventory", "inventory": self.session.scan()}
            elif operation == "command":
                result = self._command(payload["text"])
            elif operation == "select":
                self.language.cancel()
                result = self.language.propose_selection(**{k: payload[k] for k in ("action", "capture_id", "cup_id")})
            elif operation == "batch":
                self.language.cancel()
                result = self.language.propose_batch(capture_id=payload["capture_id"])
            elif operation == "save_cup":
                result = self.language.save_cup(**{key: payload[key] for key in ("capture_id", "cup_id", "name")})
            elif operation == "pick_saved":
                result = self.language.propose_saved(payload["id"])
            elif operation == "forget_cup":
                result = self.language.forget_cup(payload["id"])
            elif operation == "confirm":
                pending = self.language.pending
                if not pending or any(payload[key] != pending["record"][key]
                                      for key in ("capture_id", "cup_id", "action")):
                    self.language.cancel()
                    raise SelectionError("This confirmation no longer matches the displayed selection. Select again.")
                self._prepare_progress(pending["record"])
                self._update(proposal=None)
                self._check_generation(generation)
                result = self.language.confirm(payload["token"])
                if self.mode != "live":
                    self.event("Planned steps only: " + " → ".join(job["name"].replace("_", " ")
                                                                  for job in result.get("jobs", [])))
            elif operation == "cancel":
                self.language.cancel()
                result = {"message": "Proposal cancelled. No movement requested."}
            elif operation == "recovery":
                self.language.cancel()
                recovery = self.session.acknowledge_recovery()
                with self._lock:
                    self._check_generation(generation)
                    self._update(stop_requested=False, stop=None)
                result = (recovery if isinstance(recovery, dict) else
                          {"message": "Inspection acknowledged. No robot movement sent. Scan again."})
            elif operation == "reset_home":
                result = self._reset_home(generation)
            elif operation == "robot_status":
                result = self.controls.refresh_status()
            elif operation == "speed":
                runner = getattr(self.session, "failover", None)
                if getattr(runner, "supports_device_speeds", False) is True:
                    speeds = runner.device_speed_settings()
                    speeds["primary"] = payload["speed"]
                    result = runner.set_device_speeds(speeds)
                else:
                    result = self.controls.set_speed(payload["speed"])
            elif operation == "device_speeds":
                runner = getattr(self.session, "failover", None)
                if getattr(runner, "supports_device_speeds", False) is not True:
                    raise SelectionError("Separate device speeds require the automatic failover workflow.")
                result = runner.set_device_speeds({role: payload[role]
                    for role in ("primary", "secondary", "tertiary")})
            elif operation == "pick_height":
                result = self.session.set_pick_height(payload["camera_z"])
            elif operation == "phase_speeds":
                result = self.session.set_phase_speeds({key: payload[key] for key in
                    ("pick_lift", "handover", "flip", "placement")})
            elif operation == "release_locations":
                result = self.session.release_locations(fingerprint=payload["fingerprint"],
                                                        acknowledged=payload["acknowledged"])
            elif operation == "control_preview":
                result = self.controls.propose(payload["action"], payload["arm"])
            elif operation == "control_confirm":
                result = self.controls.confirm(payload["token"])
            elif operation == "control_cancel":
                result = {"message": "Robot control preview cancelled. No command sent."}
            self._check_generation(generation)
            message = (result or {}).get("message")
            if (result or {}).get("kind") == "proposal":
                record = self.language.pending["record"]
                finish = ("return home" if record["motion_settings"]["home_after_cup"] else "finish at clearance poses")
                action = f"pick, handover, place and {finish}" if record["action"] in ("goto", "goto_all") else "hover only"
                target = ("Cups " + ", ".join(str(value) for value in record["cup_ids"])
                          if record["action"] == "goto_all" else f"Cup {record['cup_id']}")
                if "saved_cup" in record:
                    target += f" matched to saved reference {record['saved_cup']['name']}"
                message = f"{target} selected for {action}. Review the highlighted selection and destinations, then confirm."
            elif (result or {}).get("kind") == "inventory":
                inventory = result.get("inventory")
                count = len(inventory["cups"]) if inventory else 0
                message = f"{count} cup candidate(s) in the current scan. Select a cup to preview an action."
            elif (result or {}).get("kind") == "cup":
                cup = result["cup"]
                message = f"Cup {cup['id']}: {cup.get('blocked_reason') or cup['status']}."
            elif (result or {}).get("kind") in ("reply", "clarify"):
                message = "LLM response — no robot action requested: " + message
            if operation == "confirm" and (result or {}).get("kind") == "result" and self.mode == "live":
                if result["action"] == "goto_all":
                    # The batch result includes confirmed cup count and its
                    # actual completion reason. Do not replace it with a generic success.
                    message = result.get("message") or "Batch ended; inspect its result before starting another batch."
                elif result["action"] == "goto":
                    message = ("Robot reported the sequence complete. Select another available cup or scan again."
                               if self.session.scan_usable else
                               "Robot reported the sequence complete. A fresh scan is required before another pick. "
                               "Choose Scan workspace to select one cup, or Scan & prepare batch for a new batch.")
                else:
                    message = "Robot reported hover complete. Scan again."
            with self._lock:
                self._check_generation(generation)
                if (assistant_request_id is not None and (result or {}).get("kind") == "proposal"
                        and self.language.pending is not None
                        and result.get("token") == self.language.pending["token"]):
                    self._assistant_proposal_source = (self.language.pending["token"], assistant_request_id)
                self._update(message=message or "Done.")
                self.event(message or "Done.")
        except BaseException as error:
            # Keep all motion recovery decisions inside the existing CupSession.
            # Cancel any remaining interpretation so an error cannot resurrect it.
            try:
                self.language.cancel()
                self.controls.cancel()
            except BaseException:
                pass
            with self._lock:
                self._clear_assistant_source()
                if generation == self._generation:
                    self._update(error=str(error), message=f"Blocked: {error}")
                self.event(f"Blocked: {error}", "error")
        finally:
            try:
                if generation != self._generation:
                    self.session.scan_usable = False
                    try:
                        self.language.cancel()
                        self.controls.cancel()
                    except BaseException:
                        pass
                self.publish_session()
            finally:
                with self._lock:
                    self._normal_busy, self._normal_operation = False, None
                    self._publish_busy()

    def _run_reset_after_stop(self, generation):
        """Reset & home on the stop worker while the normal worker is still busy (after Stop)."""
        try:
            result = self._reset_home(generation, cancel_language=False)
            with self._lock:
                self._update(message=result["message"], error=None)
            self.event(result["message"])
        except Exception as error:
            with self._lock:
                self._update(error=str(error), message=str(error))
            self.event(str(error), "error")
        finally:
            with self._lock:
                self._stop_busy = False
                self._publish_busy()

    def _reset_home(self, generation, cancel_language=True):
        """Reset & home button: clear the gateway queue, RAPID reset, both arms home (robot_reset.py),
        then the same inspected recovery as Unblock failed batch. Moves both arms."""
        if cancel_language:          # not from the stop worker: the busy worker may hold the language lock
            self.language.cancel()
        if self.mode != "live":
            return {"message": "Preview mode: Reset & home sent nothing to the robot."}
        self._check_generation(generation)
        if not self._can_reset_home():
            raise SelectionError("Reset & home is unavailable for this controller.")
        message = self.session.reset_home()
        self.event(message)
        # Clear every pending action: the failed/stopped batch and its recovery block, the
        # latched stop, any pick or robot-control preview. Placement records stay (next scan rechecks).
        with self._lock:
            self._check_generation(generation)
            self.session.acknowledge_recovery()
            self.session.batch_progress = None
            self.controls.cancel()
            self._proposal_deadline = None
            self._control_deadline = None
            self._state["robot_controls"]["proposal"] = None
            self._update(stop_requested=False, stop=None, proposal=None, error=None)
        self.session.scan_usable = False
        return {"message": message + " All pending actions cleared. Scan again before the next pick."}

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._update(ready=False)
        with self._pose_lock:
            telemetry, self._telemetry = self._telemetry, None
        if telemetry is not None:
            telemetry.close()
        # Do not pretend closing a UI/server is a physical emergency stop.
        runner = getattr(self.session, "failover", None)
        if runner is not None:
            runner.close()
        finish_batch = getattr(self.session, "finish_batch_when_parked", None)
        if callable(finish_batch):
            finish_batch()
        self._worker.shutdown(wait=True, cancel_futures=False)
        self._stop_worker.shutdown(wait=True, cancel_futures=False)
        for resource in reversed(self._resources):
            resource.close()
