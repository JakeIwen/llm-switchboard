// The muted indicator and the mute control's muted look (listen_pause.js,
// conversation_view.js) in every active conversation phase, and Drive's mute
// control keeping its element when its command row is rebuilt. Run by
// tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, rq, PATH, POLL, L, settle } = require("./page_harness.js");
const { DRIVE, control, tile, tap, listening, cueEnds, stopIt } = require("./pause_fixture.js");
const { PHASE } = L;

const WORDS = "MIC MUTED";
const mute = (h, drive) => (drive ? control.drive(h) : control.overlay(h));
const sees = (h) => ({ words: h.$("conv-muted").textContent, hidden: h.$("conv-muted").hidden,
  big: h.$("drive-phase").textContent, phase: h.$("conv-state").getAttribute("data-phase") });
const looksMuted = (btn) => btn.className.split(" ").includes("is-muted");

// Drives the page to a phase of an active conversation, mic not muted.
async function inPhase(phase, drive) {
  const h = await paired(undefined, drive ? DRIVE : {});
  if (phase === PHASE.STARTING) {
    (drive ? tile(h) : h.$("conv-start")).click();
    await settle();
    return h;
  }
  await listening(h, drive);
  if (phase === PHASE.LISTENING) return h;
  h.rec().hear("check the logs");
  h.rec().hear("send it");
  await settle();
  if (phase === PHASE.SENDING) return h;
  await h.answer(PATH.TICKET, 200, { ticket: "t1" });
  await h.answer(PATH.SEND, 200, { request_id: "r1", state: "handed_off" });
  await cueEnds(h);
  if (phase === PHASE.WAITING) return h;
  await h.answer(POLL, 200, snap({ requests: [{ ...rq("r1", "answered", "All good."), confirm: L.CONFIRM.VOICE }] }));
  return h;
}

for (const drive of [false, true]) {
  const view = drive ? "Drive" : "Desk";
  for (const phase of [PHASE.STARTING, PHASE.SENDING, PHASE.WAITING, PHASE.SPEAKING]) {
    test(`${view} ${phase}: a mute tap shows MIC MUTED in its own render, Unmute removes it`, async () => {
      const h = await inPhase(phase, drive);
      assert.equal(h.$("conv-state").getAttribute("data-phase"), phase);
      assert.equal(sees(h).hidden, true, "unmuted: no indicator");
      assert.equal(looksMuted(mute(h, drive)), false);
      mute(h, drive).click();
      const after = sees(h);
      assert.equal(after.hidden, false);
      assert.equal(after.words, WORDS);
      assert.equal(after.phase, phase, "the phase is unchanged");
      assert.notEqual(after.big, "MUTED");
      assert.equal(mute(h, drive).textContent, "Unmute the mic");
      assert.equal(looksMuted(mute(h, drive)), true);
      assert.equal(looksMuted(control.page(h)), true);
      mute(h, drive).click();
      assert.equal(sees(h).hidden, true);
      assert.equal(sees(h).words, "");
      assert.equal(mute(h, drive).textContent, "Mute the mic");
      assert.equal(looksMuted(mute(h, drive)), false);
    });
  }

  test(`${view} LISTENING: the tap parks, the big word says MUTED and there is no extra line`, async () => {
    const h = await inPhase(PHASE.LISTENING, drive);
    mute(h, drive).click();
    h.utt().fire("end");
    await settle();
    const parked = sees(h);
    assert.equal(parked.phase, PHASE.PAUSED);
    assert.equal(parked.hidden, true);
    assert.equal(parked.words, "");
    if (drive) assert.equal(parked.big, "MUTED");
    assert.equal(looksMuted(mute(h, drive)), true);
    mute(h, drive).click();
    assert.equal(sees(h).hidden, true);
  });

  test(`${view}: with the flag off no phase shows the indicator`, async () => {
    for (const phase of [PHASE.STARTING, PHASE.LISTENING, PHASE.SENDING, PHASE.WAITING, PHASE.SPEAKING]) {
      const h = await inPhase(phase, drive);
      assert.equal(sees(h).hidden, true, phase);
    }
  });

  test(`${view}: the indicator ends with the conversation`, async () => {
    const h = await inPhase(PHASE.WAITING, drive);
    mute(h, drive).click();
    h.$("conv-end").click();
    await cueEnds(h);
    assert.equal(sees(h).hidden, true);
  });
}

test("Drive: a press that straddles the reply arriving still latches the mute", async () => {
  const h = await inPhase(PHASE.WAITING, true);
  const before = control.drive(h);
  h.touch(before, "pointerdown");
  await h.answer(POLL, 200, snap({ requests: [{ ...rq("r1", "answered", "All good."), confirm: L.CONFIRM.VOICE }] }));
  assert.ok(h.$("drive-commands").all((k) => k.textContent === L.PHRASES[L.EV.STOP_REPLY]).length, "Stop it appeared");
  const now = control.drive(h);
  assert.equal(now, before, "the same element survived the command row's rebuild");
  h.touch(now, "pointerup");
  h.touch(now, "click");
  assert.equal(control.drive(h).textContent, "Unmute the mic");
  assert.equal(sees(h).words, WORDS);
});

test("Drive: a press that straddles the reply ending still latches the mute", async () => {
  const h = await inPhase(PHASE.SPEAKING, true);
  assert.ok(h.$("drive-commands").all((k) => k.textContent === L.PHRASES[L.EV.STOP_REPLY]).length);
  const before = control.drive(h);
  h.touch(before, "pointerdown");
  h.utt().fire("end");
  await settle();
  await h.advance(L.LIMITS.GUARD_MS);
  const now = control.drive(h);
  assert.equal(now, before);
  h.touch(now, "pointerup");
  h.touch(now, "click");
  assert.equal(control.drive(h).textContent, "Unmute the mic");
});

test("Drive: a press that straddles a draft change in LISTENING still latches the mute", async () => {
  const h = await inPhase(PHASE.LISTENING, true);
  const before = control.drive(h);
  h.touch(before, "pointerdown");
  h.rec().hear("check the logs");
  await settle();
  assert.equal(h.$("conv-draft").textContent, "check the logs");
  const now = control.drive(h);
  assert.equal(now, before);
  h.touch(now, "pointerup");
  h.touch(now, "click");
  assert.equal(control.drive(h).textContent, "Unmute the mic");
});

test("Drive: the mute control's element changes only with its own markup", async () => {
  const h = await inPhase(PHASE.LISTENING, true);
  const first = control.drive(h);
  h.rec().hear("check the logs");
  await settle();
  assert.equal(control.drive(h), first, "a draft change keeps it");
  tap(h, first);
  assert.notEqual(control.drive(h), first, "its own action changes it");
  assert.equal(control.drive(h).parentElement, h.$("conv-pause-control"));
  assert.equal(h.$("drive-commands").all((k) => k.getAttribute("data-pause-action") !== null).length, 0);
});

// ---- Phases the table above does not drive, and a retired page --------------

for (const drive of [false, true]) {
  const view = drive ? "Drive" : "Desk";

  test(`${view} READING (a cue inside a turn): a mute tap shows MIC MUTED`, async () => {
    const h = await listening(await paired(undefined, drive ? DRIVE : {}), drive);
    h.rec().hear("send it"); // nothing drafted: the "nothing to send" cue plays
    await settle();
    assert.equal(h.$("conv-state").getAttribute("data-phase"), PHASE.READING);
    assert.equal(sees(h).hidden, true);
    mute(h, drive).click();
    assert.equal(h.$("conv-state").getAttribute("data-phase"), PHASE.READING);
    assert.equal(sees(h).hidden, false);
    assert.equal(sees(h).words, WORDS);
    assert.notEqual(sees(h).big, "MUTED");
  });

  test(`${view} STOPPING (a stopped reply awaiting settlement): a mute tap shows MIC MUTED`, async () => {
    const h = await inPhase(PHASE.SPEAKING, drive);
    h.utt().fire("start");
    const stop = ["drive-commands", "conv-stop-control", "page-playback"].flatMap((id) =>
      h.$(id).all((k) => k.textContent === L.PHRASES[L.EV.STOP_REPLY]))[0];
    assert.ok(stop, "the conversation's own Stop it is offered");
    stop.click();
    assert.equal(h.$("conv-state").getAttribute("data-phase"), PHASE.STOPPING);
    assert.equal(sees(h).hidden, true);
    mute(h, drive).click();
    assert.equal(h.$("conv-state").getAttribute("data-phase"), PHASE.STOPPING);
    assert.equal(sees(h).hidden, false);
    assert.equal(sees(h).words, WORDS);
  });

  test(`${view}: a page retired (412) with a muted conversation open shows no indicator and no mute control`, async () => {
    const h = await inPhase(PHASE.WAITING, drive);
    mute(h, drive).click();
    assert.equal(sees(h).hidden, false);
    await h.answer(POLL, 412, { error: "stale page" }).catch(() => {});
    await h.answer(PATH.BEAT, 412, { error: "stale page" }).catch(() => {});
    assert.equal(h.$("banner-retired").hidden, false);
    assert.equal(sees(h).hidden, true);
    assert.equal(sees(h).words, "");
    assert.equal(control.overlay(h), null);
    assert.equal(control.drive(h), null);
  });
}
