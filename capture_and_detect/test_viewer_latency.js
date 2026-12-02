"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const { pathToFileURL } = require("node:url");
const source = fs.readFileSync(path.join(__dirname, "web_static/3d/viewer3d.js"), "utf8")
  .replace(/^import\s+[\s\S]*?\sfrom\s+"[^"\n]+";\s*/gm, "");
const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-8, `${a} != ${b}`);

// Real viewer functions, tracks and transforms; no WebGL, requests or hardware.
async function viewer() {
  const moduleUrl = name => pathToFileURL(path.join(__dirname, "web_static/3d", name)).href;
  const three = await import(moduleUrl("three-bundle.min.js"));
  const tracks = await import(moduleUrl("pose_interpolation.js"));
  let time = 0;
  const context = vm.createContext({ ...three, ...tracks,
    document: { getElementById: () => null }, performance: { now: () => time * 1000 },
  });
  vm.runInContext(source, context);
  const arms = vm.runInContext(`
    model = { robot: new Group() };
    cupLayer = new Group(); labelLayer = new Group(); gridLayer = new Group(); trayLayer = new Group();
    for (const name of ["left", "right"]) arms[name] = { root: new Group(), mount: new Group(),
      joints: Array.from({ length: 7 }, () => new Object3D()), shown: false,
      track: new JointTrack({ maxGap: MAX_GAP_S }), gripperTrack: new JointTrack({ maxGap: MAX_GAP_S }),
      fingers: [-1, 1].map(sign => ({ mesh: new Object3D(), axis: new Vector3(sign, 0, 0), current: 0 })) };
    acceptScene({ instance_id: "worker-clock" }); arms`, context);
  return {
    arms,
    cache(now, cadence = .48, lastSample = Infinity) {
      // One shared reader cycles joint-L, grip-L, joint-R, grip-R. Browser
      // GETs repeatedly deliver the cached readings at their original times.
      const sample = offset => {
        const available = Math.min(now, lastSample);
        return available + 1e-9 < offset ? null : offset + Math.floor((available - offset + 1e-9) / cadence) * cadence;
      };
      const arm = (jointTime, gripTime, right = false) => ({
        joints: jointTime === null ? null : [(right ? -3 : 5) * jointTime, 0, 0, 0, 0, 0], arm_angle: 0,
        t: jointTime, gripper_t: gripTime,
        gripper: gripTime === null ? null : right ? 22 - gripTime : 4 + gripTime,
      });
      context.payload = { source: "live", clock_id: "worker-clock", now,
        arms: { left: arm(sample(0), sample(cadence / 4)),
          right: arm(sample(cadence / 2), sample(3 * cadence / 4), true) } };
      context.received = now;
      vm.runInContext("acceptPose(payload, received)", context);
    },
    frame(now) {
      time = now; vm.runInContext("applyPose(1 / 60)", context);
      return { delay: vm.runInContext("playbackDelay", context),
        // Linear recorded motion makes its displayed time independently
        // recoverable from the actual joint/finger transforms.
        left: arms.left.joints[0].rotation.z * 180 / Math.PI / 5,
        right: arms.right.joints[0].rotation.z * 180 / Math.PI / -3,
        gripLeft: arms.left.fingers[1].mesh.position.x * 1000 - 4,
        gripRight: 22 - arms.right.fingers[1].mesh.position.x * 1000 };
    },
  };
}

test("startup with too little history keeps a small buffer instead of falling back to 1.2 seconds", async () => {
  const view = await viewer(); view.cache(0);
  for (let frame = 0; frame <= 120; frame++) {
    const displayed = view.frame(frame / 60);
    assert.ok(displayed.delay >= 0 && displayed.delay <= .1,
      `A single measured sample must not grow a long startup buffer: ${displayed.delay}`);
    near(displayed.left, 0);
  }
});

test("480 ms staggered streams with 100 ms cache delivery settle near 500 ms and interpolate together", async () => {
  const view = await viewer();
  let previous = null, movingFrames = 0, pairedFrames = 0, settledFrames = 0, final;
  for (let frame = 0; frame <= 720; frame++) {
    const now = frame / 60;
    if (frame % 6 === 0) view.cache(now);
    const displayed = view.frame(now);
    if (now >= 6) {
      settledFrames++;
      assert.ok(displayed.delay <= .55, `Avoid a second telemetry interval of delay: ${displayed.delay}`);
      const streamTimes = [displayed.left, displayed.gripLeft, displayed.right, displayed.gripRight];
      const latest = [view.arms.left.track.latest.t, view.arms.left.gripperTrack.latest.t,
        view.arms.right.track.latest.t, view.arms.right.gripperTrack.latest.t];
      streamTimes.forEach((value, index) => assert.ok(value <= latest[index] + 1e-8, "Never extrapolate beyond a measured sample"));
      const renderTime = now - displayed.delay;
      if (latest.every(value => value >= renderTime)) {
        streamTimes.forEach(value => near(value, renderTime));
        pairedFrames++;
      }
      if (previous) {
        const step = displayed.left - previous.left;
        assert.ok(step >= -1e-8 && step <= .12, "Continuous monotone playback must not jump a whole 480 ms sample");
        if (step > 1e-6) movingFrames++;
      }
    }
    previous = displayed; final = displayed;
  }
  assert.ok(final.delay >= .47 && final.delay <= .55, `Expected about half a second, not 0.9 seconds: ${final.delay}`);
  assert.ok(movingFrames > settledFrames * .75, "Most rendered frames should interpolate between measured points");
  assert.ok(pairedFrames > 60, "Both joints and both grippers must share the same playback instant");
});

test("slow and then lost telemetry caps buffering at 600 ms and holds the last measured transforms", async () => {
  const view = await viewer(); let held, final;
  for (let frame = 0; frame <= 720; frame++) {
    const now = frame / 60;
    if (frame % 6 === 0) view.cache(now, .9, 6);
    const displayed = view.frame(now);
    assert.ok(displayed.delay <= .600001, `Slow/lost data must not expand the buffer: ${displayed.delay}`);
    if (now === 9) held = displayed;
    final = displayed;
  }
  assert.ok(final.delay > .55, "The slow measured cadence should use the bounded buffer");
  for (const key of ["left", "right", "gripLeft", "gripRight"]) near(final[key], held[key]);
  near(final.left, view.arms.left.track.latest.t);
  near(final.gripLeft, view.arms.left.gripperTrack.latest.t);
});
