"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const { reading, ownership } = require("./web_static/observer.js");
const source = fs.readFileSync(path.join(__dirname, "web_static/observer.js"), "utf8");
const html = fs.readFileSync(path.join(__dirname, "web_static/index.html"), "utf8")
  .split("<!-- OBSERVER START -->")[1].split("<!-- OBSERVER END -->")[0];
const snapshot = (data = { active: true, client_id: "secondary" }) => ({
  status: "live", read_only: true, stale_after: 20, sections: {
    control: { state: "ok", stale: false, age_seconds: 2, data },
  },
});

test("fresh owner becomes unknown on server loss or timeout without losing evidence", () => {
  const state = snapshot();
  assert.equal(reading(state, "control").fresh, true);
  for (const [data, elapsed, online] of [[state, 25, true], [state, 0, false], [{ ...state, status: "offline" }, 0, true]]) {
    const result = reading(data, "control", elapsed, online), owner = ownership(data, elapsed, online);
    assert.equal(result.fresh, false); assert.equal(result.data.client_id, "secondary");
    assert.match(result.stamp, /Last known/); assert.equal(owner.state, "unknown");
    assert.equal(owner.role, null); assert.match(owner.detail, /Last seen: Raspberry Pi/);
  }
});
test("missing, denied, unsupported and malformed readings cannot imply idle or active control", () => {
  for (const state of ["auth_error", "unavailable", "unsupported", "skipped"]) {
    const data = snapshot(); data.sections.control.state = state;
    assert.equal(reading(data, "control").fresh, false); assert.equal(ownership(data).state, "unknown");
  }
  for (const status of ["offline", "unconfigured", "auth_error", "invented", undefined])
    assert.equal(ownership({ ...snapshot(), status }).state, "unknown");
  for (const age of [-1, null, "2", NaN, Infinity]) {
    const data = snapshot(); data.sections.control.age_seconds = age;
    assert.equal(ownership(data).state, "unknown");
  }
  assert.equal(ownership({ ...snapshot(), sections: {} }).state, "unknown");
  assert.equal(ownership(null).state, "connecting");
});
test("ownership requires a strict boolean and nonempty identity", () => {
  for (const active of [undefined, null, 0, 1, "true", "false"])
    assert.equal(ownership(snapshot({ active, client_id: "secondary" })).state, "unknown");
  for (const client_id of [undefined, null, "", "  ", 42, {}])
    assert.equal(ownership(snapshot({ active: true, client_id })).state, "unknown");
  const idle = ownership(snapshot({ active: false, client_id: "primary" }));
  assert.equal(idle.state, "idle"); assert.equal(idle.role, null); assert.match(idle.detail, /No device/);
});
test("roles are labelled accurately and an external owner is never a worker highlight", () => {
  for (const [role, name] of [["primary", "Primary computer"], ["secondary", "Raspberry Pi"], ["tertiary", "Lynx"]]) {
    const result = ownership(snapshot({ active: true, client_id: role }));
    assert.equal(result.state, "active"); assert.equal(result.role, role); assert.equal(result.name, name);
  }
  const external = ownership(snapshot({ active: true, client_id: "maintenance" }));
  assert.equal(external.state, "active"); assert.equal(external.role, null); assert.equal(external.name, "maintenance");
});
test("server freshness can shorten but cannot extend the client limit, and demo stays explicit", () => {
  assert.equal(ownership({ ...snapshot(), stale_after: 5 }, 4).state, "unknown");
  assert.equal(ownership({ ...snapshot(), stale_after: 1000 }, 19).state, "unknown");
  const demo = ownership({ ...snapshot(), status: "demo" });
  assert.equal(demo.demo, true); assert.equal(demo.connection, "Demo preview"); assert.match(demo.detail, /Simulated/);
});

function node() {
  const listeners = new Map(), classes = new Set(); let content = "";
  return {
    hidden: false, dataset: {}, attributes: {}, textWrites: 0, focusCount: 0,
    get textContent() { return content; }, set textContent(value) { content = value; this.textWrites++; },
    set innerHTML(_) { throw new Error("Observer values must be inserted as text"); },
    setAttribute(key, value) { this.attributes[key] = value; }, getAttribute(key) { return this.attributes[key] ?? null; },
    addEventListener(name, callback) { if (!listeners.has(name)) listeners.set(name, []); listeners.get(name).push(callback); },
    dispatch(name, event = {}) { return Promise.all((listeners.get(name) || []).map(fn => fn(event))); },
    focus() { this.focusCount++; },
    classList: {
      contains: key => classes.has(key), add: key => classes.add(key), remove: key => classes.delete(key),
      toggle(key, force) { const enabled = force === undefined ? !classes.has(key) : force;
        if (enabled) classes.add(key); else classes.delete(key); return enabled; },
    },
  };
}
const flush = () => new Promise(resolve => setImmediate(resolve));

// Execute production code with browser/network/timer APIs replaced. No real
// gateway, robot command, browser or persistent timer is used by this harness.
function dashboard({ visible = false, native = false, rejectNative = false, delayedNative = false } = {}) {
  const ids = Object.fromEntries([...html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, node()]));
  const root = ids["view-observer"], frame = ids["obs-scene-frame"], button = ids["obs-present"];
  root.hidden = !visible;
  const document = Object.assign(node(), { body: node(), fullscreenElement: null, getElementById: id => ids[id] ?? null });
  const window = Object.assign(node(), { location: { origin: "http://127.0.0.1:8088" } });
  const messages = [], loads = [], requests = [], timers = new Map();
  const frameWindow = { postMessage: (data, origin) => messages.push({ data, origin }) };
  frame.contentWindow = frameWindow;
  Object.defineProperty(frame, "src", { get: () => loads.at(-1), set: value => loads.push(value) });
  let now = 1000, sequence = 0, mutate, requested = 0, exited = 0, resolveNative;
  const schedule = (callback, delay, repeat = false) => {
    const id = ++sequence; timers.set(id, { callback, at: now + delay, repeat: repeat ? delay : 0 }); return id;
  };
  if (native) root.requestFullscreen = async () => {
    requested++; if (rejectNative) throw new Error("Fullscreen denied");
    if (delayedNative) await new Promise(resolve => { resolveNative = resolve; });
    document.fullscreenElement = root; await document.dispatch("fullscreenchange");
  };
  document.exitFullscreen = async () => {
    exited++; document.fullscreenElement = null; await document.dispatch("fullscreenchange");
  };
  vm.runInContext(source, vm.createContext({ document, window, AbortController,
    performance: { now: () => now },
    MutationObserver: class { constructor(callback) { mutate = callback; } observe() {} },
    setTimeout: (callback, delay) => schedule(callback, delay), clearTimeout: id => timers.delete(id),
    setInterval: (callback, delay) => schedule(callback, delay, true),
    fetch: (url, options) => {
      assert.equal(url, "/api/observer");
      assert.ok(options.method === undefined || options.method === "GET", "Observer is read-only");
      return new Promise((resolve, reject) => requests.push({ url, options, resolve, reject }));
    },
  }));
  return {
    ids, root, frame, button, document, window, frameWindow, messages, loads, requests,
    counts: () => ({ requested, exited }),
    setHidden(hidden) { root.hidden = hidden; mutate(); },
    async setDocumentHidden(hidden) { document.hidden = hidden; await document.dispatch("visibilitychange"); },
    async reply(index, data = snapshot(), { ok = true, redirected = false } = {}) {
      requests[index].resolve({ ok, redirected, json: async () => data }); await flush();
    },
    async reject(index) { requests[index].reject(new Error("Offline")); await flush(); },
    async finishNative() { resolveNative(); await flush(); },
    async advance(milliseconds) {
      const target = now + milliseconds;
      while (true) {
        const next = [...timers.entries()].filter(([, timer]) => timer.at <= target)
          .sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0];
        if (!next) break;
        const [id, timer] = next; now = timer.at; timers.delete(id);
        if (timer.repeat) timers.set(id, { ...timer, at: now + timer.repeat });
        timer.callback(); await flush();
      }
      now = target;
    },
  };
}

test("hidden observer neither polls nor loads its scene; reopening loads once and polls once", async () => {
  const page = dashboard(); await page.advance(10000);
  assert.equal(page.requests.length, 0); assert.deepEqual(page.loads, []);
  page.setHidden(false); assert.deepEqual(page.loads, ["/observer/scene"]); assert.equal(page.requests.length, 1);
  await page.reply(0); page.setHidden(true); assert.equal(page.messages.at(-1).data.visible, false);
  await page.advance(10000); assert.equal(page.requests.length, 1);
  page.setHidden(false); assert.equal(page.loads.length, 1); assert.equal(page.requests.length, 2);
  assert.equal(page.root.dataset.state, "unknown", "Old control is not presented as fresh on resume");
  await page.reply(1); await page.advance(1000);
  assert.equal(page.requests.length, 3, "Exactly one poll is scheduled after resume");
});
test("document visibility and page lifecycle suspend requests and notify the scene", async () => {
  const page = dashboard({ visible: true }); await page.setDocumentHidden(true);
  assert.equal(page.requests[0].options.signal.aborted, true); assert.equal(page.messages.at(-1).data.visible, false);
  await page.advance(10000); assert.equal(page.requests.length, 1);
  await page.setDocumentHidden(false); assert.equal(page.requests.length, 2);
  await page.window.dispatch("pagehide");
  assert.equal(page.requests[1].options.signal.aborted, true); assert.equal(page.messages.at(-1).data.visible, false);
  await page.advance(10000); assert.equal(page.requests.length, 2);
  await page.window.dispatch("pageshow"); assert.equal(page.requests.length, 3);
  assert.equal(page.loads.length, 1); assert.equal(page.messages.at(-1).data.visible, true);
});
test("late aborted responses cannot overwrite a newly visible observer generation", async () => {
  const page = dashboard({ visible: true }); page.setHidden(true); page.setHidden(false);
  await page.reply(1, snapshot({ active: true, client_id: "tertiary" }));
  assert.equal(page.ids["obs-owner"].textContent, "Lynx");
  await page.reply(0, snapshot({ active: true, client_id: "primary" }));
  assert.equal(page.ids["obs-owner"].textContent, "Lynx");
  await page.advance(1000); assert.equal(page.requests.length, 3);
});
test("scene readiness accepts only the expected frame and exact origin", async () => {
  const page = dashboard({ visible: true }), count = page.messages.length;
  for (const event of [
    { source: {}, origin: page.window.location.origin, data: { type: "picker-observer-ready" } },
    { source: page.frameWindow, origin: "https://other.invalid", data: { type: "picker-observer-ready" } },
    { source: page.frameWindow, origin: page.window.location.origin, data: { type: "other" } },
  ]) await page.window.dispatch("message", event);
  assert.equal(page.messages.length, count);
  await page.window.dispatch("message", { source: page.frameWindow, origin: page.window.location.origin,
    data: { type: "picker-observer-ready" } });
  assert.equal(page.messages.length, count + 1); assert.equal(page.messages.at(-1).data.visible, true);
  page.setHidden(true); await page.frame.dispatch("load"); assert.equal(page.messages.at(-1).data.visible, false);
  assert.ok(page.messages.every(message => message.origin === page.window.location.origin));
});
test("rendered owner highlights clear on loss, keep last evidence, and recover without commands", async () => {
  const page = dashboard({ visible: true }); await page.reply(0);
  assert.equal(page.ids["obs-role-secondary"].dataset.active, "true");
  await page.advance(1000); await page.reject(1); assert.equal(page.root.dataset.state, "unknown");
  assert.match(page.ids["obs-owner-detail"].textContent, /Last seen: Raspberry Pi/);
  for (const role of ["primary", "secondary", "tertiary"]) assert.equal(page.ids[`obs-role-${role}`].dataset.active, "false");
  await page.advance(3000); await page.reply(2, snapshot({ active: true, client_id: "primary" }));
  assert.equal(page.ids["obs-role-primary"].dataset.active, "true"); assert.equal(page.ids["obs-owner"].textContent, "Primary computer");
});
test("unchanged polls do not rewrite the live announcement and external identities stay text", async () => {
  const page = dashboard({ visible: true }); await page.reply(0); const writes = page.ids["obs-owner"].textWrites;
  await page.advance(1000); await page.reply(1); assert.equal(page.ids["obs-owner"].textWrites, writes);
  await page.advance(1000); await page.reply(2, snapshot({ active: true, client_id: "<img src=x onerror=alert(1)>" }));
  assert.equal(page.ids["obs-owner"].textContent, "<img src=x onerror=alert(1)>");
  for (const role of ["primary", "secondary", "tertiary"]) assert.equal(page.ids[`obs-role-${role}`].dataset.active, "false");
});
test("invalid or redirected responses cannot create a fresh control owner", async () => {
  for (const [data, options] of [[{ ...snapshot(), read_only: false }, {}],
    [{ ...snapshot(), sections: [] }, {}], [snapshot(), { redirected: true }], [snapshot(), { ok: false }]]) {
    const page = dashboard({ visible: true }); await page.reply(0, data, options);
    assert.equal(page.root.dataset.state, "unknown"); assert.equal(page.ids["obs-role-secondary"].dataset.active, "false");
  }
});
test("native presentation restores its label and focus on exit", async () => {
  const page = dashboard({ visible: true, native: true }); await page.button.dispatch("click");
  assert.equal(page.document.fullscreenElement, page.root); assert.equal(page.button.attributes["aria-pressed"], "true");
  assert.equal(page.ids["obs-present-label"].textContent, "Exit presentation");
  await page.button.dispatch("click"); assert.equal(page.document.fullscreenElement, null);
  assert.equal(page.button.attributes["aria-pressed"], "false"); assert.equal(page.ids["obs-present-label"].textContent, "Present");
  assert.ok(page.button.focusCount > 0); assert.deepEqual(page.counts(), { requested: 1, exited: 1 });
});
test("unavailable or rejected fullscreen falls back to presentation and Escape restores focus", async () => {
  for (const options of [{}, { native: true, rejectNative: true }]) {
    const page = dashboard({ visible: true, ...options }); await page.button.dispatch("click");
    assert.equal(page.root.classList.contains("observer-presenting"), true);
    assert.equal(page.document.body.classList.contains("observer-presentation-active"), true);
    await page.document.dispatch("keydown", { key: "Escape" });
    assert.equal(page.root.classList.contains("observer-presenting"), false);
    assert.equal(page.document.body.classList.contains("observer-presentation-active"), false);
    assert.equal(page.button.attributes["aria-pressed"], "false"); assert.ok(page.button.focusCount > 0);
  }
});
test("hiding the observer exits native and fallback presentation without focusing a hidden tab", async () => {
  for (const native of [false, true]) {
    const page = dashboard({ visible: true, native }); await page.button.dispatch("click"); page.setHidden(true); await flush();
    assert.equal(page.document.fullscreenElement, null); assert.equal(page.root.classList.contains("observer-presenting"), false);
    assert.equal(page.document.body.classList.contains("observer-presentation-active"), false); assert.equal(page.button.focusCount, 0);
  }
});
test("delayed native fullscreen cannot reopen a hidden or departed presentation", async () => {
  for (const leave of [page => page.setHidden(true), page => page.window.dispatch("pagehide")]) {
    const page = dashboard({ visible: true, native: true, delayedNative: true });
    const entering = page.button.dispatch("click"); await page.button.dispatch("click"); assert.equal(page.counts().requested, 1);
    await leave(page); await page.finishNative(); await entering;
    assert.equal(page.document.fullscreenElement, null); assert.equal(page.root.classList.contains("observer-presenting"), false);
    assert.equal(page.button.attributes["aria-pressed"], "false");
  }
});
