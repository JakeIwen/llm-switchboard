// Pausing listening on the tablet page (listen_pause.js, through the real page
// in the page harness): every mic the page could open stays closed while
// paused, a tap ends the pause only once its action commits, and the replies,
// Drive's reading and the conversation's ends go on as before.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, repaired, snap, rq, voiceRq, playFor, PATH, POLL, L, REASON, ended, settle } = require("./page_harness.js");
const { G } = require("./grant_ids.js");
const { KEY, DRIVE, control, tile, stopIt, pauseNow, pairedPaused, listening, keepBeating, cueEnds } =
  require("./pause_fixture.js");
const { CUE, LIMITS } = L;

const reply = (id, words = "A reply.") => rq(id, "answered", words);
const after = (h, requests) => h.answer(POLL, 200, snap({ requests }));
const noSends = (h) => { assert.equal(h.all(PATH.SEND).length, 0); };

test("pausing during Dictate: late interim, final and end change no draft, start nothing, ask no ticket", async () => {
  const h = await paired();
  h.$("draft").value = "kept";
  h.$("dictate").click();
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  const dictation = h.rec();
  dictation.hear("half a", false);
  assert.equal(h.$("interim").textContent, "half a");
  pauseNow(h);
  assert.equal(dictation.aborts, 1);
  assert.equal(h.$("interim").textContent, "");
  assert.equal(h.$("dictate").textContent, "Dictate");
  // Its handlers were revoked before the abort: nothing it hears can land.
  assert.equal(dictation.onresult, null);
  dictation.end();
  await h.advance(LIMITS.GUARD_MS + LIMITS.STOP_RESTART_MS);
  assert.equal(h.$("draft").value, "kept");
  assert.equal(h.recs.length, 1);
  assert.equal(h.all(PATH.TICKET).length, 1);
  noSends(h);
});

test("callbacks that run synchronously inside a tapped pause already see it", async () => {
  const h = await listening(await paired());
  h.rec().hear("hello");
  h.onRecAbort = (rec) => rec.end();
  const speak = h.synth.speak.bind(h.synth);
  h.synth.speak = (u) => { speak(u); u.fire("start"); u.fire("end"); };
  control.overlay(h).click();
  await settle();
  await h.advance(LIMITS.GUARD_MS * 4);
  assert.equal(h.state(), "Listening is paused. Tap Resume to talk.");
  assert.equal(h.recs.length, 1);
  assert.equal(h.counts().starts, 1);
  assert.equal(h.$("conv-draft").textContent, "hello");
  assert.equal(h.all(PATH.TICKET).length, 0);
});

test("no recognizer of any kind starts while paused: a conversation's reply, Play, Drive's reading, a listener restart", async () => {
  // A conversation's reply: paused while waiting, the reply is still read, then it parks.
  const conv = await listening(await paired());
  conv.rec().hear("check the logs");
  conv.rec().hear("send it");
  await settle();
  await conv.answer(PATH.TICKET, 200, { ticket: "t1" });
  await conv.answer(PATH.SEND, 200, { request_id: "r1", state: "handed_off" });
  await cueEnds(conv);
  control.overlay(conv).click();
  await conv.answer(POLL, 200, snap({ requests: [voiceRq("r1", "answered", "All good.")] }));
  assert.match(conv.utt().text, /All good\./);
  conv.utt().fire("start");
  const recs = conv.recs.length;
  conv.utt().fire("end");
  await conv.advance(LIMITS.GUARD_MS * 4);
  assert.equal(conv.recs.length, recs, "no stop-only or drafting recognizer");
  assert.equal(conv.state(), "Listening is paused. Tap Resume to talk.");

  // Play on Desk.
  const play = await pairedPaused(snap({ requests: [reply("r")] }));
  playFor(play, "r").click();
  play.utt().fire("start");
  assert.ok(stopIt(play));
  assert.equal(play.recs.length, 0);

  // Drive's automatic reading.
  const drive = await pairedPaused(undefined, DRIVE);
  await after(drive, [reply("r")]);
  await drive.advance(0);
  drive.utt().fire("start");
  assert.equal(drive.recs.length, 0);

  // A listener session that ended by itself: its restart never comes.
  const restart = await paired();
  await after(restart, [reply("r", "Words ".repeat(20))]);
  restart.utt().fire("start");
  restart.rec().end();
  pauseNow(restart);
  await restart.advance(LIMITS.STOP_RESTART_MS * 3);
  assert.equal(restart.recs.length, 1);
});

for (const early of [true, false]) {
  test(`pausing mid-reply aborts the stop-only recognizer and the reply plays on; ${early ? "an early end is still" : "an ordinary end is not"} classified`, async () => {
    const h = await paired(), r = reply("r", "Words ".repeat(12));
    await after(h, [r]);
    const u = h.utt();
    u.fire("start");
    const rec = h.rec();
    pauseNow(h);
    assert.equal(rec.aborts, 1);
    assert.equal(h.synth.speaking, true, "the reply keeps playing");
    assert.ok(stopIt(h), "Stop it still stops it");
    if (early) u.fire("end");
    await h.advance(1000);
    rec.end();
    await h.advance(LIMITS.STOP_RESTART_MS + 1000);
    if (!early) u.fire("end");
    await h.advance(LIMITS.STOP_RESTART_MS);
    assert.equal(h.recs.length, 1);
    const line = h.$("stop-listener-warning");
    if (early) assert.match(line.textContent, /cut short/);
    else assert.equal(line.hidden, true);
  });
}

test("a reply attached when Pause is tapped never gets its listener back; one started under the pause can, after a resume", async () => {
  // Attached before the pause: it gave up for this reply, resume or not.
  const first = await paired(), r1 = reply("r1", "Words ".repeat(12));
  await after(first, [r1]);
  first.utt().fire("start");
  pauseNow(first);
  control.page(first).click();
  await first.advance(LIMITS.STOP_RESTART_MS * 3);
  first.rec().end();
  await first.advance(LIMITS.STOP_RESTART_MS * 3);
  assert.equal(first.recs.length, 1, "no stop-only recognizer for the reply being read");

  // Started under the pause: no listener while it is on; the Dictate
  // recognizer's delayed end after the pause was ended releases the mic, and
  // the usual start conditions then hold mid-playback.
  const h = await paired();
  h.$("dictate").click();
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  const dictation = h.rec();
  pauseNow(h);
  await after(h, [reply("r2", "Words ".repeat(12))]);
  h.utt().fire("start");
  assert.equal(h.recs.length, 1, "no listener while paused");
  control.page(h).click();
  assert.equal(h.pause.on(), false);
  assert.equal(h.recs.length, 1, "ending the pause alone starts none");
  dictation.end();
  await settle();
  assert.equal(h.recs.length, 2, "the release of the mic starts one mid-playback");
});

// ---- Commit points -------------------------------------------------------

test("Start refused after its preliminary blocker passed leaves the pause on", async () => {
  const h = await pairedPaused(undefined, { patchConversation: (c) => { c.start = () => false; } });
  h.$("conv-start").click();
  await settle();
  assert.equal(h.pause.on(), true);
  assert.equal(h.store[KEY], "on");
});

for (const failure of ["construction", "start"]) {
  test(`Dictate whose recognizer's ${failure} throws leaves the pause on`, async () => {
    const h = await pairedPaused();
    if (failure === "construction") h.recCtorFailure = new Error("no");
    else h.recStartFailure = new Error("no");
    h.$("dictate").click();
    await settle();
    assert.equal(h.pause.on(), true);
    assert.equal(h.$("dictate").textContent, "Dictate");
    assert.match(h.$("compose-note").textContent, /could not start/);
    h.recCtorFailure = h.recStartFailure = null;
    h.$("dictate").click();
    assert.equal(h.pause.on(), false, "a Dictate that starts ends the pause");
    assert.equal(h.store[KEY], "off");
  });
}

test("Start ends the pause once accepted: a refused grant afterwards keeps it cleared", async () => {
  const h = await pairedPaused();
  h.$("conv-start").click();
  assert.equal(h.pause.on(), false);
  assert.equal(control.overlay(h).textContent, "Pause listening");
  await h.answer(PATH.STATE, 200, snap());
  await h.answer(PATH.GRANT, 409, { error: "another page holds the conversation" });
  assert.match(h.state(), /^Conversation ended/);
  assert.equal(h.pause.on(), false);
});

test("a late Start never clears a newer pause: paused again while starting, the grant parks", async () => {
  const h = await pairedPaused(undefined, DRIVE);
  tile(h).click();
  await settle();
  assert.equal(h.pause.on(), false);
  control.drive(h).click();
  assert.equal(h.pause.on(), true);
  await h.answer(PATH.STATE, 200, snap());
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.$("drive-phase").textContent, "PAUSED");
  assert.equal(h.recs.length, 0);
  assert.equal(h.pause.on(), true);
});

// ---- Drive and the conversation's ends ---------------------------------

test("Resume listening leaves a Drive reading pause and an open overlay alone", async () => {
  const h = await paired(undefined, DRIVE);
  h.cancelTiming = "never";
  await after(h, [reply("r")]);
  h.speakFailure = null;
  await h.advance(0);
  h.utt().fire("error", { error: L.SPEECH_ERROR.NOT_ALLOWED });
  await settle();
  assert.equal(h.$("drive-reading-paused").hidden, false);
  pauseNow(h);
  control.page(h).click();
  await h.advance(0);
  assert.equal(h.$("drive-reading-paused").hidden, false);
  assert.equal(h.said.length, 1, "the reading pause holds");

  const o = await listening(await paired(undefined, DRIVE), true);
  await o.answer(POLL, 503, { error: "unavailable" });
  assert.match(o.state(), /^Conversation ended/);
  pauseNow(o);
  control.page(o).click();
  await o.advance(5000);
  assert.equal(o.$("conv-overlay").hidden, false);
});

test("Resume schedules Drive's automatic pass: a reply queued while the listener let go is read", async () => {
  const h = await paired(undefined, DRIVE);
  await after(h, [reply("a", "Words ".repeat(12))]);
  await h.advance(0);
  h.utt().fire("start");
  const rec = h.rec();
  pauseNow(h);
  await after(h, [reply("a", "Words ".repeat(12)), reply("b", "Second.")]);
  h.utt().fire("end");
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.said.length, 1, "the listener has not let go yet");
  rec.end();
  control.page(h).click();
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.utt().text, "label s1: Second.");
});

test("the pause limit ends a Drive conversation silently with the tone once, keeps the overlay, and the pause stays", async () => {
  const h = await listening(await paired(undefined, DRIVE), true);
  control.drive(h).click();
  await cueEnds(h);
  assert.equal(h.$("drive-phase").textContent, "PAUSED");
  await keepBeating(h, LIMITS.PAUSE_MS);
  assert.equal(h.state(), ended(REASON.PAUSED));
  assert.equal(h.contexts[0].notes.length, 2, "the tone, once");
  await h.advance(5000);
  assert.equal(h.$("conv-overlay").hidden, false);
  assert.equal(h.pause.on(), true);
  h.$("conv-end").click();
  assert.equal(h.$("conv-overlay").hidden, true);
  assert.equal(control.page(h).textContent, "Resume listening");
  await h.advance(LIMITS.GUARD_MS);
  await after(h, [reply("later")]);
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: A reply.");
  h.utt().fire("start");
  assert.equal(h.recs.length, 1, "only the conversation's own recognizer ever ran");
  assert.equal(h.contexts[0].notes.length, 2);
});

test("a 401 while paused: the conversation ends, the pause stays across the new pairing", async () => {
  const h = await listening(await paired());
  control.overlay(h).click();
  await cueEnds(h);
  await h.answer(POLL, 401, { error: "unauthorized" });
  assert.equal(h.state(), ended(REASON.UNPAIRED));
  await h.advance(2000);
  await h.answer(PATH.STATE, 200, snap());
  assert.equal(h.pause.on(), true);
  assert.equal(control.page(h).textContent, "Resume listening");
});

test("a 412 while paused retires the page with the pause on and nothing written", async () => {
  const h = await listening(await paired());
  control.overlay(h).click();
  await cueEnds(h);
  const stored = h.store[KEY];
  await h.answer(POLL, 412, { error: "stale page" });
  assert.match(h.state(), /^Conversation ended/);
  assert.equal(h.pause.on(), true);
  h.pause.set(false);
  assert.equal(h.store[KEY], stored);
  assert.equal(h.recs.length, 1);
});
