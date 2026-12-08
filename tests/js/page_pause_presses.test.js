// Presses on the listening pause's controls: a held key and an older press on another control never authorize a newer action.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, rq, PATH, POLL, settle } = require("./page_harness.js");
const { KEY, DRIVE, control, reachable, tile, tap, pauseNow, listening, cueEnds } = require("./pause_fixture.js");

// ---- A held key ------------------------------------------------------------

for (const key of [" ", "Enter"]) {
  test(`holding ${JSON.stringify(key)} on Dictate's Stop: autorepeat never authorizes the Dictate that replaced it`, async () => {
    const h = await paired();
    h.$("dictate").click();
    await h.answer(PATH.TICKET, 200, { ticket: "t" });
    const dictation = h.rec();
    h.$("dictate").dispatch("keydown", { key, repeat: false });
    dictation.end();
    h.pause.set(true);
    assert.equal(h.$("dictate").textContent, "Dictate");
    h.$("dictate").dispatch("keydown", { key, repeat: true });
    h.$("dictate").dispatch("keyup", { key });
    h.$("dictate").click();
    await settle();
    assert.equal(h.recs.length, 1, "no second recognizer");
    assert.equal(h.pause.on(), true, "the pause stands");
  });
}

test("a second keydown of the held key without a repeat flag is a repeat too", async () => {
  const h = await paired();
  h.$("dictate").click();
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  const dictation = h.rec();
  h.$("dictate").dispatch("keydown", { key: " " });
  dictation.end();
  h.pause.set(true);
  h.$("dictate").dispatch("keydown", { key: " " });
  h.$("dictate").dispatch("keyup", { key: " " });
  h.$("dictate").click();
  assert.equal(h.recs.length, 1);
  assert.equal(h.pause.on(), true);
});

test("a fresh key press after the release still works", async () => {
  const h = await paired();
  h.$("dictate").dispatch("keydown", { key: " " });
  h.$("dictate").dispatch("keyup", { key: " " });
  h.$("dictate").click();
  assert.equal(h.recs.length, 1, "Dictate started");
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  h.$("dictate").dispatch("keydown", { key: " " });
  h.$("dictate").dispatch("keyup", { key: " " });
  h.$("dictate").click();
  assert.equal(h.rec().aborts, 1, "the second press stopped it");
});

// ---- One press for the whole document ---------------------------------------

test("a press on a Drive tile, then a pause, then a plain click on Resume does not resume", async () => {
  const h = await paired(undefined, DRIVE);
  h.touch(tile(h), "pointerdown");
  h.pause.set(true);
  assert.equal(control.page(h).textContent, "Resume listening");
  control.page(h).click();
  assert.equal(h.pause.on(), true);
});

test("a press on Resume, then a plain click on a Drive tile starts nothing", async () => {
  const h = await paired(undefined, DRIVE);
  pauseNow(h);
  h.touch(control.page(h), "pointerdown");
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 0);
  assert.equal(h.pause.on(), true);
});

test("a press on Dictate, then a plain click on a Drive tile starts nothing", async () => {
  const h = await paired(undefined, DRIVE);
  h.touch(h.$("dictate"), "pointerdown");
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 0);
});

test("a click with no press anywhere still acts on a control, and so does the next one", async () => {
  const h = await paired(undefined, DRIVE);
  tap(h, control.page(h));
  assert.equal(h.pause.on(), true);
  control.page(h).click();
  assert.equal(h.pause.on(), false);
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 1, "the tile started");
});

