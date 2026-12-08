// A parked conversation: a tapped Pause during a guarded restart still says Muted., and the spoken-command hint goes while no mic is open.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, rq, PATH, POLL, settle } = require("./page_harness.js");
const { KEY, DRIVE, control, reachable, tile, tap, pauseNow, listening, cueEnds } = require("./pause_fixture.js");

// ---- Pause during a guarded restart -----------------------------------------

test("a tapped Pause while the mic waits on a guarded restart still says Muted. and then parks", async () => {
  let conv = null;
  const h = await listening(await paired(undefined, { patchConversation: (c) => { conv = c; } }));
  // A page sound just ended, so the restart after the recognizer's end waits on the guard.
  conv.reserveSound()();
  h.rec().end();
  assert.equal(h.state(), "Waiting for the mic.");
  assert.equal(h.recs.length, 1, "the restart is guarded");
  control.overlay(h).click();
  await settle();
  assert.equal(h.utt() && h.utt().text, "Muted.");
  await cueEnds(h);
  assert.equal(h.state(), "The mic is muted. Tap Unmute the mic to talk.");
  assert.equal(h.recs.length, 1, "no recognizer opened");
});

// ---- The spoken-command hint -------------------------------------------------

for (const drive of [false, true]) {
  test(`${drive ? "Drive" : "Desk"}: the spoken-command hint is hidden while the conversation is parked`, async () => {
    const h = await listening(await paired(undefined, drive ? DRIVE : {}), drive);
    assert.equal(h.$("conv-commands").hidden, false);
    (drive ? control.drive(h) : control.overlay(h)).click();
    await settle();
    await cueEnds(h);
    assert.equal(h.state(), "The mic is muted. Tap Unmute the mic to talk.");
    assert.equal(h.$("conv-commands").hidden, true, "parked: nothing can be heard");
    (drive ? control.drive(h) : control.overlay(h)).click();
    await settle();
    assert.equal(h.$("conv-commands").hidden, false, "listening again");
  });
}
