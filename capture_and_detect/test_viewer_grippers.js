"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const { pathToFileURL } = require("node:url");
const source = fs.readFileSync(path.join(__dirname, "web_static/3d/viewer3d.js"), "utf8")
  .replace(/^import\s+[\s\S]*?\sfrom\s+"[^"\n]+";\s*/gm, "");
const reading = (gripper, t, gripper_t = t, angle = 0) => ({
  joints: [angle, 0, 0, 0, 0, 0], arm_angle: 0, gripper, gripper_t, t,
});
const near = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-10, `${actual} != ${expected}`);

// The production acceptPose/applyPose/acceptScene functions operate on real
// tracks and Three transforms. No rendering, gateway or robot command runs.
async function viewer() {
  const moduleUrl = name => pathToFileURL(path.join(__dirname, "web_static/3d", name)).href;
  const three = await import(moduleUrl("three-bundle.min.js"));
  const tracks = await import(moduleUrl("pose_interpolation.js"));
  let time = 0;
  const context = vm.createContext({ ...three, ...tracks,
    document: { getElementById: () => null }, performance: { now: () => time * 1000 },
  });
  vm.runInContext(source, context);
  const objects = vm.runInContext(`
    model = { robot: new Group() };
    cupLayer = new Group(); labelLayer = new Group(); gridLayer = new Group(); trayLayer = new Group();
    for (const name of ["left", "right"]) arms[name] = { root: new Group(), mount: new Group(),
      joints: Array.from({ length: 7 }, () => new Object3D()), shown: false,
      track: new JointTrack({ maxGap: MAX_GAP_S }), gripperTrack: new JointTrack({ maxGap: MAX_GAP_S }),
      fingers: [-1, 1].map(sign => ({ mesh: new Object3D(), axis: new Vector3(sign, 0, 0), current: 0 })) };
    ({ arms, model, clock })`, context);
  function scene(epoch = "selection-1") {
    context.sceneValue = { instance_id: "worker-1", devices: { active_id: "mac" }, device_epoch: epoch };
    vm.runInContext("acceptScene(sceneValue); playbackDelay = 0.4", context);
  }
  scene();
  return { ...objects, context, scene,
    send(left, right, now, identity = {}) {
      context.payload = { source: "live", clock_id: "worker-1", device_id: "mac", device_epoch: "selection-1",
        now, arms: { left, right }, ...identity };
      context.received = now;
      vm.runInContext("acceptPose(payload, received)", context);
    },
    frame(playbackTime) { time = playbackTime + .4; vm.runInContext("applyPose(0)", context); },
    opening(arm) { return objects.arms[arm].fingers[1].mesh.position.x; },
  };
}

test("fingers and arm joints show intermediate samples on the same playback clock", async () => {
  const view = await viewer();
  view.send(reading(0, 0), reading(25, 0), 0);
  view.send(reading(20, .8, .8, 80), reading(5, .8, .8, -80), .8);
  for (const [at, left, right] of [[.2, 5, 20], [.4, 10, 15], [.6, 15, 10], [.8, 20, 5]]) {
    view.frame(at);
    near(view.opening("left"), left / 1000); near(view.opening("right"), right / 1000);
    near(view.arms.left.fingers[0].mesh.position.x, -left / 1000);
    near(view.arms.left.joints[0].rotation.z, (100 * at) * Math.PI / 180);
    near(view.arms.right.joints[0].rotation.z, (-100 * at) * Math.PI / 180);
  }
  assert.equal(view.model.robot.visible, true);
});

test("a new gripper timestamp moves fingers even when the arm joint timestamp is unchanged", async () => {
  const view = await viewer();
  view.send(reading(4, 0), null, 0);
  view.send(reading(20, 0, .4), null, .4);
  view.frame(.2);
  near(view.opening("left"), .012); near(view.arms.left.joints[0].rotation.z, 0);
  assert.equal(view.arms.left.track.samples.length, 1);
  assert.equal(view.arms.left.gripperTrack.samples.length, 2);
});

test("cached duplicate and older gripper samples are not restamped by fresh joint readings", async () => {
  const view = await viewer();
  view.send(reading(5, 0), null, 0); view.send(reading(15, .4), null, .4);
  view.send(reading(25, .6, .4, 30), null, .6);
  view.send(reading(1, .8, .2, 40), null, .8);
  view.frame(.8);
  near(view.opening("left"), .015); near(view.arms.left.joints[0].rotation.z, 40 * Math.PI / 180);
  assert.equal(view.arms.left.gripperTrack.samples.length, 2);
  near(view.arms.left.gripperTrack.latest.t, .4);
});

test("null, nonnumeric, nonfinite and out-of-range grips preserve the last valid fingers and fresh arms", async () => {
  const view = await viewer(); view.send(reading(12, 0), null, 0);
  let t = 0;
  for (const invalid of [null, undefined, "12", true, NaN, Infinity, -Infinity, -1, 25.01]) {
    t += .2; view.send(reading(invalid, t, t, t * 10), null, t); view.frame(t);
    near(view.opening("left"), .012); near(view.arms.left.joints[0].rotation.z, t * 10 * Math.PI / 180);
  }
  assert.equal(view.arms.left.gripperTrack.samples.length, 1);
});

test("explicitly invalid gripper timestamps cannot fall back to a fresh joint timestamp", async () => {
  const view = await viewer(); view.send(reading(9, 0), null, 0);
  let t = 0;
  for (const invalid of [null, undefined, NaN, Infinity, "0.2"]) {
    t += .2;
    const sample = reading(25, t); sample.gripper_t = invalid;
    view.send(sample, null, t); view.frame(t); near(view.opening("left"), .009);
  }
  assert.equal(view.arms.left.gripperTrack.samples.length, 1);
});

test("legacy payloads without gripper_t still animate with their joint timestamps", async () => {
  const view = await viewer();
  const first = reading(0, 0), second = reading(20, .8);
  delete first.gripper_t; delete second.gripper_t;
  view.send(first, null, 0); view.send(second, null, .8); view.frame(.4);
  near(view.opening("left"), .01);
  assert.equal(view.arms.left.gripperTrack.samples.length, 2);
});

test("missing readings and long gaps hold measured fingers without inventing motion or extrapolation", async () => {
  const view = await viewer(); view.send(reading(5, 0), reading(18, 0), 0);
  view.send(reading(25, 5), null, 5);
  view.frame(2); near(view.opening("left"), .005); near(view.opening("right"), .018);
  view.frame(5); near(view.opening("left"), .025);
  view.send(null, null, 10); view.frame(100);
  near(view.opening("left"), .025); near(view.opening("right"), .018);
});

test("gripper-only evidence updates its track without creating an unmeasured robot arm pose", async () => {
  const view = await viewer(); view.send({ gripper: 10, gripper_t: .4 }, null, .4); view.frame(.4);
  assert.equal(view.arms.left.track.latest, null); assert.equal(view.arms.left.root.visible, false);
  assert.equal(view.model.robot.visible, false); near(view.opening("left"), .01);
  view.send(reading(null, .6), null, .6); view.frame(.6);
  assert.equal(view.arms.left.root.visible, true); near(view.opening("left"), .01);
});

test("foreign clock, device and selection identities cannot change finger or joint histories", async () => {
  const view = await viewer(); view.send(reading(11, 0), null, 0);
  for (const identity of [{ clock_id: "worker-2" }, { device_id: "pi" }, { device_epoch: "old-selection" }])
    view.send(reading(25, .4, .4, 70), null, .4, identity);
  view.frame(.4); near(view.opening("left"), .011); near(view.arms.left.joints[0].rotation.z, 0);
  assert.equal(view.arms.left.track.samples.length, 1); assert.equal(view.arms.left.gripperTrack.samples.length, 1);
});

test("source changes clear finger history and mesh opening before fresh joints can reappear", async () => {
  const view = await viewer(); view.send(reading(20, 0), null, 0); view.frame(0);
  near(view.opening("left"), .02); assert.equal(view.model.robot.visible, true);
  view.scene("selection-2");
  assert.equal(view.arms.left.gripperTrack.latest, null); assert.equal(view.arms.left.track.latest, null);
  assert.equal(view.arms.left.root.visible, false); assert.equal(view.model.robot.visible, false);
  near(view.opening("left"), 0);
  view.send(reading(25, .4), null, .4); view.frame(.4);
  assert.equal(view.arms.left.root.visible, false); near(view.opening("left"), 0);
  view.send(reading(null, .6), null, .6, { device_epoch: "selection-2" }); view.frame(.6);
  assert.equal(view.arms.left.root.visible, true); near(view.opening("left"), 0);
  view.send(reading(6, .8), null, .8, { device_epoch: "selection-2" }); view.frame(.8);
  near(view.opening("left"), .006);
});
