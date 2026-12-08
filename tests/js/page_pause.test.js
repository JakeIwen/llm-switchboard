// Pausing listening on the tablet page (listen_pause.js, through the real page
// in the page harness): the controls and their words in both views and in the
// overlay, the stored choice, and presses bound to what their control showed.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { page, paired, repaired, last, snap, rq, PATH, POLL, L, REASON, settle } = require("./page_harness.js");
const { KEY, LINE, UNSAVED, DRIVE, control, reachable, tile, stopIt, starts, tap, pauseNow, listening, cueEnds } =
  require("./pause_fixture.js");
const { G } = require("./grant_ids.js");
const { CUE, PHASE } = L;

const reply = (id, words = "A reply.") => rq(id, "answered", words);

for (const view of ["Desk", "Drive"]) {
  test(`${view}: the page-level control pauses and resumes, says what stays, and stores the choice`, async () => {
    const h = await paired(undefined, view === "Drive" ? DRIVE : {});
    assert.equal(h.document.body.getAttribute("data-view"), view === "Drive" ? "drive" : null);
    assert.equal(h.$("listen-pause").hidden, false);
    assert.equal(control.page(h).textContent, "Pause listening");
    assert.equal(h.$("listen-pause-line").hidden, true);
    assert.equal(h.store[KEY], undefined, "loading wrote nothing");
    pauseNow(h);
    assert.equal(h.$("listen-pause-line").hidden, false);
    assert.equal(h.$("listen-pause-line").textContent, LINE);
    assert.equal(h.store[KEY], "on");
    assert.deepEqual(reachable(h), [control.page(h)]);
    control.page(h).click();
    assert.equal(control.page(h).textContent, "Pause listening");
    assert.equal(h.$("listen-pause-line").hidden, true);
    assert.equal(h.store[KEY], "off");
  });
}

test("Desk overlay: Pause listening beside End, the paused and opening words, one control per action", async () => {
  const h = await listening(await paired());
  assert.equal(h.$("page").inert, true);
  assert.deepEqual(reachable(h), [control.overlay(h)]);
  assert.equal(control.overlay(h).textContent, "Pause listening");
  assert.equal(control.drive(h), null);
  assert.match(h.$("conv-commands").textContent, /"Pause listening"/);
  const rec = h.rec();
  control.overlay(h).click();
  assert.equal(rec.aborts, 1);
  assert.equal(h.utt().text, CUE.PAUSED);
  assert.equal(control.overlay(h).textContent, "Resume listening");
  assert.equal(h.state(), "Speaking. The mic is closed. Listening will stay paused.");
  h.utt().fire("end");
  await settle();
  assert.equal(h.state(), "Listening is paused. Tap Resume to talk.");
  assert.equal(h.$("conv-state").getAttribute("data-phase"), PHASE.PAUSED);
  assert.equal(h.$("conv-end").hidden, false);
  assert.equal(h.$("conv-end").textContent, "End conversation");
  assert.equal(h.recs.length, 1);
  assert.deepEqual(reachable(h), [control.overlay(h)]);
  control.overlay(h).click();
  assert.equal(h.state(), "Opening the mic.");
  assert.equal(control.overlay(h).textContent, "Pause listening");
  await h.advance(L.LIMITS.GUARD_MS);
  assert.equal(h.state(), "Listening.");
  assert.equal(h.recs.length, 2);
  h.$("conv-end").click();
  await cueEnds(h);
  assert.equal(control.overlay(h), null, "hidden once ended");
  assert.deepEqual(reachable(h), []);
});

test("Drive overlay: Pause and Resume in the command row, PAUSED and OPENING, Stop and End reachable", async () => {
  const h = await listening(await paired(undefined, DRIVE), true);
  assert.equal(control.overlay(h), null);
  assert.deepEqual(reachable(h), [control.drive(h)]);
  assert.equal(control.drive(h).textContent, "Pause listening");
  assert.equal(control.drive(h).disabled, false);
  control.drive(h).click();
  assert.equal(control.drive(h).textContent, "Resume listening");
  h.utt().fire("end");
  await settle();
  assert.equal(h.$("drive-phase").textContent, "PAUSED");
  control.drive(h).click();
  assert.equal(h.$("drive-phase").textContent, "OPENING");
  assert.equal(control.drive(h).textContent, "Pause listening");
  control.drive(h).click();
  assert.equal(h.$("drive-phase").textContent, "PAUSED");
  control.drive(h).click();
  await h.advance(L.LIMITS.GUARD_MS);
  assert.equal(h.$("drive-phase").textContent, "LISTENING");
  // A reply read in a conversation: Stop it, Pause and End all reachable.
  h.rec().hear("check the logs");
  h.rec().hear("send it");
  await settle();
  await h.answer(PATH.TICKET, 200, { ticket: "t1" });
  await h.answer(PATH.SEND, 200, { request_id: "r1", state: "handed_off" });
  await cueEnds(h);
  control.drive(h).click();
  assert.equal(h.$("drive-phase").textContent, "WAITING");
  await h.answer(POLL, 200, snap({ requests: [{ ...rq("r1", "answered", "All good."), confirm: L.CONFIRM.VOICE }] }));
  const buttons = h.$("drive-commands").all((k) => k.tagName === "BUTTON");
  assert.ok(buttons.some((b) => b.textContent === L.PHRASES[L.EV.STOP_REPLY]));
  assert.deepEqual(reachable(h), [control.drive(h)]);
  assert.equal(control.drive(h).disabled, false);
  assert.equal(h.$("conv-end").hidden, false);
  assert.match(h.state(), / Listening will stay paused\.$/);
});

test("STARTING: the overlay control is there and enabled, and the grant parks", async () => {
  const h = await paired();
  h.$("conv-start").click();
  await settle();
  assert.equal(h.state(), "Starting. The mic is closed.");
  assert.equal(control.overlay(h).disabled, false);
  control.overlay(h).click();
  assert.equal(h.state(), "Starting. The mic is closed. Listening will stay paused.");
  await h.answer(PATH.STATE, 200, snap());
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.state(), "Listening is paused. Tap Resume to talk.");
  assert.equal(h.recs.length, 0);
});

// ---- Storage ---------------------------------------------------------------

test("a stored pause survives a reload; a stored resume does too", async () => {
  const on = await paired(undefined, { stored: { [KEY]: "on" } });
  assert.equal(control.page(on).textContent, "Resume listening");
  assert.equal(on.$("listen-pause-line").textContent, LINE);
  const off = await paired(undefined, { stored: { [KEY]: "off" } });
  assert.equal(control.page(off).textContent, "Pause listening");
});

test("a read that throws starts paused and says so", async () => {
  const h = page({ manualActivation: true });
  await settle();
  await h.advance(2000);
  h.storageThrows.get = true;
  await h.answer("/desk/api/activation", 200, { prior: "e.0" });
  await h.answer("/desk/api/activate", 200, { activation: "act1" });
  await h.answer(PATH.STATE, 200, snap());
  assert.equal(control.page(h).textContent, "Resume listening");
  assert.match(h.$("listen-pause-note").textContent, /could not be read/);
});

test("a write that throws keeps the choice in memory and says so, in the overlay too; an older off wins after a reload", async () => {
  const h = await paired(undefined, { stored: { [KEY]: "off" } });
  h.storageThrows.set = true;
  pauseNow(h);
  assert.equal(h.store[KEY], "off");
  assert.equal(h.$("listen-pause-note").hidden, false);
  assert.equal(h.$("listen-pause-note").textContent, UNSAVED);
  control.page(h).click();
  await listening(h);
  control.overlay(h).click();
  assert.equal(h.$("conv-pause-note").hidden, false);
  assert.equal(h.$("conv-pause-note").textContent, UNSAVED);
  const reloaded = await paired(undefined, { stored: { ...h.store } });
  assert.equal(control.page(reloaded).textContent, "Pause listening");
});

test("a write that throws over a stored off stays paused through a 401 and a new pairing: a fresh reply opens no listener", async () => {
  const h = await paired(undefined, { stored: { [KEY]: "off" } });
  h.storageThrows.set = true;
  pauseNow(h);
  await repaired(h);
  assert.equal(control.page(h).textContent, "Resume listening");
  last(h, POLL).answer(200, snap({ requests: [reply("fresh")] }));
  await settle();
  assert.equal(h.utt().text, "A reply.");
  h.utt().fire("start");
  assert.equal(h.recs.length, 0);
  assert.ok(stopIt(h), "the reply is read and can be stopped");
});

test("two tabs: the waiting tab reads the choice at its activation and writes nothing before", async () => {
  const shared = {};
  const first = await paired(undefined, { store: shared });
  const second = page({ store: shared, lockBusy: true });
  await settle();
  await second.advance(1000);
  assert.equal(second.$("listen-pause").hidden, true);
  pauseNow(first);
  assert.equal(shared[KEY], "on");
  control.page(first).click();
  pauseNow(first);
  assert.equal(shared[KEY], "on");
  await second.releaseLock();
  await second.answer(PATH.STATE, 200, snap());
  assert.equal(control.page(second).textContent, "Resume listening");
  assert.equal(shared[KEY], "on");
});

test("a retired page never writes the choice", async () => {
  const h = await paired(snap({ requests: [rq("other", "pending", undefined)] }));
  await h.answer(POLL, 412, { error: "stale page" });
  assert.equal(h.$("banner-retired").hidden, false);
  const before = { ...h.store };
  h.pause.set(true);
  assert.deepEqual(h.store, before);
  assert.equal(h.pause.on(), true);
});

// ---- Presses ---------------------------------------------------------------

test("a click with no press before it acts on each bound control while it shows what it shows", async () => {
  const h = await paired(undefined, DRIVE);
  control.page(h).click();
  assert.equal(h.pause.on(), true);
  control.page(h).click();
  assert.equal(h.pause.on(), false);
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 1, "the tile started");
  await h.answer(PATH.STATE, 200, snap());
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  control.drive(h).click();
  assert.equal(h.pause.on(), true);
  control.drive(h).click();
  assert.equal(h.pause.on(), false);
  const desk = await listening(await paired());
  control.overlay(desk).click();
  assert.equal(desk.pause.on(), true);
  const plain = await paired();
  plain.$("dictate").click();
  await plain.answer(PATH.TICKET, 200, { ticket: "t" });
  assert.equal(plain.recs.length, 1);
  plain.$("dictate").click();
  assert.equal(plain.rec().aborts, 1);
  // A rendered binding that no longer says what the control does: nothing, and a new render.
  control.page(plain).setAttribute("data-bound", "resume:0");
  control.page(plain).click();
  assert.equal(plain.pause.on(), false);
  assert.equal(control.page(plain).getAttribute("data-bound"), "pause:0");
  plain.$("conv-start").setAttribute("data-bound", "start:9");
  plain.$("conv-start").click();
  await settle();
  assert.equal(plain.pending(PATH.STATE).length, 0);
  plain.$("conv-start").click();
  await settle();
  assert.equal(plain.pending(PATH.STATE).length, 1);
});

test("Dictate's Stop: a press that went down on Stop cannot start a new Dictate when the control flipped", async () => {
  const h = await paired();
  h.$("dictate").click();
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  const dictation = h.rec();
  h.touch(h.$("dictate"), "pointerdown");
  dictation.end();
  assert.equal(h.$("dictate").textContent, "Dictate");
  h.touch(h.$("dictate"), "pointerup");
  h.touch(h.$("dictate"), "click");
  assert.equal(h.recs.length, 1, "no new dictation");
  // Keyboard: Enter goes down on Stop, the control flips before the click.
  h.$("dictate").click();
  assert.equal(h.recs.length, 2);
  h.$("dictate").dispatch("keydown", { key: "Enter" });
  h.rec().end();
  h.$("dictate").click();
  assert.equal(h.recs.length, 2);
  tap(h, h.$("dictate"));
  assert.equal(h.recs.length, 3, "a fresh tap still works");
});

for (const name of ["Dictate", "a tile", "Start conversation", "Resume"]) {
  test(`${name}: a press from before pause, resume, pause does nothing on release, pointer or key`, async () => {
    for (const how of ["pointer", "key"]) {
      const drive = name === "a tile";
      const h = await paired(undefined, drive ? DRIVE : {});
      if (name === "Resume") pauseNow(h);
      const node = () => ({ "Dictate": h.$("dictate"), "a tile": tile(h), "Start conversation": h.$("conv-start"),
        "Resume": control.page(h) })[name];
      const pressed = node();
      if (how === "pointer") h.touch(pressed, "pointerdown");
      else pressed.dispatch("keydown", { key: " " });
      const was = h.pause.on();
      h.pause.set(!was);
      h.pause.set(was);
      if (name !== "Resume") h.pause.set(true);
      const recs = h.recs.length, polls = h.all(PATH.STATE).length;
      if (how === "pointer") { h.touch(pressed, "pointerup"); h.touch(pressed, "click"); } else pressed.click();
      await settle();
      assert.equal(h.recs.length, recs, how);
      assert.equal(h.all(PATH.STATE).length, polls, how);
      assert.equal(h.pause.on(), true, how + ": the newer pause stands");
      assert.equal(h.all(PATH.TICKET).length, 0, how);
    }
  });
}
