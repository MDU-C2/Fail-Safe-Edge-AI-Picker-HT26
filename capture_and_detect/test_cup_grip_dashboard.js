"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "web_static/app.js"), "utf8");
const code = source.slice(source.indexOf("  function renderCups()"), source.indexOf("  function renderInventory()"));
function node() {
  return { children: [], dataset: {}, textContent: "", attributes: {},
    append(...items) { this.children.push(...items); }, replaceChildren() { this.children = []; },
    setAttribute(k, v) { this.attributes[k] = v; }, addEventListener() {},
    set innerHTML(value) { assert.ok(value.startsWith('<svg viewBox="0 0 20 20"')); } };
}
function render(cup) {
  const dom = { "cup-list": node(), "cup-count": node() };
  const context = vm.createContext({ dom, state: { inventory: { capture: "frame-1" } }, cardsKey: null,
    cups: () => [cup], chooseCup() { throw new Error("Rendering must not issue an action"); },
    text(id, value) { dom[id].textContent = String(value); },
    document: { createElement: node, createTextNode(value) { return { textContent: value }; } } });
  vm.runInContext(code + "\nrenderCups();", context);
  return dom["cup-list"].children[0];
}
function detail(card, cls) { return card.children.find(n => n.className?.includes(cls)); }
test("cup card displays measured diameter, actual opening and neighbour clearance", () => {
  const card = render({ id: 1, selectable: true, pick_available: true, diameter: 65.2,
    gripper_opening_mm: 105.2, neighbour_count: 2, grip_clearance: 12.3 });
  assert.equal(detail(card, "cup-grip").textContent, "Base Ø65.2 mm · opening 105.2 mm");
  assert.match(detail(card, "cup-grip").title, /before approaching.*after descent/);
  assert.equal(detail(card, "cup-neighbours").textContent, "2 neighbours · clearance 12.3 mm");
});
test("unknown diameter and invalid metadata cannot appear as measured values", () => {
  const card = render({ id: 2, selectable: false, diameter: "<img>", gripper_opening_mm: 125,
    neighbour_count: null, grip_clearance: NaN });
  assert.equal(detail(card, "cup-grip").textContent, "Base diameter unavailable · opening 125.0 mm");
  assert.equal(detail(card, "cup-neighbours").textContent, "Neighbour count unavailable");
});
test("isolated and single-neighbour cups are distinguished", () => {
  for (const [count, text] of [[0, "0 neighbours"], [1, "1 neighbour"]]) {
    const card = render({ id: 3, selectable: true, neighbour_count: count });
    assert.equal(detail(card, "cup-neighbours").textContent, text);
  }
});
