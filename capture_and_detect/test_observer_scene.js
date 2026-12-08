"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");
const { pathToFileURL } = require("node:url");

const asset = name => fs.readFileSync(path.join(__dirname, "web_static", name), "utf8");

function sceneBridge(framed = true) {
  const panel = { hidden: true }, listeners = new Map(), messages = [];
  const window = { location: { origin: "http://localhost:8088" },
    addEventListener: (name, handler) => listeners.set(name, handler) };
  window.parent = framed ? { postMessage: (data, origin) => messages.push({ data, origin }) } : window;
  vm.runInNewContext(asset("observer_scene.js"), { window, document: { getElementById: () => panel } });
  return { window, panel, messages, message: event => listeners.get("message")?.(event) };
}

test("framed scene waits for its same-origin parent and validates visibility messages", () => {
  const scene = sceneBridge();
  assert.equal(scene.panel.hidden, true);
  assert.equal(scene.messages.length, 1);
  assert.equal(scene.messages[0].data.type, "picker-observer-ready");
  assert.equal(scene.messages[0].origin, scene.window.location.origin);
  const valid = { source: scene.window.parent, origin: scene.window.location.origin,
    data: { type: "picker-observer-visibility", visible: true } };
  for (const event of [
    { ...valid, source: {} }, { ...valid, origin: "https://untrusted.invalid" },
    { ...valid, data: { type: "other", visible: true } },
    { ...valid, data: { type: "picker-observer-visibility", visible: "true" } },
    { ...valid, data: null },
  ]) {
    scene.message(event);
    assert.equal(scene.panel.hidden, true);
  }
  scene.message(valid);
  assert.equal(scene.panel.hidden, false);
  scene.message({ ...valid, data: { type: "picker-observer-visibility", visible: false } });
  assert.equal(scene.panel.hidden, true);
});

test("direct scene opens without requiring an iframe parent", () => {
  const scene = sceneBridge(false);
  assert.equal(scene.panel.hidden, false);
  assert.equal(scene.messages.length, 0);
});

test("audience scene reuses one viewer and exposes no numeric telemetry or controls", () => {
  const html = asset("observer_scene.html");
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  assert.equal(new Set(ids).size, ids.length);
  for (const id of ["view-scene", "scene-canvas-host", "scene-status", "scene-badge"])
    assert.ok(ids.includes(id));
  assert.match(html, /data-pose-url="\/api\/observer\/pose"/);
  assert.match(html, /data-scene-theme="audience"/);
  assert.match(html, /id="view-scene"[^>]+\bhidden>/);
  assert.equal((html.match(/src="\/static\/3d\/viewer3d\.js"/g) || []).length, 1);
  assert.doesNotMatch(html, /<button|<input|<table|<output/);
});

const sceneState = () => ({
  read_only: true, scene_available: true, instance_id: "worker-1", pose_clock_id: "worker-1",
  devices: { active_id: "mac" }, device_epoch: "selection-1", motion: { tag_offset_mm: [10, -5, 0] },
  inventory: { capture: "scan-1", cups: [{ id: 1, robot_mm: { x: 200, y: 120 }, diameter: 65.2,
    status: "available", pick_available: true, motion: {
      completed_steps: ["grip_cup", "right_grip", "left_release", "right_release"],
      done_at: { grip_cup: 1, right_grip: 2, left_release: 2.2, right_release: 3 },
      placement: { id: 2, x: 420, y: -320, z: 180 },
    } }], tray: { corners: [[100, 50], [300, 50], [300, 250], [100, 250]],
      wall_height_mm: 100, pin_height_mm: 60,
      pin_rows: [{ pins: [[120, 80], [148, 82], [179, 79], [210, 80], [241, 83], [270, 81]] }] } },
  placement_grid: { locations: [{ id: 2, x: 420, y: -320, occupied: false, reserved: true, vision_blocked: false }] },
});
const poseState = (now = 0) => ({ source: "live", clock_id: "worker-1", device_id: "mac",
  device_epoch: "selection-1", now, arms: Object.fromEntries(["left", "right"].map(arm => [arm,
    { joints: [0, -130, 30, 0, 40, 0], arm_angle: arm === "left" ? 135 : -135, gripper: 10, t: now }])) });

// Exercise the actual scene/pose pollers, clock pairing and scene graph. Only
// HTTP, browser APIs and canvas labels are replaced; no WebGL or hardware runs.
async function observerViewer() {
  const moduleUrl = name => pathToFileURL(path.join(__dirname, "web_static/3d", name)).href;
  const three = await import(moduleUrl("three-bundle.min.js"));
  const interpolation = await import(moduleUrl("pose_interpolation.js"));
  const { cupHolder } = await import(moduleUrl("cup_holding.js"));
  const panel = { hidden: true, dataset: { sceneTheme: "audience", poseUrl: "/api/observer/pose" } };
  const ids = { "view-scene": panel, "scene-canvas-host": { closest: () => null },
    "scene-status": { textContent: "" }, "scene-badge": { textContent: "", dataset: {} } };
  let now = 1000, sequence = 0;
  const calls = [], timers = new Map(), responses = new Map();
  const context = vm.createContext({ ...three, ...interpolation, cupHolder, AbortController,
    document: { getElementById: id => ids[id] || null, addEventListener() {}, visibilityState: "visible" },
    window: { addEventListener() {} }, performance: { now: () => now },
    MutationObserver: class { observe() {} }, cancelAnimationFrame() {},
    setTimeout: (callback, delay) => { const id = ++sequence; timers.set(id, { callback, delay }); return id; },
    clearTimeout: id => timers.delete(id),
    fetch: async (url, options) => {
      assert.ok(["/api/observer/scene-state", "/api/observer/pose"].includes(url));
      assert.ok(options.method === undefined || options.method === "GET", "Scene observation never sends a command");
      calls.push({ url, options });
      const answer = responses.get(url);
      if (typeof answer === "function") return answer();
      return { ok: true, redirected: false, json: async () => answer };
    },
  });
  const viewer = asset("3d/viewer3d.js").replace(/^import\s+[\s\S]*?\sfrom\s+"[^"\n]+";\s*/gm, "");
  vm.runInContext(viewer, context);
  const scene = vm.runInContext(`
    started = running = true; pollGeneration = 1;
    model = { robot: new Group() };
    cupLayer = new Group(); labelLayer = new Group(); gridLayer = new Group(); trayLayer = new Group();
    labelSprite = () => new Sprite(new SpriteMaterial());
    for (const name of ["left", "right"]) arms[name] = { root: new Group(), mount: new Group(),
      track: new JointTrack(), shown: false, fingers: [], gripCentre: 0.18 };
    ({ cups, arms, cupLayer, gridLayer, trayLayer })`, context);
  return { ...scene, context, calls, timers, ids,
    setScene: value => responses.set("/api/observer/scene-state", value),
    setPose: value => responses.set("/api/observer/pose", value),
    pollScene: () => vm.runInContext("pollScene(1)", context),
    pollPose: () => vm.runInContext("pollPose(1)", context),
    hide: () => vm.runInContext("setRunning(false)", context),
    frame(serverTime) { now = (serverTime + 1) * 1000; vm.runInContext("updateCups()", context); },
    status: () => vm.runInContext("describePose()", context),
  };
}

test("audience scene polls the full source and renders real cups, placement cells and tray pins", async () => {
  const view = await observerViewer(); view.setScene(sceneState()); await view.pollScene();
  assert.equal(view.cups.size, 1);
  const cup = view.cups.get(1);
  assert.ok(Math.abs(cup.sourceX - .21) < 1e-9); assert.ok(Math.abs(cup.sourceY - .115) < 1e-9);
  assert.equal(view.gridLayer.children.length, 1);
  assert.equal(view.trayLayer.children.length, 16, "Four walls and six measured pins with heads are rendered");
  for (const [index, [x, y]] of sceneState().inventory.tray.pin_rows[0].pins.entries()) {
    const rod = view.trayLayer.children[4 + index * 2], head = view.trayLayer.children[5 + index * 2];
    assert.equal(rod.position.x, x / 1000); assert.equal(rod.position.y, y / 1000);
    assert.equal(head.position.x, x / 1000); assert.equal(head.position.y, y / 1000);
    assert.equal(rod.position.z, .03); assert.equal(head.position.z, .06);
  }
  view.setPose(poseState()); await view.pollPose();
  assert.equal(view.cups.get(1), cup, "Frequent pose updates must not replace the full scene with clock-only data");
  assert.equal(view.gridLayer.children.length, 1); assert.equal(view.trayLayer.children.length, 16);
  assert.equal(view.ids["scene-badge"].textContent, "LIVE SCENE");
});

test("observer handling follows confirmed cup steps on the matching worker playback clock", async () => {
  const view = await observerViewer(); view.setScene(sceneState()); await view.pollScene();
  view.setPose(poseState()); await view.pollPose();
  vm.runInContext("playbackDelay = 0.4", view.context);
  const cup = view.cups.get(1);
  view.frame(1.1); assert.equal(cup.group.parent, view.cupLayer);
  view.frame(1.5); assert.equal(cup.group.parent, view.arms.left.mount);
  view.frame(2.7); assert.equal(cup.group.parent, view.arms.right.mount);
  view.frame(3.5); assert.equal(cup.group.parent, view.cupLayer);
  assert.deepEqual(cup.group.position.toArray(), [.42, -.32, .0475]);
  assert.equal(cup.group.rotation.x, 0, "The released cup is upright at its recorded placement");
});

test("worker switch clears old cups and pose tracks and rejects the previous worker clock", async () => {
  const view = await observerViewer(); view.setScene(sceneState()); await view.pollScene();
  view.setPose(poseState()); await view.pollPose();
  assert.ok(view.arms.left.track.latest);
  const next = sceneState();
  next.pose_clock_id = next.instance_id = "worker-2"; next.devices.active_id = "pi"; next.device_epoch = "selection-2";
  next.inventory.capture = "scan-2"; next.inventory.cups[0].id = 2; next.inventory.cups[0].motion = null;
  view.setScene(next); await view.pollScene();
  assert.equal(view.cups.has(1), false); assert.equal(view.cups.has(2), true); assert.equal(view.arms.left.track.latest, null);
  await view.pollPose(); assert.equal(view.arms.left.track.latest, null, "Old pose cannot animate the new worker's scene");
  view.setPose({ ...poseState(), clock_id: "worker-2", device_id: "pi", device_epoch: "selection-2" });
  await view.pollPose(); assert.ok(view.arms.left.track.latest);
});

test("returning to the same worker still rejects pose data from its earlier selection epoch", async () => {
  const view = await observerViewer(); view.setScene(sceneState()); await view.pollScene();
  view.setPose(poseState()); await view.pollPose(); const previousCup = view.cups.get(1);
  const next = sceneState(); next.device_epoch = "selection-after-return";
  view.setScene(next); await view.pollScene();
  assert.notEqual(view.cups.get(1), previousCup); assert.equal(view.arms.left.track.latest, null);
  await view.pollPose(); assert.equal(view.arms.left.track.latest, null);
  view.setPose({ ...poseState(), device_epoch: "selection-after-return" }); await view.pollPose();
  assert.ok(view.arms.left.track.latest);
});

test("gateway-only source clears worker overlays and reports pose-only instead of inventing cups", async () => {
  const view = await observerViewer(); view.setScene(sceneState()); await view.pollScene();
  view.setScene({ read_only: true, scene_available: false, pose_clock_id: "gateway-1",
    inventory: null, placement_grid: null, motion: null });
  await view.pollScene();
  view.setPose({ ...poseState(), clock_id: "gateway-1", device_id: null, device_epoch: null }); await view.pollPose();
  assert.equal(view.cups.size, 0); assert.equal(view.gridLayer.children.length, 0); assert.equal(view.trayLayer.children.length, 0);
  assert.equal(view.ids["scene-badge"].textContent, "LIVE POSE");
  assert.match(view.ids["scene-status"].textContent, /cup data is not shared/);
});

test("failed scene reads retain labelled last evidence without pretending the scene is live", async () => {
  const view = await observerViewer(); view.setScene(sceneState()); await view.pollScene();
  view.setPose(poseState()); await view.pollPose(); const cup = view.cups.get(1);
  for (const answer of [() => ({ ok: false }), () => ({ ok: true, redirected: true }),
    { ...sceneState(), read_only: false }, { ...sceneState(), scene_available: undefined }]) {
    view.setScene(answer); await view.pollScene();
    assert.equal(view.cups.get(1), cup); assert.equal(view.ids["scene-badge"].textContent, "SCENE STALE");
    assert.match(view.ids["scene-status"].textContent, /Last received/);
  }
});

test("hiding the observer aborts an in-flight scene read and ignores its late response", async () => {
  const view = await observerViewer(); let respond;
  view.setScene(() => new Promise(resolve => { respond = resolve; }));
  const pending = view.pollScene(); view.hide();
  assert.equal(view.calls[0].options.signal.aborted, true);
  respond({ ok: true, redirected: false, json: async () => sceneState() }); await pending;
  assert.equal(view.cups.size, 0); assert.equal(view.gridLayer.children.length, 0); assert.equal(view.trayLayer.children.length, 0);
  assert.equal(view.timers.size, 0, "No scene poll is scheduled by a hidden response");
});
