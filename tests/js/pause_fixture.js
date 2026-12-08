// The listening pause's controls as the page tests find them (listen_pause.js),
// and the steps its tests share. Run under the page harness (page_harness.js).
"use strict";
const assert = require("node:assert/strict");
const { paired, snap, settle, PATH, L } = require("./page_harness.js");
const { G } = require("./grant_ids.js");

const KEY = "desk.listenpause";
const LINE = "The mic is muted. No mic opens until you tap Unmute the mic, Tap to talk, Start conversation or " +
  "Dictate. Replies are still read.";
const UNSAVED = "This change may not survive a reload.";
const DRIVE = { hash: "#drive" };

const bound = (k) => k.getAttribute("data-pause-action") !== null;
// The page-level control, and the overlay's slot beside End: Desk's control or Drive's.
const inSlot = (h, place) => h.$("conv-pause-control").all(bound)
  .find((k) => k.getAttribute("data-pause-place") === place) || null;
const control = {
  page: (h) => h.$("listen-pause-control").all(bound)[0] || null,
  overlay: (h) => inSlot(h, "overlay"),
  drive: (h) => inSlot(h, "drive")
};
// The pause controls a tap can reach: the page behind the overlay is inert.
function reachable(h) {
  const overlayUp = !h.$("conv-overlay").hidden;
  const found = [];
  if (!overlayUp && !h.$("listen-pause").hidden && control.page(h)) found.push(control.page(h));
  if (overlayUp && !h.$("conv-pause-control").hidden && control.overlay(h)) found.push(control.overlay(h));
  if (overlayUp && !h.$("conv-pause-control").hidden && control.drive(h)) found.push(control.drive(h));
  return found;
}
const tile = (h, id = "s1") => h.$("drive-grid").querySelectorAll("[data-binding]")
  .find((t) => t.getAttribute("data-session") === id);
const stopIt = (h) => h.$("page-playback").firstChild;
const starts = (h) => h.counts().starts;

// A real tap: pointer down, up and the click it makes.
function tap(h, node) {
  h.touch(node, "pointerdown");
  h.touch(node, "pointerup");
  h.touch(node, "click");
}

// Paused from the page-level control, which then offers Resume.
function pauseNow(h) {
  control.page(h).click();
  assert.equal(control.page(h).textContent, "Unmute the mic");
}

// A Start from Desk or a Drive tile, through to the open mic.
async function listening(h, drive) {
  (drive ? tile(h) : h.$("conv-start")).click();
  await settle();
  await h.answer(PATH.STATE, 200, snap());
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.state(), "Listening.");
  return h;
}

// Beats answered while time passes, so only the limit under test can end it.
async function keepBeating(h, ms) {
  for (let left = ms; left > 0; left -= L.LIMITS.BEAT_MS) {
    await h.advance(Math.min(left, L.LIMITS.BEAT_MS));
    for (const beat of h.pending(PATH.BEAT)) {
      beat.answer(200, { grant: G.g1, expires_in: 15 });
      await settle();
    }
  }
}

// The cue that is playing ends, and the guard after it passes.
async function cueEnds(h) {
  h.utt().fire("end");
  await settle();
  await h.advance(L.LIMITS.GUARD_MS);
}

async function pairedPaused(first, opts) {
  const h = await paired(first, opts);
  pauseNow(h);
  return h;
}

module.exports = { KEY, LINE, UNSAVED, DRIVE, control, reachable, tile, stopIt, starts, tap, pauseNow, listening,
  keepBeating, cueEnds, pairedPaused };
