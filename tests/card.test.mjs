// Which parts of the robot's path the card draws. Run with: node --test tests/card.test.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../custom_components/xiaomi_live_map/frontend/xiaomi-live-map-card.js", import.meta.url), "utf8");
const DRIVE = 0, CLEAN = 1, VACUUM = 1, MOP = 3;

function element() {
  const attrs = {};
  return { attrs, style: {}, classList: { add() {}, remove() {} }, setAttribute: (k, v) => { attrs[k] = v; } };
}

function newCard() {
  const defined = {};
  const window = { customCards: [] };
  vm.runInNewContext(source, {
    window, console, HTMLElement: class { attachShadow() {} }, document: { createElementNS: element, createElement: element },
    customElements: { define: (name, cls) => { defined[name] = cls; }, get: (name) => defined[name] },
  });
  const card = new defined["xiaomi-live-map-card"]();
  card._mopModes = new Set([2, 3]);
  for (const k of ["_path", "_mop", "_lead", "_bot", "_botRot", "_gPath", "_legend", "_empty"]) card[k] = element();
  card._base = {}; card._grid = [];
  card._updateChips = card._updateGo = card._tick = () => {};
  return card;
}

const live = (points, from = 0) => ({ active: true, path_from: from, path_pts: points.flat() });

// Lines as "x,y>x,y", in map coordinates (the drawing has y pointing down).
function lines(d) {
  const out = []; let at = null;
  for (const [, cmd, x, y] of (d || "").matchAll(/([ML])(-?[\d.]+) (-?[\d.]+)/g)) {
    const to = `${x},${0 - y}`;
    if (cmd === "L") out.push(`${at}>${to}`);
    at = to;
  }
  return out;
}

const WASH_TRIP = [
  [0, 0, CLEAN, MOP], [100, 0, CLEAN, MOP],
  [200, 100, DRIVE, MOP], [900, 900, DRIVE, MOP], [200, 200, DRIVE, MOP], // to the station and back
  [100, 200, CLEAN, MOP], [0, 200, CLEAN, MOP],
];
const CLEANED = ["0,0>100,0", "100,200>0,200"];

test("trips to the station are not drawn while cleaning", () => {
  const card = newCard();
  card._onMsg(live(WASH_TRIP));
  assert.deepEqual(lines(card._path.attrs.d), CLEANED);
  assert.deepEqual(lines(card._mop.attrs.d), CLEANED);
});

test("trips to the station are not drawn when points arrive one by one", () => {
  const card = newCard();
  WASH_TRIP.forEach((p, i) => { card._onMsg(live([p], i)); card._append(i); });
  assert.deepEqual(lines(card._path.attrs.d), CLEANED);
  assert.deepEqual(lines(card._mop.attrs.d), CLEANED);
});

test("trips to the station are not drawn in the last clean", () => {
  const card = newCard();
  card._onMsg({ active: false, last_path: WASH_TRIP.flat(), last_ts: 1, path_from: 0, path_pts: [0, 0, DRIVE, MOP] });
  assert.deepEqual(lines(card._path.attrs.d), CLEANED);
  assert.deepEqual(lines(card._mop.attrs.d), CLEANED);
});

test("long straight rows are drawn", () => {
  const card = newCard();
  card._onMsg(live([[0, 0, CLEAN, MOP], [3000, 0, CLEAN, MOP], [3000, 100, CLEAN, VACUUM], [0, 100, CLEAN, VACUUM]]));
  assert.deepEqual(lines(card._path.attrs.d), ["0,0>3000,0", "3000,0>3000,100", "3000,100>0,100"]);
  assert.deepEqual(lines(card._mop.attrs.d), ["0,0>3000,0"]);
});

test("the robot moves along a trip without drawing a line behind it", () => {
  const card = newCard();
  card._onMsg(live(WASH_TRIP));
  card._idx = 2.5; card._placeRobot(true);
  assert.equal(card._lead.style.display, "none");
  assert.match(card._bot.attrs.transform, /translate\(550 -500\)/);
  card._idx = 0.5; card._placeRobot(true);
  assert.equal(card._lead.style.display, "");
});
