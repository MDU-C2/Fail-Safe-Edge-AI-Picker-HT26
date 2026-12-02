/* 3D view of the YuMi cell: live joint angles from /api/robot-pose, cups and
 * placement locations from /api/state. Read-only: this module never POSTs.
 *
 * Everything is in the YuMi base frame (wobj0), metres, z up. The model and
 * its joint frames come from tools/build_yumi_model.py. Nothing loads until the
 * 3D tab is first opened, and polling runs only while the tab is visible.
 */
import {
  AmbientLight, BufferAttribute, BufferGeometry, CanvasTexture, CircleGeometry, Color, CylinderGeometry,
  DirectionalLight, DoubleSide, GridHelper, Group, HemisphereLight, Mesh, MeshStandardMaterial, Object3D,
  PCFShadowMap, PerspectiveCamera, PlaneGeometry, SRGBColorSpace, Scene, Sprite,
  SpriteMaterial, Vector3, WebGLRenderer, OrbitControls,
} from "./three-bundle.min.js";
import { ClockSync, JointTrack, PoseSource } from "./pose_interpolation.js";
import { cupHolder } from "./cup_holding.js";

// /api/robot-pose only returns the dashboard's latest readings; it never waits
// for the gateway. One shared, rate-limited reader talks to the gateway
// (robot_telemetry.py), so polling this often costs the robot nothing.
const POSE_INTERVAL_MS = 100;
const STALE_AFTER_S = 1.5;        // older readings are flagged on screen
const MAX_GAP_S = 1.0;            // never interpolate across a longer gap
const DELAY_LIMITS_S = [0.08, 0.6];// bound the display buffer, even if telemetry slows
const PLAYBACK_HEADROOM_S = 0.03;
// Gateway gripper position is the travel of EACH finger in mm (0 closed .. 25),
// as handover_plan uses it: finger gap = closed gap + 2 * position.
const FINGER_M_PER_MM = 0.001;
const CUP_HEIGHT_M = 0.095;
const CUP_DEFAULT_BASE_M = 0.07;    // base diameter when the scan has none
const CUP_RIM_SCALE = 1.25;        // rim radius / base radius
const CELL_SIZE_M = 0.074;         // 80 mm grid pitch, drawn with a small gap
const CAMERA_HOME = { position: [1.9, -1.25, 1.15], target: [0.3, 0, 0.25] };
const BASE_FOV = 40;          // vertical, degrees, on panels at least WIDE_ASPECT wide
const WIDE_ASPECT = 1.1;

const DEG = Math.PI / 180;
const panel = document.getElementById("view-scene");
const audience = panel?.dataset?.sceneTheme === "audience";
const poseUrl = panel?.dataset?.poseUrl || "/api/robot-pose";
const sceneUrl = audience ? "/api/observer/scene-state" : null;
const cameraHome = CAMERA_HOME; // Frame the complete cell, including tray and placement cups.
const host = document.getElementById("scene-canvas-host");
const statusText = document.getElementById("scene-status");
const statusBadge = document.getElementById("scene-badge");
const resetButton = document.getElementById("scene-reset-view");
const fullButton = document.getElementById("scene-full-screen");
const exitFullButton = document.getElementById("scene-exit-full");
const overlayBadge = document.getElementById("scene-badge-overlay");
const scenePanel = host?.closest(".scene-panel");
const cupToggle = document.getElementById("scene-show-cups");
const gridToggle = document.getElementById("scene-show-grid");
const trayToggle = document.getElementById("scene-show-tray");

let started = false;
let renderer, scene, camera, controls, model, cupLayer, labelLayer, gridLayer, trayLayer, tableZ = 0;
let running = false, poseTimer = null, lastFrame = 0;
let sceneTimer = null, sceneAbort = null, sceneReceivedAt = null, sceneConnected = false;
let sceneAvailable = false;
let animationFrame = null;
let pollGeneration = 0;
let poseSource = "connecting", poseError = null;
let playbackDelay = DELAY_LIMITS_S[0];
const clock = new ClockSync();
const source = new PoseSource();
const arms = {};   // arm -> { joints, track, gripperTrack, shown, fingers }

function setStatus(badge, text, tone) {
  for (const element of [statusBadge, overlayBadge]) {
    if (!element) continue;
    element.textContent = badge;        // the overlay copy stays visible in full screen
    element.dataset.tone = tone;
  }
  statusText.textContent = text;
}

// ---------------------------------------------------------- full screen ----

function isFullScreen() {
  return document.fullscreenElement === host || Boolean(scenePanel?.classList.contains("scene-expanded"));
}

function syncFullScreenButton() {
  if (!fullButton) return;
  const full = isFullScreen();
  fullButton.textContent = full ? "Exit full screen" : "Full screen";
  fullButton.setAttribute("aria-pressed", String(full));
}

async function enterFullScreen() {
  if (host.requestFullscreen && document.fullscreenEnabled !== false) {
    try {
      await host.requestFullscreen({ navigationUI: "hide" });
      return;
    } catch { /* not allowed here: fill the window instead */ }
  }
  scenePanel?.classList.add("scene-expanded");
  document.body.classList.add("scene-expanded-open");
  syncFullScreenButton();
  exitFullButton?.focus();
}

function exitFullScreen() {
  const wasExpanded = scenePanel?.classList.contains("scene-expanded");
  if (document.fullscreenElement === host) document.exitFullscreen?.().catch(() => {});
  scenePanel?.classList.remove("scene-expanded");
  document.body.classList.remove("scene-expanded-open");
  syncFullScreenButton();
  if (wasExpanded) fullButton?.focus();
}

// ---------------------------------------------------------------- model ----

function geometryFrom(buffer, part) {
  const geometry = new BufferGeometry();
  const n = part.vertices;
  geometry.setAttribute("position", new BufferAttribute(new Float32Array(buffer, part.positions, n * 3), 3));
  geometry.setAttribute("normal", new BufferAttribute(new Int8Array(buffer, part.normals, n * 3), 3, true));
  const Index = part.index_type === "uint16" ? Uint16Array : Uint32Array;
  geometry.setIndex(new BufferAttribute(new Index(buffer, part.indices, part.index_count), 1));
  geometry.computeBoundingSphere();
  return geometry;
}

function meshFrom(buffer, manifest, name) {
  const part = manifest.parts[name];
  const material = new MeshStandardMaterial({ color: new Color(part.color), roughness: 0.55, metalness: 0.05 });
  const mesh = new Mesh(geometryFrom(buffer, part), material);
  mesh.name = name;
  mesh.castShadow = mesh.receiveShadow = true;
  return mesh;
}

function fixedFrame(columnMajor) {
  const frame = new Object3D();
  frame.matrixAutoUpdate = false;
  frame.matrix.fromArray(columnMajor);
  return frame;
}

async function loadModel() {
  const [manifest, buffer] = await Promise.all([
    fetch("/static/3d/yumi_model.json", { credentials: "same-origin" }).then((r) => {
      if (!r.ok) throw new Error(`model manifest: HTTP ${r.status}`); return r.json(); }),
    fetch("/static/3d/yumi_model.bin", { credentials: "same-origin" }).then((r) => {
      if (!r.ok) throw new Error(`model data: HTTP ${r.status}`); return r.arrayBuffer(); }),
  ]);
  const robot = new Group();
  robot.name = "yumi";
  robot.add(meshFrom(buffer, manifest, "body"));
  for (const arm of ["left", "right"]) {
    const spec = manifest.arms[arm];
    const joints = [];
    let root = null;
    let parent = robot;
    spec.joints.forEach((origin, index) => {
      const frame = fixedFrame(origin);
      if (index === 0) { root = frame; root.visible = false; }
      const joint = new Object3D();          // rotates about its local z
      frame.add(joint);
      joint.add(meshFrom(buffer, manifest, spec.links[index]));
      parent.add(frame);
      joints.push(joint);
      parent = joint;
    });
    // Each arm's own gripper (the left one has custom cup fingers): body, and
    // fingers that slide along their axis by 1 mm per gripper position.
    const gripper = manifest.grippers[arm];
    const mount = fixedFrame(manifest.gripper_mount);
    mount.add(meshFrom(buffer, manifest, gripper.body));
    const fingers = gripper.fingers.map(({ part, matrix, axis }) => {
      const seat = fixedFrame(matrix);
      const finger = meshFrom(buffer, manifest, part);
      seat.add(finger);
      mount.add(seat);
      return { mesh: finger, axis: new Vector3(...axis), current: 0 };
    });
    parent.add(mount);
    arms[arm] = { root, mount, joints, fingers, gripCentre: gripper.cup_grip_centre_m,
                  track: new JointTrack({ maxGap: MAX_GAP_S }),
                  gripperTrack: new JointTrack({ maxGap: MAX_GAP_S }), shown: false };
  }
  robot.visible = false;   // until the first reading: never show a made-up pose
  return { robot, manifest };
}

// Gateway order is rax_1..rax_6 + arm_angle (eax_a); on the YuMi the arm
// angle is physically the third joint, so the kinematic chain is
// rax_1, rax_2, eax_a, rax_3, rax_4, rax_5, rax_6.
function chainAngles(reading) {
  const [a1, a2, a3, a4, a5, a6] = reading.joints;
  return [a1, a2, reading.arm_angle, a3, a4, a5, a6].map((value) => value * DEG);
}

function applyPose(dt) {
  if (!clock.ready) return;
  // One measured interval gives interpolation its next point. Buffering nearly
  // two intervals added another ~0.4 s at the live reader's rate. Keep only a
  // small delivery margin, and hold the last measured pose if data arrives late.
  // Adapt slowly so changing the buffer cannot rewind the playback timeline.
  const intervals = Object.values(arms).flatMap((arm) => [arm.track.interval(), arm.gripperTrack.interval()])
    .filter((v) => v !== null);
  const wanted = intervals.length ? Math.max(...intervals) + PLAYBACK_HEADROOM_S : DELAY_LIMITS_S[0];
  const target = Math.min(DELAY_LIMITS_S[1], Math.max(DELAY_LIMITS_S[0], wanted));
  playbackDelay += (target - playbackDelay) * Math.min(1, dt * 0.5);
  const renderTime = clock.serverTime(performance.now() / 1000) - playbackDelay;
  for (const arm of Object.values(arms)) {
    const angles = arm.track.sample(renderTime);
    if (angles) {
      arm.joints.forEach((joint, i) => { joint.rotation.z = angles[i]; });
      arm.shown = true;
      arm.root.visible = true;
    }
    // Grippers are measured separately from joints. Use their own sample
    // timestamps on the same playback clock, rather than repeatedly chasing
    // a stale opening stamped with a newer arm-joint reading.
    const opening = arm.gripperTrack.sample(renderTime);
    if (opening) {
      for (const finger of arm.fingers) {
        finger.current = opening[0];
        finger.mesh.position.copy(finger.axis).multiplyScalar(finger.current);
      }
    }
  }
  model.robot.visible = Object.values(arms).some((arm) => arm.shown);
}

function acceptPose(payload, receivedSeconds) {
  if (!source.accepts(payload)) return;
  poseSource = payload?.source || "unavailable";
  poseError = payload?.error || null;
  clock.observe(receivedSeconds, payload?.now);
  for (const [name, arm] of Object.entries(arms)) {
    const reading = payload?.arms?.[name];
    if (!reading) continue;
    if (Array.isArray(reading.joints) && reading.joints.length === 6
        && reading.joints.every(Number.isFinite) && Number.isFinite(reading.arm_angle)) {
      arm.track.push(reading.t, chainAngles(reading));
    }
    // Older device services lack gripper_t; retain their joint-time behavior
    // only when the independent timestamp field is absent, never when invalid.
    const gripperTime = Object.hasOwn(reading, "gripper_t") ? reading.gripper_t : reading.t;
    if (Number.isFinite(reading.gripper) && reading.gripper >= 0 && reading.gripper <= 25
        && Number.isFinite(gripperTime)) {
      arm.gripperTrack.push(gripperTime, [reading.gripper * FINGER_M_PER_MM]);
    }
  }
}

function acceptScene(state) {
  if (source.scene(state)) {
    clock.offsets.length = 0;
    playbackDelay = DELAY_LIMITS_S[0];
    poseSource = "connecting";
    poseError = null;
    for (const arm of Object.values(arms)) {
      arm.track = new JointTrack({ maxGap: MAX_GAP_S });
      arm.gripperTrack = new JointTrack({ maxGap: MAX_GAP_S });
      arm.shown = arm.root.visible = false;
      arm.fingers.forEach((finger) => { finger.current = 0; finger.mesh.position.set(0, 0, 0); });
    }
    model.robot.visible = false;
    for (const entry of cups.values()) disposeCup(entry);
    cups.clear();
    cupCapture = null;
    gridKey = "";
  }
  syncCups(state?.inventory, state?.motion?.tag_offset_mm);
  renderGrid(state?.placement_grid, tableZ);
  renderTray(state?.inventory?.tray, tableZ);
}

function describePose() {
  if (audience && (!sceneConnected || sceneReceivedAt === null || performance.now() - sceneReceivedAt > 3000)) {
    setStatus(sceneReceivedAt === null ? "CONNECTING" : "SCENE STALE", sceneReceivedAt === null
      ? "Waiting for the 3D scene" : "Last received cups and tray · scene connection interrupted", sceneReceivedAt === null ? "info" : "warn");
    return;
  }
  if (poseSource === "simulated") {
    setStatus("SIMULATED", audience ? "Demo pose · no robot connected"
      : "Demo mode: both arms shown at the home pose. No robot is connected.", "info");
    return;
  }
  if (poseSource === "connecting") {
    setStatus("CONNECTING", audience ? "Waiting for the robot pose" : "Reading joint angles…", "info");
    return;
  }
  const now = clock.ready ? clock.serverTime(performance.now() / 1000) : null;
  const ages = Object.fromEntries(Object.entries(arms).map(([name, arm]) =>
    [name, arm.track.latest && now !== null ? now - arm.track.latest.t : Infinity]));
  const stale = Object.keys(ages).filter((name) => ages[name] > STALE_AFTER_S);
  if (audience) {
    if (poseSource !== "live" || stale.length === 2) {
      const received = Object.values(arms).some((arm) => arm.track.latest);
      setStatus("NO LIVE DATA", received ? "Last received pose · live data unavailable"
        : "Waiting for robot telemetry · arms hidden", "warn");
    } else if (stale.length === 1) {
      setStatus("PARTIAL POSE", "One arm has no recent reading · last received pose shown", "warn");
    } else {
      setStatus(sceneAvailable ? "LIVE SCENE" : "LIVE POSE", sceneAvailable
        ? "Robot, cups & handling" : "Robot pose only · cup data is not shared by this source", "ok");
    }
    return;
  }
  const busy = poseError ? " The gateway did not answer; the view waits before asking again so it never competes with robot control." : "";
  if (stale.length === 2) {
    const newest = Math.min(ages.left, ages.right);
    setStatus("NO LIVE DATA", Number.isFinite(newest)
      ? `No joint reading for ${newest.toFixed(1)} s. The pose shown is the last one received and may be wrong.${busy}`
      : `The gateway has not returned joint angles yet; the arms are hidden.${busy}`, "warn");
  } else if (stale.length === 1) {
    setStatus("PARTIAL", `No recent reading for the ${stale[0]} arm; it shows its last known pose.${busy}`, "warn");
  } else {
    const rates = Object.values(arms).map((arm) => arm.track.interval()).filter((v) => v);
    const rate = rates.length ? ` About ${(1 / Math.max(...rates)).toFixed(1)} readings/s per arm.` : "";
    setStatus("LIVE", `Joint angles from the robot controller via the gateway.${rate} `
      + `Played back ${playbackDelay.toFixed(2)} s behind for smooth motion.`, "ok");
  }
}

// ---------------------------------------------------------- cell items ----

function labelSprite(text) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 64;
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "rgba(20, 24, 22, 0.82)";
  ctx.beginPath(); ctx.arc(32, 32, 28, 0, Math.PI * 2); ctx.fill();
  ctx.fillStyle = "#fff"; ctx.font = "bold 30px system-ui, sans-serif";
  ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.fillText(text, 32, 34);
  const texture = new CanvasTexture(canvas);
  texture.colorSpace = SRGBColorSpace;
  const sprite = new Sprite(new SpriteMaterial({ map: texture, depthTest: false }));
  sprite.scale.set(0.04, 0.04, 1);
  sprite.renderOrder = 10;
  return sprite;
}

function clearLayer(layer) {
  for (const child of [...layer.children]) {
    child.traverse((node) => {
      node.geometry?.dispose();
      node.material?.map?.dispose();
      node.material?.dispose();
    });
    layer.remove(child);
  }
}

const CUP_COLORS = { available: "#2f8f83", blocked: "#9aa19d", done: "#c9a04a" };
let gridKey = "", cupCapture = null, cupsVisible = true;
// Cup IDs belong to one scan and survive between-cup workspace observations.
const cups = new Map();
const scratch = new Vector3();

// A cup in its own frame: +z points from the base to the rim.
function makeMug(baseDiameter, color) {
  const rBase = baseDiameter / 2, rRim = rBase * CUP_RIM_SCALE, h = CUP_HEIGHT_M;
  const material = new MeshStandardMaterial({ color, roughness: 0.45, side: DoubleSide });
  const wall = new Mesh(new CylinderGeometry(rRim, rBase, h, 32, 1, true), material);
  wall.rotation.x = Math.PI / 2;                       // cylinder y axis -> z
  const base = new Mesh(new CircleGeometry(rBase, 32), material);
  base.position.z = -h / 2;
  const group = new Group();
  group.add(wall, base);
  group.traverse((node) => { node.castShadow = true; });
  return { group, material };
}

function settleOnTable(group) {
  // Released or never moved: stand it on the table, rim up or down as it was
  // held, keeping its position and heading.
  const up = scratch.set(0, 0, 1).applyQuaternion(group.quaternion).z >= 0;
  const x = scratch.set(1, 0, 0).applyQuaternion(group.quaternion);
  group.rotation.set(up ? 0 : Math.PI, 0, Math.atan2(x.y, x.x) * (up ? 1 : -1));
  group.position.z = tableZ + CUP_HEIGHT_M / 2;
}

function disposeCup(entry) {
  entry.group.removeFromParent();
  entry.group.traverse((node) => node.geometry?.dispose());
  entry.material.dispose();
  entry.label.removeFromParent();
  entry.label.material.map?.dispose();
  entry.label.material.dispose();
}

function setCupsVisible(visible) {
  cupsVisible = visible;
  for (const entry of cups.values()) entry.group.visible = entry.label.visible = visible;
}

function syncCups(inventory, tagOffset) {
  const [ox, oy] = Array.isArray(tagOffset) && tagOffset.every(Number.isFinite) ? tagOffset : [0, 0];
  const capture = inventory?.capture ?? null;
  if (capture !== cupCapture) {           // a new scan renumbers the cups
    for (const entry of cups.values()) disposeCup(entry);
    cups.clear();
    cupCapture = capture;
  }
  const seen = new Set();
  for (const cup of inventory?.cups || []) {
    if (!["x", "y"].every((k) => Number.isFinite(cup?.robot_mm?.[k]))) continue;
    seen.add(cup.id);
    const done = ["placed", "replaced"].includes(cup.status);
    const color = done ? CUP_COLORS.done : cup.pick_available ? CUP_COLORS.available : CUP_COLORS.blocked;
    let entry = cups.get(cup.id);
    if (!entry) {
      const diameter = Number.isFinite(cup.diameter) ? cup.diameter / 1000 : CUP_DEFAULT_BASE_M;
      const { group, material } = makeMug(diameter, color);
      group.rotation.set(Math.PI, 0, 0);  // mugs stand upside-down in the tray (CUP BASE seen from above)
      settleOnTable(group);
      cupLayer.add(group);
      const label = labelSprite(String(cup.id));
      labelLayer.add(label);
      entry = { group, material, label, holder: "table" };
      group.visible = label.visible = cupsVisible;
      cups.set(cup.id, entry);
    }
    entry.material.color.set(color);
    entry.motion = cup.motion;
    entry.wanted = cupHolder(cup.motion).holder;
    entry.sourceX = (cup.robot_mm.x + ox) / 1000;
    entry.sourceY = (cup.robot_mm.y + oy) / 1000;
    if (entry.holder === "table") {
      entry.group.position.x = entry.sourceX;
      entry.group.position.y = entry.sourceY;
    }
  }
  for (const [id, entry] of cups) {
    if (!seen.has(id) && entry.holder === "table" && entry.wanted === "table") {
      disposeCup(entry);
      cups.delete(id);
    }
  }
}

function moveCup(entry, { holder, step }) {
  if (holder === "left" || holder === "right") {
    // Snap into the fingers, centred on the gripper axis. The left arm grips
    // the upturned cup's base from above (rim away from the gripper); the right
    // arm takes it rim-first from below at the handover (rim towards the
    // gripper), so the turnover leaves it upright. Snapping drops any scan or
    // handover offset, so the cup lands on its placement cell.
    arms[holder].mount.add(entry.group);
    entry.group.position.set(0, 0, arms[holder].gripCentre);
    entry.group.rotation.set(holder === "left" ? 0 : Math.PI, 0, Math.PI / 2);
  } else {
    if (entry.group.parent !== cupLayer) cupLayer.attach(entry.group);
    // A viewer may join after release, or after the empty arm has moved on.
    // Placement XY is already calibrated; its Z is a flange target.
    const place = entry.motion?.placement;
    if (step === "right_release" && Number.isFinite(place?.x) && Number.isFinite(place?.y)) {
      entry.group.position.set(place.x / 1000, place.y / 1000, 0);
      entry.group.rotation.set(0, 0, 0);
    } else if (step !== "right_release") {
      entry.group.position.set(entry.sourceX, entry.sourceY, 0);
      entry.group.rotation.set(Math.PI, 0, 0);
    }
    settleOnTable(entry.group);
  }
  entry.holder = holder;
}

function updateCups() {
  // The arms are drawn playbackDelay behind; move a cup when that playback
  // reaches the moment the dashboard saw the grip/release step finish.
  const playedBack = clock.ready ? clock.serverTime(performance.now() / 1000) - playbackDelay : Infinity;
  for (const entry of cups.values()) {
    if (entry.wanted !== entry.holder) {
      const transfer = cupHolder(entry.motion, playedBack);
      if (transfer.holder !== entry.holder) moveCup(entry, transfer);
    }
    entry.group.getWorldPosition(entry.label.position);
    entry.label.position.z += CUP_HEIGHT_M / 2 + 0.03;
  }
}

const CELL_COLORS = { available: "#7fbf8e", occupied: "#d08b5b", reserved: "#e3c35a", unknown: "#a7aca9" };

function renderGrid(grid, tableZ) {
  const locations = (grid?.locations || []).filter((p) => Number.isFinite(p.x) && Number.isFinite(p.y));
  const key = JSON.stringify(locations.map((p) => [p.id, p.x, p.y, p.occupied, p.reserved, p.vision_blocked]));
  if (key === gridKey) return;
  gridKey = key;
  clearLayer(gridLayer);
  for (const place of locations) {
    const kind = place.vision_blocked ? "unknown" : place.reserved ? "reserved" : place.occupied ? "occupied" : "available";
    const cell = new Mesh(new PlaneGeometry(CELL_SIZE_M, CELL_SIZE_M),
      new MeshStandardMaterial({ color: CELL_COLORS[kind], transparent: true, opacity: 0.75, roughness: 0.9 }));
    cell.position.set(place.x / 1000, place.y / 1000, tableZ + 0.0015);
    cell.receiveShadow = true;
    const label = labelSprite(`P${place.id}`);
    label.scale.set(0.03, 0.03, 1);
    label.position.set(place.x / 1000, place.y / 1000, tableZ + 0.02);
    const group = new Group();
    group.add(cell, label);
    gridLayer.add(group);
  }
}

// ------------------------------------------------------------ polling ----

// Dishwasher tray from tray.json (sent with the inventory): see-through walls
// along its corners and the pin rows as thin rods. The rods show where a cup gets
// the across-the-row grip (pick_order.set_web_grips, tray.py).
let trayKey = "";
function renderTray(tray, tableZ) {
  const key = tray ? JSON.stringify(tray) : "";
  if (key === trayKey) return;
  trayKey = key;
  clearLayer(trayLayer);
  if (!tray?.corners?.length) return;
  const wallH = (tray.wall_height_mm || 100) / 1000;
  const wallMaterial = new MeshStandardMaterial({ color: "#9aa3ab", metalness: 0.4, roughness: 0.5,
    transparent: true, opacity: 0.35, side: DoubleSide, depthWrite: false });
  tray.corners.forEach((a, i) => {
    const b = tray.corners[(i + 1) % tray.corners.length];
    const length = Math.hypot(b[0] - a[0], b[1] - a[1]) / 1000;
    const wall = new Mesh(new PlaneGeometry(length, wallH), wallMaterial);
    wall.rotation.order = "ZXY";
    wall.rotation.set(Math.PI / 2, 0, Math.atan2(b[1] - a[1], b[0] - a[0]));
    wall.position.set((a[0] + b[0]) / 2000, (a[1] + b[1]) / 2000, tableZ + wallH / 2);
    trayLayer.add(wall);
  });
  const pinH = (tray.pin_height_mm || 60) / 1000;
  const spacing = tray.pin_spacing_mm || 30;
  const pinMaterial = new MeshStandardMaterial({ color: "#c0392b", metalness: 0.3, roughness: 0.5 });
  const zoneMaterial = new MeshStandardMaterial({ color: "#e74c3c", transparent: true, opacity: 0.18, depthWrite: false });
  const pinGeometry = new CylinderGeometry(0.002, 0.002, pinH, 8);
  for (const row of tray.pin_rows || []) {
    const [x1, y1] = row.start, [x2, y2] = row.end;
    const length = Math.hypot(x2 - x1, y2 - y1);
    const count = Math.max(2, Math.round(length / spacing) + 1);
    for (let i = 0; i < count; i++) {
      const s = i / (count - 1);
      const pin = new Mesh(pinGeometry, pinMaterial);
      pin.rotation.x = Math.PI / 2;               // cylinders stand along y; z is up here
      pin.position.set((x1 + s * (x2 - x1)) / 1000, (y1 + s * (y2 - y1)) / 1000, tableZ + pinH / 2);
      trayLayer.add(pin);
    }
    const zone = new Mesh(new PlaneGeometry(length / 1000, 2 * (row.half_width_mm || 15) / 1000), zoneMaterial);
    zone.rotation.z = Math.atan2(y2 - y1, x2 - x1);
    zone.position.set((x1 + x2) / 2000, (y1 + y2) / 2000, tableZ + 0.001);
    trayLayer.add(zone);
  }
}

async function pollPose(generation) {
  if (!running || generation !== pollGeneration) return;
  try {
    const response = await fetch(poseUrl, { cache: "no-store", credentials: "same-origin" });
    if (response.ok) {
      const payload = await response.json();
      if (!running || generation !== pollGeneration) return;
      acceptPose(payload, performance.now() / 1000);
    }
  } catch { /* shown as stale below */ }
  describePose();
  if (running && generation === pollGeneration) poseTimer = setTimeout(() => pollPose(generation), POSE_INTERVAL_MS);
}

async function pollScene(generation) {
  if (!sceneUrl || !running || generation !== pollGeneration) return;
  const request = new AbortController();
  sceneAbort = request;
  const timeout = setTimeout(() => request.abort(), 4500);
  try {
    const response = await fetch(sceneUrl, { cache: "no-store", credentials: "same-origin", signal: request.signal });
    if (!response.ok || response.redirected) throw new Error("Scene unavailable");
    const state = await response.json();
    if (state?.read_only !== true || typeof state.scene_available !== "boolean") throw new Error("Invalid scene");
    if (!running || generation !== pollGeneration) return;
    // Exactly the same renderer and clock pairing as the main 3D tab. Never
    // combine a selected worker's cup transfers with an unrelated gateway clock.
    acceptScene(state);
    sceneAvailable = state.scene_available;
    sceneReceivedAt = performance.now();
    sceneConnected = true;
  } catch (_) {
    if (!running || generation !== pollGeneration) return;
    sceneConnected = false;
  } finally { clearTimeout(timeout); }
  if (running && generation === pollGeneration) {
    describePose();
    sceneTimer = setTimeout(() => pollScene(generation), sceneConnected ? 500 : 1500);
  }
}

// ------------------------------------------------------------- render ----

function resize() {
  const width = host.clientWidth, height = host.clientHeight;
  if (!width || !height) return;
  renderer.setSize(width, height, false);
  camera.aspect = width / height;
  // Keep the horizontal field of view of a wide panel on narrow (phone) screens,
  // so the whole cell stays in frame instead of cropping the robot.
  const wide = Math.tan((BASE_FOV / 2) * DEG) * WIDE_ASPECT;
  camera.fov = camera.aspect >= WIDE_ASPECT ? BASE_FOV
    : Math.min(80, 2 * Math.atan(wide / camera.aspect) / DEG);
  camera.updateProjectionMatrix();
}

function frame(now) {
  if (!running) return;
  const dt = lastFrame ? Math.min(0.1, (now - lastFrame) / 1000) : 0;
  lastFrame = now;
  applyPose(dt);
  updateCups();
  controls.update();
  renderer.render(scene, camera);
  animationFrame = requestAnimationFrame(frame);
}

function resetView() {
  camera.position.set(...cameraHome.position);
  controls.target.set(...cameraHome.target);
  controls.update();
}

function setRunning(visible) {
  if (!started || visible === running) return;
  running = visible;
  const generation = ++pollGeneration;
  clearTimeout(poseTimer);
  clearTimeout(sceneTimer);
  sceneAbort?.abort();
  if (animationFrame !== null) cancelAnimationFrame(animationFrame);
  animationFrame = null;
  if (running) {
    resize();
    lastFrame = 0;
    animationFrame = requestAnimationFrame(frame);
    if (sceneUrl) { sceneConnected = false; pollScene(generation); }
    pollPose(generation);
  }
}

async function start() {
  started = true;
  setStatus("LOADING", "Loading the YuMi model…", "info");
  let canvas;
  try {
    renderer = new WebGLRenderer({ antialias: true });
    canvas = renderer.domElement;
  } catch {
    started = false;
    setStatus("UNAVAILABLE", "This browser cannot show 3D (WebGL is off or unsupported).", "warn");
    return;
  }
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.outputColorSpace = SRGBColorSpace;
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = PCFShadowMap;
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", "3D view of the YuMi robot, cups, tray and placement locations");
  host.appendChild(canvas);

  // The operator tab, observer and standalone display share one dark scene.
  // Audience mode changes the data source and captions, not the presentation.
  scene = new Scene();
  scene.background = new Color("#10191c");
  camera = new PerspectiveCamera(BASE_FOV, 1, 0.01, 20);
  camera.up.set(0, 0, 1);
  controls = new OrbitControls(camera, canvas);
  controls.enableDamping = true;
  controls.maxPolarAngle = Math.PI * 0.495;   // stay above the table
  controls.minDistance = 0.3;
  controls.maxDistance = 4;
  resetView();

  scene.add(new HemisphereLight("#deedf1", "#354449", 1.6));
  scene.add(new AmbientLight("#b9d1da", 0.5));
  const sun = new DirectionalLight("#ffffff", 1.9);
  sun.position.set(1.2, -0.8, 2.2);
  sun.castShadow = true;
  sun.shadow.mapSize.set(2048, 2048);
  Object.assign(sun.shadow.camera, { left: -1, right: 1, top: 1, bottom: -1, near: 0.5, far: 5 });
  sun.shadow.bias = -0.0004;
  scene.add(sun);
  const fill = new DirectionalLight("#b6dce5", 0.75);
  fill.position.set(-1.5, 0.7, 1.5);
  scene.add(fill);

  try {
    model = await loadModel();
  } catch (error) {
    setStatus("UNAVAILABLE", `The robot model could not be loaded (${error.message}). Reopen the tab to retry.`, "warn");
    controls.dispose();
    renderer.dispose();
    canvas.remove();
    started = false;
    return;
  }
  tableZ = model.manifest.table_z;
  const table = new Mesh(new PlaneGeometry(8, 8),
    new MeshStandardMaterial({ color: "#10191c", roughness: 0.95 }));
  table.position.set(0.35, 0, tableZ);
  table.receiveShadow = true;
  const grid = new GridHelper(3.2, 32, "#314044", "#233136");
  grid.material.transparent = true;
  grid.material.opacity = 0.55;
  grid.rotation.x = Math.PI / 2;
  grid.position.set(0.35, 0, tableZ + 0.0005);
  cupLayer = new Group(); gridLayer = new Group(); labelLayer = new Group(); trayLayer = new Group();
  scene.add(table, grid, model.robot, gridLayer, trayLayer, cupLayer, labelLayer);

  cupToggle?.addEventListener("change", () => setCupsVisible(cupToggle.checked));
  gridToggle?.addEventListener("change", () => { gridLayer.visible = gridToggle.checked; });
  trayToggle?.addEventListener("change", () => { trayLayer.visible = trayToggle.checked; });
  resetButton?.addEventListener("click", resetView);
  new ResizeObserver(resize).observe(host);
  setRunning(!panel.hidden && document.visibilityState === "visible");
}

function onVisibility() {
  if (panel.hidden && isFullScreen()) exitFullScreen();   // switched to another tab
  const visible = !panel.hidden && document.visibilityState === "visible";
  if (visible && !started) start();
  else setRunning(visible);
}

if (panel && host) {
  // Use the same accepted /api/state snapshots as the rest of the dashboard.
  window.addEventListener("assistant-state", (event) => {
    if (!audience && running && cupLayer) acceptScene(event.detail);
  });
  fullButton?.addEventListener("click", () => (isFullScreen() ? exitFullScreen() : enterFullScreen()));
  exitFullButton?.addEventListener("click", exitFullScreen);
  document.addEventListener("fullscreenchange", syncFullScreenButton);
  document.addEventListener("keydown", (event) => {
    // Esc already leaves the browser's own full screen; do the same for the window-filling mode.
    if (event.key === "Escape" && scenePanel?.classList.contains("scene-expanded")) exitFullScreen();
  });
  new MutationObserver(onVisibility).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
  document.addEventListener("visibilitychange", onVisibility);
  onVisibility();
}
