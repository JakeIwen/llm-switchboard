"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, target, rq, voiceRq, voiceSend, settle, PATH, POLL, L, repaired } = require("./page_harness.js");
const { G } = require("./grant_ids.js");
const DRIVE = { hash: "#drive" };
const stop = (h) => h.$("page-playback").firstChild;
const tile = (h, id = "s1") => h.$("drive-grid").querySelectorAll("[data-binding]")
  .find((t) => t.getAttribute("data-session") === id);
const reply = (id, words, over) => ({ ...rq(id, "answered", words), ...over });
const after = (h, requests, targets) => h.answer(POLL, 200, snap({ requests, ...(targets ? { targets } : {}) }));
const guard = (h) => h.advance(L.LIMITS.GUARD_MS);

async function start(h, state) {
  tile(h).click();
  await settle();
  await h.answer(PATH.STATE, 200, state || snap());
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.state(), "Listening.");
}

test("Drive skips a missing target without losing the key and reads arrivals in snapshot order across hosts", async () => {
  const a = reply("same", "First eligible.", { host: "mac", session_id: "mac-session" });
  const b = reply("same", "Next eligible.");
  const missing = reply("missing", "Deferred.", { session_id: "late" });
  const ts = [target("s1"), target("mac-session", { host: "mac" })];
  const h = await paired(snap({ targets: ts }), DRIVE);
  await after(h, [missing, a, b], ts);
  assert.equal(h.said.length, 0, "poll reconciliation must not speak");
  await h.advance(0);
  assert.equal(h.utt().text, "label mac-session: First eligible.");
  h.utt().fire("end");
  await guard(h);
  assert.equal(h.utt().text, "label s1: Next eligible.");
  h.utt().fire("end");
  await guard(h);
  await after(h, [missing, a, b], ts.concat(target("late")));
  await h.advance(0);
  assert.equal(h.utt().text, "label late: Deferred.");
});

test("Desk backlog stays for a tap, and stopping a Drive reply leaves the existing backlog unheard", async () => {
  const desk = reply("desk", "Desk backlog.", { session_id: "s2" });
  const ts = [target("s1"), target("s2")];
  const h = await paired(snap({ targets: ts }));
  h.target("s1").click();
  await after(h, [desk], ts);
  h.$("drive-toggle").click();
  await h.advance(0);
  assert.equal(h.said.length, 0);
  assert.match(tile(h, "s2").textContent, /Reply waiting/);
  const a = reply("a", "A."), b = reply("b", "B.");
  await after(h, [desk, a, b], ts);
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: A.");
  stop(h).click();
  await h.advance(9000);
  assert.equal(h.said.length, 1);
  assert.match(tile(h).textContent, /Reply waiting/);
  const c = reply("c", "C.");
  await after(h, [desk, a, b, c], ts);
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: C.");
  h.utt().fire("end");
  await guard(h);
  tile(h).click();
  assert.equal(h.utt().text, "label s1: B.");
});

for (const manualClose of [true, false]) {
  test(`${manualClose ? "manual" : "automatic"} Close releases a waiting reply, not before`, async () => {
    const ts = [target("s1"), target("s2")], state = snap({ targets: ts });
    const h = await paired(state, DRIVE);
    await start(h, state);
    const r = reply("r", "Unread.", { session_id: "s2" });
    await after(h, [r], ts);
    await h.advance(0);
    assert.equal(h.said.length, 0);
    h.$("conv-end").click();
    if (h.synth.speaking) h.utt().fire("end");
    await guard(h);
    assert.equal(h.said.length, 1);
    if (manualClose) h.$("conv-end").click();
    await h.advance(manualClose ? 0 : 4000);
    assert.equal(h.$("conv-overlay").hidden, true);
    assert.equal(h.utt().text, "label s2: Unread.");
    h.utt().fire("end");
    await guard(h);
    await after(h, [r, reply("next", "Next.", { session_id: "s2" })], ts);
    await h.advance(0);
    assert.equal(h.utt().text, "label s2: Next.");
  });
}

test("the auto pass rechecks visibility and each pass waits for the outgoing listener's release", async () => {
  const h = await paired(undefined, DRIVE), a = reply("a", "A."), b = reply("b", "B.");
  h.document.visibilityState = "hidden";
  await after(h, [a, b]);
  await h.advance(0);
  assert.equal(h.said.length, 0);
  h.document.visibilityState = "visible";
  await h.fire("visibilitychange");
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: A.");
  h.utt().fire("start");
  h.utt().fire("end");
  await guard(h);
  assert.equal(h.said.length, 1);
  h.rec().end();
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: B.");
});

test("a late stop mic release wakes queued Drive playback without restarting the listener", async () => {
  const h = await paired(undefined, DRIVE), a = reply("a", "A."), b = reply("b", "B.");
  await after(h, [a, b]);
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: A.");
  h.utt().fire("start");
  const rec = h.rec();
  h.utt().fire("end");
  await h.advance(L.LIMITS.STOP_RELEASE_MS);
  assert.equal(h.said.length, 1);
  assert.match(h.$("stop-listener-warning").textContent, /The mic did not close/);
  rec.end();
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: B.");
  h.utt().fire("start");
  assert.equal(h.recs.length, 1);
});

for (const mode of ["throw", "event"]) {
  test(`not-allowed ${mode}: pause before unclaiming the head, then retry it on Allow reading`, async () => {
    const h = await paired(undefined, DRIVE), a = reply("a", "A."), b = reply("b", "B.");
    if (mode === "throw") h.speakFailure = { name: "NotAllowedError" };
    await after(h, [a, b]);
    await h.advance(0);
    if (mode === "event") h.utt().fire("error", { error: "not-allowed" });
    const submitted = h.said.length;
    assert.equal(stop(h), null);
    assert.equal(h.$("drive-reading-paused").hidden, false);
    assert.match(tile(h).textContent, /Reply waiting/);
    h.speakFailure = null;
    await h.advance(10000);
    assert.equal(h.said.length, submitted);
    const unlock = h.$("drive-allow-reading");
    h.touch(unlock, "pointerdown");
    await h.advance(0);
    assert.equal(h.said.length, submitted);
    h.touch(unlock, "click");
    await h.advance(0);
    assert.equal(h.utt().text, "label s1: A.");
    h.utt().fire("end");
    await guard(h);
    assert.equal(h.utt().text, "label s1: B.");
  });
}

test("a late not-allowed cannot pause or unclaim a later manual playback", async () => {
  const h = await paired(undefined, DRIVE), a = reply("a", "A."), b = reply("b", "B.");
  await after(h, [a, b]);
  await h.advance(0);
  const old = h.utt();
  h.cancelTiming = "never";
  h.$("drive-toggle").click();
  const manual = h.plays().find((btn) => btn.getAttribute("data-spoken") === '"A."');
  manual.click();
  h.utt().fire("start");
  old.fire("error", { error: "not-allowed" });
  assert.equal(h.$("drive-reading-paused").hidden, true);
  assert.equal(h.utt().text, "A.");
  assert.ok(stop(h));
});

test("re-pairing forgets the queued ids and late failures do not poison a new attempt with those ids", async () => {
  const h = await paired(undefined, DRIVE), a = reply("a", "Old.");
  await after(h, [a]);
  await h.advance(0);
  const old = h.utt();
  h.cancelTiming = "never";
  const oldPoll = await repaired(h);
  oldPoll.answer(200, snap());
  await settle();
  await h.advance(10000);
  await after(h, [reply("a", "New.")]);
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: New.");
  old.fire("error", { error: "not-allowed" });
  assert.equal(h.$("drive-reading-paused").hidden, true);
  h.utt().fire("end");
  await guard(h);
  await after(h, [reply("a", "New."), reply("b", "After re-pair.")]);
  await h.advance(0);
  assert.equal(h.utt().text, "label s1: After re-pair.");
});

test("a Start already admitted wins over the next automatic pass; a stale Start cannot interrupt playback", async () => {
  const t = target("s2"), ts = [target("s1"), t], state = snap({ targets: ts });
  const h = await paired(state, DRIVE), g = await paired(state, DRIVE);
  const r = reply("r", "A.", { session_id: "s2" });
  await after(h, [r], ts);
  await start(h, snap({ requests: [r], targets: ts }));
  await h.advance(0);
  assert.equal(h.said.length, 0);

  const stale = tile(g);
  g.touch(stale, "pointerdown");
  await after(g, [r], ts);
  await g.advance(0);
  g.touch(stale, "click");
  assert.equal(g.pending(PATH.STATE).length, 0);
  assert.equal(g.utt().text, "label s2: A.");
});

test("stopping a conversation reply leaves the automatic queue intact", async () => {
  const ts = [target("s1"), target("s2")], state = snap({ targets: ts });
  const h = await paired(state, DRIVE);
  await start(h, state);
  await voiceSend(h, "run tests");
  await h.answer(PATH.SEND, 200, { request_id: "spoken", state: "handed_off" });
  h.utt().fire("end");
  await after(h, [voiceRq("spoken", "answered", "Long reply ".repeat(80)), reply("auto", "Queued.", { session_id: "s2" })], ts);
  h.cancelTiming = "sync";
  const replyStop = h.$("drive-commands").querySelectorAll("[data-stop-utterance]")[0];
  assert.ok(replyStop, "Stop belongs to the Drive command row");
  assert.equal(replyStop.className, "btn primary");
  assert.equal(replyStop.textContent, L.PHRASES[L.EV.STOP_REPLY]);
  assert.equal(h.$("conv-stop-control").hidden, true);
  assert.equal(h.$("conv-end").textContent, "End");
  replyStop.click();
  await h.advance(L.LIMITS.STOP_GUARD_MS);
  assert.equal(h.state(), "Listening.");
  h.$("conv-end").click();
  h.utt().fire("end");
  await h.advance(4000);
  assert.equal(h.utt().text, "label s2: Queued.");
  h.utt().fire("end");
  await guard(h);
  assert.equal(tile(h).disabled, false);
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 1);
  assert.ok(h.t < L.estimateMs("Long reply ".repeat(80)) * L.SPEECH_DEADLINE_FACTOR,
    "the automatic reply and restart did not wait out the first reply's estimate");
});
