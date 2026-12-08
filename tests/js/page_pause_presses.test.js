// Presses on the listening pause's controls: a held key and an older press on another control never authorize a newer action.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, PATH, settle } = require("./page_harness.js");
const { DRIVE, control, tile, tap, pairedPaused, pauseNow, listening, cueEnds } = require("./pause_fixture.js");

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


// ---- A press anywhere on the document -----------------------------------------

// A press that starts on something no control owns: another button, a plain
// element, the page background.
const STRAY = {
  End: (h) => h.$("conv-end"),
  "a plain div": (h) => h.document.createElement("div"),
  "the body": (h) => h.document.body
};
function down(h, node) {
  h.document.dispatchCapture("pointerdown", { target: node, detail: 0, button: 0, pointerId: 2, pointerType: "touch" });
}
function plainClick(h, node) {
  if (node === h.document.body) h.document.dispatchCapture("click", { target: node, detail: 0 });
  else node.dispatch("click", { detail: 0 });
}
// The conversation parked by the overlay's Pause, in Desk or Drive.
async function parked(drive) {
  const h = await listening(await paired(undefined, drive ? DRIVE : {}), drive);
  (drive ? control.drive(h) : control.overlay(h)).click();
  await settle();
  await cueEnds(h);
  assert.equal(h.state(), "Listening is paused. Tap Resume to talk.");
  return h;
}
const CONTROLS = {
  "Resume on the page": { make: () => pairedPaused(), node: (h) => control.page(h), end: false },
  "Resume on the Desk overlay": { make: () => parked(false), node: (h) => control.overlay(h), end: true },
  "Resume on the Drive overlay": { make: () => parked(true), node: (h) => control.drive(h), end: true },
  "a tile's Tap to talk": { make: () => pairedPaused(undefined, DRIVE), node: (h) => tile(h), end: false },
  "Start conversation": { make: () => pairedPaused(), node: (h) => h.$("conv-start"), end: false },
  "Dictate": { make: () => pairedPaused(), node: (h) => h.$("dictate"), end: false }
};

for (const [name, spec] of Object.entries(CONTROLS)) {
  for (const [stray, pick] of Object.entries(STRAY)) {
    if (stray === "End" && !spec.end) continue;
    test(`a press on ${stray}, then a plain click on ${name}, changes nothing`, async () => {
      const h = await spec.make();
      const recs = h.recs.length, states = h.all(PATH.STATE).length;
      down(h, pick(h));
      plainClick(h, spec.node(h));
      await settle();
      assert.equal(h.pause.on(), true, "the pause stands");
      assert.equal(h.recs.length, recs, "no recognizer");
      assert.equal(h.all(PATH.STATE).length, states, "nothing started");
    });
  }
}

test("the unrelated element's own click clears its press, so a later press-free click on Resume works", async () => {
  const h = await parked(false);
  const end = h.$("conv-end");
  down(h, end);
  plainClick(h, h.document.body);
  plainClick(h, control.overlay(h));
  assert.equal(h.pause.on(), false, "press-free after the stray press ended");
});

test("a stray press cancelled, or released elsewhere, leaves nothing outstanding", async () => {
  for (const how of ["pointercancel", "pointerup elsewhere"]) {
    const h = await parked(false);
    down(h, h.$("conv-end"));
    if (how === "pointercancel") h.document.dispatchCapture("pointercancel", { target: h.$("conv-end"), pointerId: 2 });
    else h.document.dispatchCapture("pointerup", { target: h.document.body, pointerId: 2 });
    plainClick(h, control.overlay(h));
    assert.equal(h.pause.on(), false, how);
  }
});

// ---- A lost keyup -------------------------------------------------------------

test("a keyup lost to another window: the next keydown that says repeat false is a fresh press", async () => {
  const h = await paired();
  h.$("dictate").dispatch("keydown", { key: "Enter", repeat: false });
  h.$("dictate").click();
  assert.equal(h.recs.length, 1);
  // The keyup never arrives; the fresh Enter on the control that now shows Stop.
  h.$("dictate").dispatch("keydown", { key: "Enter", repeat: false });
  h.$("dictate").click();
  assert.equal(h.rec().aborts, 1, "the fresh press stopped it");
});

test("window blur and a hidden page forget the held key", async () => {
  for (const loss of ["window:blur", "visibilitychange"]) {
    const h = await paired();
    control.page(h).dispatch("keydown", { key: "Enter" });
    control.page(h).click();
    assert.equal(h.pause.on(), true);
    if (loss === "visibilitychange") h.document.visibilityState = "hidden";
    h.document.dispatchCapture(loss, {});
    h.document.visibilityState = "visible";
    control.page(h).dispatch("keydown", { key: "Enter" });
    control.page(h).click();
    assert.equal(h.pause.on(), false, loss + ": the fresh Enter resumed");
  }
});
