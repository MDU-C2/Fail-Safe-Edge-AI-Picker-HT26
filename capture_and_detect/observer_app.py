"""Shared observer routes and independent, loopback-only Windows/Mac viewer."""

import argparse
import asyncio
from contextlib import asynccontextmanager
import math
from pathlib import Path

from gateway_observer import (DemoObserver, GatewayObserver, diagnostics_token,
                              unavailable_pose, unavailable_scene, unavailable_snapshot)

STATIC = Path(__file__).resolve().parent / "web_static"
OBSERVER_ASSETS = {
    "observer.js": "text/javascript", "observer.css": "text/css",
    "observer_scene.js": "text/javascript", "observer_scene.css": "text/css",
    "3d/viewer3d.js": "text/javascript", "3d/pose_interpolation.js": "text/javascript",
    "3d/cup_holding.js": "text/javascript", "3d/three-bundle.min.js": "text/javascript",
    "3d/yumi_model.json": "application/json", "3d/yumi_model.bin": "application/octet-stream",
}


def observer_page():
    # One component serves the main dashboard tab and standalone viewer.
    source = (STATIC / "index.html").read_text(encoding="utf-8")
    panel = source.split("<!-- OBSERVER START -->", 1)[1].split("<!-- OBSERVER END -->", 1)[0]
    panel = panel.replace('tabindex="0" hidden>', 'tabindex="0">', 1).replace('role="tabpanel"', 'role="region"', 1)
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Observer · Picker Lab</title><link rel="stylesheet" href="/static/observer.css">'
            '<script src="/static/observer.js" defer></script></head>'
            '<body class="observer-standalone"><main class="observer-shell">'
            + panel + '</main></body></html>')


def _number(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


def _text(value):
    return value if isinstance(value, str) else None


def _scalar(value):
    return value if isinstance(value, (str, bool)) else _number(value)


def _vector(value, length):
    if not isinstance(value, (list, tuple)) or len(value) != length:
        return None
    result = [_number(item) for item in value]
    return result if all(item is not None for item in result) else None


def _point(value):
    if not isinstance(value, dict):
        return None
    return {key: _number(value.get(key)) for key in ("x", "y", "z") if key in value}


def _cup_motion(value):
    if not isinstance(value, dict):
        return None
    steps = value.get("completed_steps")
    steps = [step for step in steps if isinstance(step, str)] if isinstance(steps, list) else []
    times = value.get("done_at")
    times = times if isinstance(times, dict) else {}
    return {"completed_steps": steps,
            "done_at": {step: _number(times[step]) for step in steps if step in times},
            "placement": _point(value.get("placement"))}


def _tray_row(value):
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("pins"), list):
        pins = [point for item in value["pins"] if (point := _vector(item, 2)) is not None]
        return {"pins": pins} if pins else None
    # Older workers may still publish the previous row geometry during rollout.
    start, end = _vector(value.get("start"), 2), _vector(value.get("end"), 2)
    if start is not None and end is not None:
        return {"start": start, "end": end, "half_width_mm": _number(value.get("half_width_mm"))}
    return None


def _tray(value):
    if not isinstance(value, dict):
        return None
    corners = value.get("corners")
    rows = value.get("pin_rows")
    return {"corners": [point for item in corners if (point := _vector(item, 2)) is not None]
            if isinstance(corners, list) else [],
            **{key: _number(value.get(key)) for key in ("wall_height_mm", "pin_height_mm", "pin_spacing_mm")},
            "pin_rows": [projected for row in rows if (projected := _tray_row(row)) is not None]
            if isinstance(rows, list) else []}


def scene_projection(state):
    """Only fields consumed by viewer3d; no commands, tokens or private state.

    Preserve the worker's pose identity and DONE timestamps unchanged so cup
    transfers use the same playback clock as the main dashboard's 3D view.
    """
    if not isinstance(state, dict):
        raise ValueError("Scene state unavailable")
    inventory = state.get("inventory")
    visible_inventory = None
    if isinstance(inventory, dict):
        cups = inventory.get("cups")
        visible_inventory = {"capture": _scalar(inventory.get("capture")), "tray": _tray(inventory.get("tray")),
                             "cups": [{"id": _scalar(cup.get("id")), "robot_mm": _point(cup.get("robot_mm")),
                                       "diameter": _number(cup.get("diameter")), "status": _text(cup.get("status")),
                                       "pick_available": cup.get("pick_available") is True,
                                       "motion": _cup_motion(cup.get("motion"))}
                                      for cup in cups if isinstance(cup, dict)] if isinstance(cups, list) else []}
    grid = state.get("placement_grid")
    visible_grid = None
    if isinstance(grid, dict):
        locations = grid.get("locations")
        visible_grid = {"locations": [{"id": _scalar(place.get("id")), "x": _number(place.get("x")),
                                       "y": _number(place.get("y")),
                                       **{key: place.get(key) is True for key in ("occupied", "reserved", "vision_blocked")}}
                                      for place in locations if isinstance(place, dict)] if isinstance(locations, list) else []}
    motion, devices = state.get("motion"), state.get("devices")
    return {"read_only": True, "scene_available": True,
            "instance_id": _text(state.get("instance_id")), "pose_clock_id": _text(state.get("pose_clock_id")),
            "devices": {"active_id": _text(devices.get("active_id")) if isinstance(devices, dict) else None},
            "device_epoch": _scalar(state.get("device_epoch")),
            "inventory": visible_inventory, "placement_grid": visible_grid,
            "motion": {"tag_offset_mm": (_vector(motion.get("tag_offset_mm"), 3)
                                          or _vector(motion.get("tag_offset_mm"), 2))} if isinstance(motion, dict) else None}


def pose_projection(pose):
    """Keep the main viewer's numeric pose/identity; redact transport errors."""
    if not isinstance(pose, dict):
        return unavailable_pose()
    arms = pose.get("arms") if isinstance(pose.get("arms"), dict) else {}
    readings = {}
    for arm in ("left", "right"):
        reading = arms.get(arm)
        if not isinstance(reading, dict):
            readings[arm] = None
            continue
        joints, angle, timestamp = _vector(reading.get("joints"), 6), _number(reading.get("arm_angle")), _number(reading.get("t"))
        gripper = _number(reading.get("gripper"))
        readings[arm] = ({"joints": joints, "arm_angle": angle, "t": timestamp,
                          "gripper": gripper if gripper is not None and 0 <= gripper <= 25 else None,
                          **({"gripper_t": _number(reading["gripper_t"])} if "gripper_t" in reading else {})}
                         if joints is not None and angle is not None and timestamp is not None else None)
    return {"source": pose.get("source") if pose.get("source") in ("live", "simulated", "unavailable") else "unavailable",
            "clock_id": _text(pose.get("clock_id")), "device_id": _text(pose.get("device_id")),
            "device_epoch": _scalar(pose.get("device_epoch")), "now": _number(pose.get("now")), "arms": readings,
            "error": "Robot pose unavailable; retained readings may be stale." if pose.get("error") else None}


def install_observer_routes(app, monitor, *, scene_controller=None):
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

    @app.api_route("/api/observer", methods=["GET", "HEAD"])
    def observer_snapshot():
        # The audience pose reader handles RWS joints/grippers. The overview
        # must not start a second set of RWS detail reads alongside it.
        return monitor.snapshot(overview=True) if monitor is not None else unavailable_snapshot()

    @app.api_route("/api/observer/pose", methods=["GET", "HEAD"])
    def observer_pose():
        if scene_controller is None:
            return monitor.pose_snapshot() if monitor is not None else unavailable_pose()
        read = getattr(scene_controller, "robot_pose", None)
        try:
            return pose_projection(read()) if callable(read) else unavailable_pose()
        except Exception:
            return {**unavailable_pose(), "error": "Robot pose unavailable."}

    @app.api_route("/api/observer/scene-state", methods=["GET", "HEAD"])
    def observer_scene_state():
        if scene_controller is None:
            return monitor.scene_snapshot() if monitor is not None else unavailable_scene()
        try:
            return scene_projection(scene_controller.state())
        except Exception:
            # Retain the last browser scene on failure, rather than replacing
            # cups with invented or unrelated state. Never expose exception text.
            return JSONResponse({"detail": "Observer scene unavailable.", "read_only": True}, status_code=503)

    @app.api_route("/observer/scene", methods=["GET", "HEAD"])
    def observer_scene():
        return FileResponse(STATIC / "observer_scene.html")

    @app.api_route("/observer", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def focused_observer():
        return observer_page()


def create_observer_app(monitor, port=8088):
    from fastapi import FastAPI, Request
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

    @asynccontextmanager
    async def lifespan(app):
        try:
            if monitor is not None:
                monitor.start()
            yield
        finally:
            if monitor is not None:
                await asyncio.to_thread(monitor.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    @app.middleware("http")
    async def readonly_local(request: Request, call_next):
        host = request.headers.get("host", "").lower()
        if host not in hosts or request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            return JSONResponse({"detail": "Open this observer on localhost."}, status_code=403)
        if request.headers.get("origin") not in (None, "http://" + host):
            return JSONResponse({"detail": "Cross-origin requests are not allowed."}, status_code=403)
        if request.method not in ("GET", "HEAD"):
            return JSONResponse({"detail": "This observer is read-only."}, status_code=405)
        response = await call_next(request)
        ancestors = "'self'" if request.url.path == "/observer/scene" else "'none'"
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer",
                                 "Permissions-Policy": "microphone=(), camera=(), geolocation=()",
                                 "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-src 'self'; frame-ancestors " + ancestors + "; base-uri 'none'; form-action 'none'"})
        return response

    install_observer_routes(app, monitor)

    @app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def index():
        return observer_page()

    @app.api_route("/static/{asset:path}", methods=["GET", "HEAD"])
    def static_asset(asset: str):
        if asset not in OBSERVER_ASSETS:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return FileResponse(STATIC / asset, media_type=OBSERVER_ASSETS[asset])

    return app


def main(argv=None):
    parser = argparse.ArgumentParser(description="Open a read-only gateway observer. No picker or robot controller is started.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="Gateway address, e.g. http://192.168.125.20:8000")
    source.add_argument("--demo", action="store_true", help="Show explicitly simulated readings without a gateway")
    parser.add_argument("--token-file", type=Path, help="Diagnostics token file; otherwise GATEWAY_DIAG_TOKEN / client_tokens.json")
    parser.add_argument("--port", type=int, default=8088)
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        parser.error("Port must be between 1024 and 65535.")
    try:
        monitor = DemoObserver() if args.demo else GatewayObserver(args.url, diagnostics_token(args.token_file))
    except (OSError, ValueError):
        parser.error("Cannot configure the observer. Check the gateway URL and diagnostics token file.")
    import uvicorn
    print(f"Observer: http://127.0.0.1:{args.port}", flush=True)
    print("Read-only monitoring. No picker, model or control lease is started.", flush=True)
    uvicorn.run(create_observer_app(monitor, args.port), host="127.0.0.1", port=args.port,
                access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
