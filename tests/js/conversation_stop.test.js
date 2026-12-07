"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, voiceRq, converse, voiceSend, settle, ended, L, PATH, POLL } = require("./page_harness.js");
const { EV, PHASE, LIMITS, REASON } = L;
const stop = (h) => h.$("conv-stop-control").firstChild;

async function replying(text = "Results are ready.", opts, release = true) {
  const h = await paired(undefined, opts);
  await converse(h);
  await voiceSend(h, "run the tests");
  if (release) h.rec().end();
  await h.answer(PATH.SEND, 200, { request_id: "reply", state: "handed_off" });
  assert.equal(h.utt().text, "Sent.");
  h.utt().fire("start");
  assert.equal(h.recs.length, 1);
  h.utt().fire("end");
  await h.answer(POLL, 200, snap({ requests: [voiceRq("reply", "answered", text)] }));
  assert.equal(h.utt().text, text);
  assert.equal(h.recs.length, 1, "queue submission alone must not open the listener");
  return h;
}

test("only the live reply id and serial take STOP_REPLY, and only during speaking", () => {
  const c = { ...L.initial(), phase: PHASE.SPEAKING, serial: 4 };
  const ev = { type: EV.STOP_REPLY, now: 10, serial: 4, id: 8, liveReplyId: 8 };
  for (const phase of Object.values(PHASE).filter((p) => p !== PHASE.SPEAKING)) {
    const state = { ...c, phase };
    assert.equal(L.reduce(state, ev).c, state);
  }
  for (const old of [{ serial: 3 }, { id: 9 }, { liveReplyId: null }]) assert.equal(L.reduce(c, { ...ev, ...old }).c, c);
  const r = L.reduce(c, ev);
  assert.equal(r.c.phase, PHASE.STOPPING);
  assert.deepEqual(r.c.settlement, { id: 8, due: 10 + LIMITS.STOP_SETTLE_MS });
  assert.equal(L.reduce(r.c, { type: EV.STOP_TERMINAL, now: 11, id: 9, settled: true }).c.phase, PHASE.STOPPING);
});

for (const terminal of ["end", "interrupted", "canceled"]) {
  test(`${terminal} settles only the stopped conversation reply before the longer guard`, async () => {
    const h = await replying("A ".repeat(40));
    h.cancelTiming = "never";
    const u = h.utt();
    u.fire("start");
    const rec = h.rec();
    assert.equal(h.state(), `Reading the reply. Say or tap '${L.PHRASES[EV.STOP_REPLY]}'.`);
    rec.hear("Please STOP IT! now", false);
    assert.equal(rec.aborts, 1);
    assert.equal(h.state(), "Stopping.");
    assert.equal(h.$("conv-stop-control").hidden, true);
    rec.hear("send it");
    assert.equal(h.all(PATH.SEND).length, 1);
    const other = h.said[0];
    other.fire("end");
    assert.equal(h.state(), "Stopping.");
    u.fire(terminal === "end" ? "end" : "error", { error: terminal });
    assert.notEqual(h.state(), "Listening.");
    rec.end();
    await h.advance(LIMITS.STOP_GUARD_MS - 1);
    assert.equal(h.recs.length, 2);
    await h.advance(1);
    assert.equal(h.state(), "Listening.");
    assert.equal(h.recs.length, 3);
    h.$("conv-end").click();
    assert.match(h.utt().text, /Conversation ended: End was tapped/);
  });
}

test("a synchronous browser error during cancel observes a fully installed settlement", async () => {
  const h = await replying();
  h.cancelTiming = "sync";
  h.onRecAbort = (rec) => rec.end();
  h.utt().fire("start");
  stop(h).click();
  assert.match(h.state(), /Reply finished/);
  await h.advance(LIMITS.STOP_GUARD_MS);
  assert.equal(h.state(), "Listening.");
});

for (const event of ["outside error", "no terminal", "terminal at deadline"]) {
  test(`${event} fails the cut with no mic restart`, async () => {
    const h = await replying(), u = h.utt();
    h.cancelTiming = "never";
    stop(h).click();
    if (event === "no terminal") await h.advance(LIMITS.STOP_SETTLE_MS);
    else if (event === "outside error") u.fire("error", { error: "synthesis-failed" });
    else { h.jump(LIMITS.STOP_SETTLE_MS); u.fire("end"); }
    assert.equal(h.state(), ended(REASON.SPEECH));
    assert.equal(h.recs.length, 1);
    assert.doesNotMatch(h.utt().text, /Conversation ended/);
  });
}

test("normal reply end waits for the stop mic, drops late matches, and resumes only after release", async () => {
  const h = await replying(), u = h.utt();
  u.fire("start");
  const rec = h.rec(), stale = stop(h);
  u.fire("end");
  assert.equal(rec.aborts, 1);
  const cancels = h.synth.cancels;
  rec.hear("stop it", false);
  stale.click();
  assert.equal(h.synth.cancels, cancels);
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.recs.length, 2);
  rec.end();
  assert.equal(h.recs.length, 3);
  assert.equal(h.state(), "Waiting for the mic.");
  await settle();
  assert.equal(h.state(), "Listening.");
});

test("release timeout refuses fresh Start and Dictate until the exact mic ends", async () => {
  const h = await replying();
  h.utt().fire("start");
  const rec = h.rec();
  h.rec().hear("stop it");
  await settle();
  await h.advance(LIMITS.STOP_RELEASE_MS);
  assert.equal(h.state(), ended(REASON.REC_HUNG));
  assert.equal(h.store["desk.stopit"], "off");
  h.$("conv-end").click();
  assert.equal(h.$("dictate").disabled, true);
  assert.equal(h.$("conv-start").disabled, true);
  assert.match(h.$("stop-listener-warning").textContent, /Reload the page/);
  h.$("dictate").click();
  h.$("conv-start").click();
  assert.equal(h.recs.length, 2);
  rec.end();
  assert.match(h.$("stop-listener-warning").textContent, /mic has closed.*Settings/);
  assert.doesNotMatch(h.$("stop-listener-warning").textContent, /Reload/i);
  assert.equal(h.recs.length, 2);
  assert.equal(h.$("dictate").disabled, false);
  assert.equal(h.$("conv-start").disabled, false);
});

test("a thrown listener start does not acquire the mic or force a timeout", async () => {
  const h = await replying();
  h.recStartFailure = new Error("could not start");
  h.utt().fire("start");
  h.recStartFailure = null;
  h.utt().fire("end");
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.state(), "Listening.");
  assert.equal(h.rec().aborts, 0);
});

test("a late standalone stop it is not dictated, but a longer final result is ordinary text", async () => {
  const h = await paired();
  await converse(h);
  const rec = h.rec();
  rec.hear("keep this");
  rec.hear("STOP IT!");
  assert.equal(h.$("conv-draft").textContent, "keep this");
  assert.equal(h.pending(PATH.TICKET).length, 0);
  rec.hear("can you stop it from repeating");
  rec.hear("send it");
  await settle();
  await h.answer(PATH.TICKET, 200, { ticket: "unique" });
  assert.equal(h.pending(PATH.SEND)[0].body.text, "keep this can you stop it from repeating");
  assert.equal(h.all(PATH.TICKET).length, 1);
  assert.equal(h.all(PATH.SEND).length, 1);
});

test("a duplicate terminal after the next mic opens still trips acoustic echo protection", async () => {
  const h = await replying();
  const u = h.utt();
  h.cancelTiming = "never";
  stop(h).click();
  u.fire("end");
  await h.advance(LIMITS.STOP_GUARD_MS);
  assert.equal(h.state(), "Listening.");
  u.fire("error", { error: "canceled" });
  assert.equal(h.state(), ended(REASON.ECHO));
});

for (const [why, end] of [[REASON.END_TAPPED, (h) => h.$("conv-end").click()],
  [REASON.CALL_FAILED, (h) => h.answer(POLL, 503, { error: "bad status" })],
  [REASON.WAKE, (h) => h.sentinels[0].release()],
  [REASON.HIDDEN, (h) => { h.document.visibilityState = "hidden"; return h.fire("visibilitychange"); }]]) {
  test(`${why} fences a stop settlement before its terminal event`, async () => {
    const h = await replying(), u = h.utt();
    h.cancelTiming = "never";
    stop(h).click();
    await end(h);
    assert.match(h.state(), new RegExp(`^Conversation ended: ${why}`));
    u.fire("end");
    await h.advance(LIMITS.STOP_GUARD_MS);
    assert.equal(h.recs.length, 1);
  });
}


test("a duplicate settling terminal shifts the acoustic guard but does not open the mic twice", async () => {
  const h = await replying(), u = h.utt();
  h.cancelTiming = "never";
  stop(h).click();
  u.fire("end");
  await h.advance(LIMITS.STOP_GUARD_MS - 100);
  u.fire("error", { error: "canceled" });
  await h.advance(100);
  assert.equal(h.recs.length, 1);
  await h.advance(LIMITS.GUARD_MS - 100);
  assert.equal(h.state(), "Listening.");
  assert.equal(h.recs.length, 2);
  await h.advance(LIMITS.STOP_GUARD_MS);
  assert.equal(h.recs.length, 2);
});

for (const release of ["never until after the timeout", "late before the callback"]) {
  test(`normal reply end fails closed when a release arrives ${release}`, async () => {
    const h = await replying();
    const u = h.utt();
    u.fire("start");
    const rec = h.rec();
    u.fire("end");
    assert.equal(rec.aborts, 1);
    if (release === "late before the callback") {
      h.jump(LIMITS.STOP_RELEASE_MS + 1);
      rec.end();
    } else {
      await h.advance(LIMITS.STOP_RELEASE_MS);
    }
    assert.equal(h.state(), ended(REASON.REC_HUNG));
    assert.equal(h.store["desk.stopit"], "off");
    assert.match(h.$("stop-listener-warning").textContent,
      release === "late before the callback" ? /mic has closed/ : /The mic did not close/);
    h.$("conv-end").click();
    if (release === "never until after the timeout") {
      assert.equal(h.$("dictate").disabled, true);
      assert.equal(h.$("conv-start").disabled, true);
      h.$("dictate").click();
      h.$("conv-start").click();
      assert.equal(h.recs.length, 2);
      rec.end();
    }
    assert.equal(h.recs.length, 2);
    assert.equal(h.$("dictate").disabled, false);
    assert.equal(h.$("conv-start").disabled, false);
  });
}

test("stale stop-only interim and final results cannot reach the next voice send", async () => {
  const h = await replying();
  h.cancelTiming = "sync";
  h.utt().fire("start");
  const stale = h.rec();
  stale.hear("stop it", false);
  stale.hear("add foreign content", false);
  stale.hear("send it", true);
  stale.end();
  await h.advance(LIMITS.STOP_GUARD_MS);
  const dictation = h.rec();
  dictation.hear("dictated words only");
  stale.hear("append stale final", true);
  stale.hear("append stale interim", false);
  assert.equal(h.$("conv-draft").textContent, "dictated words only");
  assert.equal(h.$("conv-interim").textContent, "");
  assert.equal(h.all(PATH.TICKET).length, 1);
  assert.equal(h.all(PATH.SEND).length, 1);
  dictation.hear("send it");
  await settle();
  const ticket = await h.answer(PATH.TICKET, 200, { ticket: "next" });
  assert.deepEqual(ticket.body, { host: "pi", session_id: "s1", generation: 3, epoch: "e1" });
  assert.equal(h.all(PATH.TICKET).length, 2);
  assert.equal(h.all(PATH.SEND).length, 2);
  assert.deepEqual(h.pending(PATH.SEND)[0].body, { ticket: "next", text: "dictated words only", confirm: "voice",
    grant: require("./grant_ids.js").G.g1 });
});

test("read-back and closing cues do not attach a stop-only recognizer even on speech start", async () => {
  const h = await paired();
  await converse(h);
  h.rec().hear("private draft");
  h.rec().hear("read it back");
  assert.equal(h.utt().text, "private draft");
  h.utt().fire("start");
  assert.equal(h.recs.length, 1);
  assert.equal(stop(h), null);
  h.utt().fire("end");
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.recs.length, 2);
  h.$("conv-end").click();
  assert.match(h.utt().text, /Conversation ended/);
  h.utt().fire("start");
  assert.equal(h.recs.length, 2);
  assert.equal(stop(h), null);
});

test("settling a long reply does not erase the separate uncertainty of another tracked utterance", async () => {
  const { harness, listening, sent, snap: controllerSnap, rq, flush, DEST } = require("./controller_harness.js");
  const h = await listening(harness());
  await sent(h, "r1");
  const words = "Reply ".repeat(80);
  h.ctl.snapshot(controllerSnap({ requests: [rq("r1", "answered", words)] }));
  await h.finish();
  const u = h.utt();
  const other = new h.Utterance("Unsettled separate sound.");
  // An additional tracker entry stands for an utterance with independent
  // acoustic evidence. Neither its identity nor its deadline is the reply's.
  h.ctl.track(other);
  const v = h.view();
  h.ctl.stopReply(v.serial, v.stopReplyId);
  assert.equal(h.phase(), PHASE.STOPPING);
  u.fire("error", { error: "interrupted" });
  await flush();
  await h.advance(LIMITS.STOP_GUARD_MS);
  assert.equal(h.recs.length, 1);
  assert.equal(h.ctl.soundClear(), false);
  assert.equal(h.ctl.start(DEST), false);
  const otherDue = L.estimateMs(other.text) * L.SPEECH_DEADLINE_FACTOR;
  await h.advance(otherDue - LIMITS.STOP_GUARD_MS - 1);
  assert.equal(h.recs.length, 1);
  await h.advance(1);
  assert.equal(h.phase(), PHASE.LISTENING);
  assert.equal(h.recs.length, 2);
  assert.equal(h.ctl.soundClear(), true);
});

for (const control of ["dictate", "conv-start"]) {
  test(`the settled cut still fences ${control} through a silent end and Close`, async () => {
    const h = await replying();
    h.cancelTiming = "sync";
    h.onRecAbort = (rec) => rec.end();
    h.utt().fire("start");
    stop(h).click();
    await h.answer(POLL, 503, { error: "bad status" });
    assert.equal(h.state(), ended(REASON.CALL_FAILED + ": HTTP 503"));
    h.$("conv-end").click();
    await h.advance(1000); // the state poll retries after the 503
    await h.answer(POLL, 200, snap());
    assert.equal(h.$(control).disabled, true);
    await h.advance(LIMITS.STOP_GUARD_MS - 1000 - 1);
    assert.equal(h.$(control).disabled, true);
    await h.advance(1);
    assert.equal(h.$(control).disabled, false);
    h.$(control).click();
    await settle();
    if (control === "dictate") assert.equal(h.recs.length, 3);
    else assert.notEqual(h.$("conv-overlay").hidden, true);
  });
}

for (const code of ["audio-capture", "service-not-allowed", "not-allowed"]) {
  for (const event of ["end", "error"]) {
    test(`${code} preserves evidence for the reply's suspect ${event}`, async () => {
      const h = await replying("Words ".repeat(40)), u = h.utt();
      u.fire("start");
      const rec = h.rec();
      rec.error(code);
      rec.hear("stop it", false);
      rec.end();
      u.fire(event, { error: "synthesis-failed" });
      assert.equal(h.state(), ended(REASON.SPEECH));
      assert.match(h.$("conv-stop-listener-warning").textContent, /cut short/);
      await h.advance(LIMITS.GUARD_MS);
      assert.equal(h.recs.length, 2);
    });
  }
  test(`${code} does not fault a reply whose end arrives after normal playback`, async () => {
    const h = await replying("Words ".repeat(6)), u = h.utt();
    u.fire("start");
    const rec = h.rec();
    rec.error(code);
    rec.end();
    await h.advance(L.estimateMs(u.text));
    u.fire("end");
    await h.advance(LIMITS.GUARD_MS - 1);
    assert.equal(h.recs.length, 2);
    await h.advance(1);
    assert.equal(h.state(), "Listening.");
    assert.equal(h.recs.length, 3);
    const warning = h.$("conv-stop-listener-warning");
    if (code === "not-allowed") assert.match(warning.textContent, /permission was denied/);
    else assert.equal(warning.hidden, true);
  });
}

test("the reply listener waits for the sending recognizer's end", async () => {
  const h = await replying(undefined, undefined, false);
  const mic = h.rec();
  h.utt().fire("start");
  assert.equal(mic.aborts, 1);
  assert.equal(h.recs.length, 1);
  assert.equal(h.state(), `Reading the reply. Tap '${L.PHRASES[EV.STOP_REPLY]}' to interrupt.`);
  mic.end();
  assert.equal(h.recs.length, 2);
  assert.equal(h.state(), `Reading the reply. Say or tap '${L.PHRASES[EV.STOP_REPLY]}'.`);
});

test("a conversation starts dictating even when an earlier Dictate never ends", async () => {
  const h = await paired();
  h.$("dictate").click();
  const dictate = h.rec();
  h.$("dictate").click();
  await converse(h);
  assert.equal(dictate.aborts, 1);
  assert.equal(h.recs.length, 2);
  assert.equal(h.state(), "Listening.");
  assert.equal(dictate.onresult, null);
  assert.equal(h.$("conv-draft").textContent, "");
});
