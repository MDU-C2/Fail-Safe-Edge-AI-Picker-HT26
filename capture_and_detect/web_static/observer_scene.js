"use strict";

(() => {
  const panel = document.getElementById("view-scene");
  if (!panel) return;
  const framed = window.parent !== window;
  // CSS hiding an iframe does not hide its document. Keep it suspended until
  // the containing observer explicitly confirms that it is visible.
  panel.hidden = framed;
  if (!framed) return;
  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || event.origin !== window.location.origin) return;
    if (event.data?.type !== "picker-observer-visibility" || typeof event.data.visible !== "boolean") return;
    panel.hidden = !event.data.visible;
  });
  window.parent.postMessage({ type: "picker-observer-ready" }, window.location.origin);
})();
