/* Audience observer: cached read-only ownership and an independently paced 3D view. */
(() => {
  "use strict";
  const roles = ["primary", "secondary", "tertiary"];
  const names = { primary: "Primary computer", secondary: "Raspberry Pi", tertiary: "Lynx" };
  const finite = value => typeof value === "number" && Number.isFinite(value);
  const label = value => Object.hasOwn(names, value) ? names[value] : value;

  function reading(snapshot, key, elapsed = 0, online = true) {
    const section = snapshot?.sections?.[key];
    const validAge = finite(section?.age_seconds) && section.age_seconds >= 0 && finite(elapsed) && elapsed >= 0;
    const age = validAge ? section.age_seconds + elapsed : null;
    const limit = finite(snapshot?.stale_after) && snapshot.stale_after > 0 ? Math.min(20, snapshot.stale_after) : 20;
    const fresh = Boolean(online && ["live", "degraded", "demo"].includes(snapshot?.status)
      && section?.state === "ok" && section.stale === false && age !== null && age <= limit);
    return { data: section?.data || {}, fresh, age, state: section?.state,
      stamp: age === null ? "Not received" : `${fresh ? "" : "Last known · "}${Math.floor(age)}s ago` };
  }

  function ownership(snapshot, elapsed = 0, online = true) {
    const control = reading(snapshot, "control", elapsed, online);
    const id = typeof control.data.client_id === "string" ? control.data.client_id.trim() : "";
    const demo = snapshot?.status === "demo";
    const connected = demo ? "Demo preview" : "Connected";
    if (!snapshot) return { state: "connecting", name: "Connecting…", role: null,
      detail: "Waiting for the control signal.", connection: "Connecting", demo: false };
    if (control.fresh && control.data.active === true && id) {
      return { state: "active", name: label(id), role: roles.includes(id) ? id : null,
        detail: demo ? "Simulated control handover." : "Currently holding robot control.", connection: connected, demo };
    }
    if (control.fresh && control.data.active === false) {
      return { state: "idle", name: "Awaiting control", role: null,
        detail: "No device currently holds robot control.", connection: connected, demo };
    }
    const disconnected = !online || snapshot.status === "offline";
    let detail = control.data.active === true && id ? `Last seen: ${label(id)}. Awaiting a fresh signal.` : "Waiting for a fresh control signal.";
    let connection = disconnected ? "Connection lost" : "Signal unavailable";
    if (snapshot.status === "unconfigured") { connection = "Not configured"; detail = "Connect this observer to the robot gateway."; }
    else if (snapshot.status === "auth_error" || control.state === "auth_error") { connection = "Access rejected"; detail = "The observer could not read control ownership."; }
    return { state: "unknown", name: disconnected ? "Connection lost" : "Control unknown", role: null, detail, connection, demo };
  }

  if (typeof module !== "undefined" && module.exports) module.exports = { reading, ownership };
  if (typeof document === "undefined") return;
  const root = document.getElementById("view-observer");
  if (!root) return;
  const el = id => document.getElementById(`obs-${id}`);
  const frame = el("scene-frame"), present = el("present");
  const text = (id, value) => { const node = el(id); if (node.textContent !== value) node.textContent = value; };
  let snapshot = null, receivedAt = 0, online = false, running = false, generation = 0;
  let timer = null, abort = null, pageActive = true, frameLoaded = false;
  let presenting = false, presentationAttempt = 0, presentationBusy = false;

  function render() {
    const elapsed = snapshot ? Math.max(0, (performance.now() - receivedAt) / 1000) : 0;
    const owner = ownership(snapshot, elapsed, online);
    root.dataset.state = owner.state;
    text("owner", owner.name);
    text("owner-detail", owner.detail);
    text("owner-kicker", owner.state === "active" ? "IN CONTROL" : "CONTROL STATUS");
    text("connection", owner.connection);
    el("demo").hidden = !owner.demo;
    for (const role of roles) {
      const active = role === owner.role;
      el(`role-${role}`).dataset.active = String(active);
      el(`role-${role}`).setAttribute("aria-label", `${names[role]}${active ? ", in control" : ""}`);
    }
  }

  async function poll(current) {
    if (!running || current !== generation) return;
    abort = new AbortController();
    const requestAbort = abort;
    const timeout = setTimeout(() => requestAbort.abort(), 4500);
    try {
      const response = await fetch("/api/observer", { cache: "no-store", credentials: "same-origin", signal: requestAbort.signal });
      if (!response.ok || response.redirected) throw new Error("Observer unavailable");
      const data = await response.json();
      if (data?.read_only !== true || !data.sections || typeof data.sections !== "object" || Array.isArray(data.sections)) throw new Error("Invalid observer response");
      if (!running || current !== generation) return;
      snapshot = data; receivedAt = performance.now(); online = true;
    } catch (_) {
      if (!running || current !== generation) return;
      online = false;
      if (!snapshot) snapshot = { status: "offline", sections: {} };
    } finally { clearTimeout(timeout); }
    if (running && current === generation) {
      render(); timer = setTimeout(() => poll(current), online ? 1000 : 3000);
    }
  }

  function sceneVisibility() {
    if (frameLoaded) frame.contentWindow?.postMessage({ type: "picker-observer-visibility", visible: running }, window.location.origin);
  }
  frame.addEventListener("load", sceneVisibility);
  window.addEventListener("message", event => {
    if (event.source === frame.contentWindow && event.origin === window.location.origin && event.data?.type === "picker-observer-ready") sceneVisibility();
  });

  function updatePresentation() {
    const wasPresenting = presenting;
    presenting = document.fullscreenElement === root || root.classList.contains("observer-presenting");
    document.body.classList.toggle("observer-presentation-active", presenting);
    present.setAttribute("aria-pressed", String(presenting));
    text("present-label", presenting ? "Exit presentation" : "Present");
    if (wasPresenting && !presenting && !root.hidden && !document.hidden) present.focus();
  }
  function exitPresentation() {
    presentationAttempt += 1;
    root.classList.remove("observer-presenting");
    if (document.fullscreenElement === root) document.exitFullscreen?.().catch(() => {});
    updatePresentation();
  }
  present.addEventListener("click", async () => {
    if (presentationBusy) return;
    if (presenting) { exitPresentation(); return; }
    const attempt = ++presentationAttempt;
    presentationBusy = true;
    try {
      if (!root.requestFullscreen) throw new Error("Fullscreen unavailable");
      await root.requestFullscreen();
      if (attempt !== presentationAttempt || root.hidden || document.hidden) {
        if (document.fullscreenElement === root) await document.exitFullscreen?.();
      }
    } catch (_) {
      if (attempt === presentationAttempt && !root.hidden && !document.hidden) root.classList.add("observer-presenting");
    } finally { presentationBusy = false; updatePresentation(); }
  });
  document.addEventListener("fullscreenchange", updatePresentation);
  document.addEventListener("keydown", event => { if (event.key === "Escape" && presenting) exitPresentation(); });

  function sync() {
    const wanted = pageActive && !document.hidden && !root.hidden;
    if (!wanted && root.hidden) exitPresentation();
    if (wanted === running) return;
    running = wanted; generation += 1;
    clearTimeout(timer); abort?.abort();
    if (running && !frameLoaded) { frameLoaded = true; frame.src = "/observer/scene"; }
    sceneVisibility();
    if (running) { online = false; render(); poll(generation); }
  }
  new MutationObserver(sync).observe(root, { attributes: true, attributeFilter: ["hidden"] });
  document.addEventListener("visibilitychange", sync);
  window.addEventListener("pagehide", () => { pageActive = false; sync(); exitPresentation(); });
  window.addEventListener("pageshow", () => { pageActive = true; sync(); });
  setInterval(() => { if (running) render(); }, 1000);
  sync();
})();
