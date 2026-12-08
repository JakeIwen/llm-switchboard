"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, repaired, snap, rq, target, PATH, POLL, L, REASON, ended, settle, slowCancel, voiceSend } = require("./page_harness.js");
const { G } = require("./grant_ids.js");
const DRIVE = { hash: "#drive" };
const STARTUP = "/desk/api/startup";
const overlay = (h) => h.$("conv-overlay");
const tile = (h, id = "s1") => h.$("drive-grid").querySelectorAll("[data-binding]")
  .find((t) => t.getAttribute("data-session") === id);

async function begin(h, state = snap()) {
  tile(h).click();
  await settle();
  await h.answer(PATH.STATE, 200, state);
}

async function listening(h) {
  await begin(h);
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.state(), "Listening.");
  return h;
}

async function finishCue(h) {
  if (h.synth.speaking) h.utt().fire("end");
  await settle();
}

test("the armed Drive close timer rechecks the live end reason before closing", async () => {
  // The existing reducer revises delivery evidence only on ends that are
  // already ineligible. Inject a revised reading at the controller's public
  // view seam to exercise the timer's own check without granting a new send.
  let revised = false;
  const h = await listening(await paired(undefined, { ...DRIVE, projectConversationView: (v) =>
    revised && v.phase === L.PHASE.ENDED ? { ...v, reason: REASON.HUB_LOST } : v }));
  h.$("conv-end").click();
  await finishCue(h);
  assert.equal(h.dueOf(4000), h.t + 4000);
  assert.equal(h.state(), ended(REASON.END_TAPPED));
  await h.advance(3999);
  revised = true;
  await h.advance(1);
  assert.equal(overlay(h).hidden, false);
  await h.answer(POLL, 200, snap());
  assert.equal(h.state(), ended(REASON.HUB_LOST));
  await h.advance(4000);
  assert.equal(overlay(h).hidden, false);
  h.$("conv-end").click();
  assert.equal(overlay(h).hidden, true);
});

async function keepBeating(h, ms) {
  for (let left = ms; left > 0; left -= L.LIMITS.BEAT_MS) {
    await h.advance(Math.min(left, L.LIMITS.BEAT_MS));
    for (const beat of h.pending(PATH.BEAT)) {
      beat.answer(200, { grant: G.g1, expires_in: 15 });
      await settle();
    }
  }
}

const inConversation = {
  [REASON.TURN]: async (h) => {
    const half = L.LIMITS.TURN_MS / 2;
    await keepBeating(h, half);
    h.rec().hear("keep drafting");
    await keepBeating(h, half);
  },
  [REASON.REPLY_TIMEOUT]: async (h) => {
    await voiceSend(h, "x");
    await h.answer(PATH.SEND, 200, { request_id: "slow", state: "handed_off" });
    await finishCue(h);
    await h.answer(POLL, 200, snap({ requests: [rq("slow", "handed_off")] }));
    await keepBeating(h, L.LIMITS.REPLY_WAIT_MS);
  },
  [REASON.HIDDEN]: async (h) => { h.document.visibilityState = "hidden"; await h.fire("visibilitychange"); },
  [REASON.EXITED]: (h) => h.fire("freeze"),
  [REASON.WAKE]: (h) => h.sentinels[1].release(),
  [REASON.NO_VOICE]: async (h) => { h.synth.voices = []; h.rec().hear("hello"); },
  [REASON.HUB_LOST]: (h) => h.advance(16000),
  [REASON.GRANT_LOST]: async (h) => { await h.advance(L.LIMITS.BEAT_MS); await h.answer(PATH.BEAT, 409, { error: "conversation grant not current" }); },
  [REASON.CALL_FAILED]: (h) => h.answer(POLL, 503, { error: "unavailable" }),
  [REASON.UNUSABLE]: async (h) => { const body = await h.headers(POLL, 200); body.lose(); await settle(); },
  [REASON.REC_FAILED]: (h) => h.rec().onerror({ error: "network" }),
  [REASON.SPEECH]: (h) => { h.rec().hear("hello"); h.rec().hear("read it back"); h.utt().fire("error"); },
  [REASON.EPOCH]: (h) => h.answer(POLL, 200, snap({ epoch: "new" })),
  [REASON.TARGET]: (h) => h.answer(POLL, 200, snap({ targets: [target("s1", { generation: 8 })] })),
  [REASON.SENDS_OFF]: (h) => h.answer(POLL, 200, snap({ sends_enabled: false })),
  [REASON.VOICE_OFF]: (h) => h.answer(POLL, 200, snap({ voice_confirm_enabled: false })),
  [REASON.LOCK_STORE]: (h) => h.answer(POLL, 200, snap({ lock_store_error: "unreadable" })),
  [REASON.FOREIGN]: (h) => h.answer(POLL, 200, snap({ requests: [rq("other", "pending")] })),
  [REASON.NOT_SENT]: async (h) => { await voiceSend(h, "x"); await h.answer(PATH.SEND, 409, { error: "busy" }); },
  [REASON.UNKNOWN]: async (h) => { await voiceSend(h, "x"); h.pending(PATH.SEND)[0].fail(); await settle(); },
  [REASON.NO_REPLY]: async (h) => {
    await voiceSend(h, "x");
    await h.answer(PATH.SEND, 200, { request_id: "r", state: "handed_off" });
    await h.answer(POLL, 200, snap({ requests: [rq("r", "expired")] }));
  }
};

async function keepsOverlay(h, reason) {
  await finishCue(h);
  assert.ok(h.state().startsWith("Conversation ended: " + reason), h.state());
  await h.advance(4001);
  assert.equal(overlay(h).hidden, false);
  assert.equal(h.$("conv-end").textContent, "Close");
}

for (const [reason, trigger] of Object.entries(inConversation)) {
  test(`Drive keeps Close after ${reason}`, async () => {
    const h = await listening(await paired(undefined, DRIVE));
    await trigger(h);
    await keepsOverlay(h, reason);
  });
}

for (const [reason, trigger] of Object.entries({
  [REASON.NO_WAKE]: async (h) => { await begin(h); },
  [REASON.BUSY]: async (h) => { await begin(h, snap({ requests: [rq("other", "pending")] })); },
  [REASON.REFUSED]: async (h) => { await begin(h); await h.answer(PATH.GRANT, 409, { error: "busy" }); },
  [REASON.HUB_UNREACHABLE]: async (h) => { tile(h).click(); h.pending(PATH.STATE)[0].fail(); await settle(); },
  [REASON.REC_HUNG]: async (h) => {
    h.deaf = true;
    await begin(h);
    await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
    assert.equal(h.state(), "Waiting for the mic.");
    await keepBeating(h, L.LIMITS.WATCHDOG_COLD_MS);
  },
  [REASON.REC_LOOP]: async (h) => {
    await listening(h);
    for (let i = 0; i < L.LIMITS.QUICK_ENDS; i++) h.rec().onend({});
  }
})) {
  test(`Drive keeps Close after ${reason}`, async () => {
    const opts = reason === REASON.NO_WAKE ? { ...DRIVE, wakeRequest: () => Promise.reject(new Error("denied")) } : DRIVE;
    const h = await paired(undefined, opts);
    await trigger(h);
    await keepsOverlay(h, reason);
  });
}

test("Drive keeps Close when a delayed Desk selection ends the conversation", async () => {
  const state = snap({ targets: [target("s1"), target("s2")] });
  const h = await paired(state, DRIVE);
  await begin(h, state);
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  h.target("s2").click();
  await keepsOverlay(h, REASON.RETARGET);
});

test("Drive keeps Close when late tile speech may have reached its listening mic", async () => {
  const h = await paired(undefined, DRIVE);
  slowCancel(h);
  const state = snap({ requests: [rq("reply", "answered", "old speech")] });
  await h.answer(POLL, 200, state);
  tile(h).click();
  const speech = h.utt();
  tile(h).click();
  await h.advance(L.estimateMs(speech.text) * L.SPEECH_DEADLINE_FACTOR);
  await begin(h, state);
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  speech.fire("end");
  await keepsOverlay(h, REASON.ECHO);
});

test("Drive keeps Close after an open send's late hand-off updates the end reason", async () => {
  const h = await listening(await paired(undefined, DRIVE));
  await voiceSend(h, "x");
  h.$("conv-end").click();
  assert.match(h.state(), /delivery is unknown/);
  await h.answer(PATH.SEND, 200, { request_id: "r", state: "handed_off" });
  await keepsOverlay(h, REASON.END_TAPPED + "; " + REASON.HANDED_OFF);
});

test("token loss preserves a hand-off already acknowledged before the 401", async () => {
  const h = await listening(await paired(undefined, DRIVE));
  await voiceSend(h, "private draft");
  await h.answer(PATH.SEND, 200, { request_id: "r", state: "handed_off" });
  await finishCue(h);
  assert.match(h.state(), /^Sent\. Waiting for the reply\./);
  await h.answer(STARTUP, 401, { error: "unauthorized" });
  assert.equal(overlay(h).hidden, false);
  assert.equal(h.state(), ended(REASON.UNPAIRED + "; " + REASON.HANDED_OFF));
  for (const id of ["conv-dest", "conv-draft", "conv-interim", "conv-reply"]) {
    assert.equal(h.$(id).textContent, "", id);
  }
  assert.equal(h.said.length, 1, "only the pre-401 send cue was spoken");
});

test("current unpairing purges private overlay text but keeps the silent end", async () => {
  const h = await listening(await paired(undefined, DRIVE));
  await h.answer(STARTUP, 401, { error: "unauthorized" });
  assert.equal(overlay(h).hidden, false);
  assert.equal(h.state(), ended(REASON.UNPAIRED));
  assert.equal(h.$("conv-dest").textContent, "");
  assert.equal(h.$("drive-grid").textContent, "");
  assert.equal(h.$("drive-end").textContent, "");
});

test("the conversation dialog keeps a generic accessible name after token loss", async () => {
  const h = await listening(await paired(undefined, DRIVE));
  const heading = () => h.$(overlay(h).getAttribute("aria-labelledby"));
  assert.equal(heading().textContent, "label s1");
  await h.answer(STARTUP, 401, { error: "unauthorized" });
  assert.equal(overlay(h).hidden, false);
  assert.equal(heading().textContent, L.CUE.ENDED);
  assert.equal(heading().hidden, false);
});

test("token loss shows the outstanding voice send's late delivery without exposing its text", async () => {
  const h = await listening(await paired(undefined, DRIVE));
  await voiceSend(h, "private draft");
  await h.answer(STARTUP, 401, { error: "unauthorized" });
  assert.equal(overlay(h).hidden, false);
  assert.match(h.state(), /delivery is unknown/);
  for (const id of ["conv-dest", "conv-draft", "conv-interim", "conv-reply", "drive-grid", "drive-notices"]) {
    assert.equal(h.$(id).textContent, "", id);
  }
  await h.answer(PATH.SEND, 200, { request_id: "r", state: "handed_off" });
  assert.equal(h.state(), ended(REASON.UNPAIRED + "; " + REASON.HANDED_OFF));
  assert.equal(overlay(h).hidden, false);
  assert.equal(h.said.length, 0);
  h.$("conv-end").click();
  assert.equal(overlay(h).hidden, true);
  assert.equal(h.$("pairing").hidden, false);
});

test("an earlier pairing's 401 keeps the replacement pairing but silences its mic", async () => {
  const h = await paired(undefined, DRIVE);
  const oldPoll = await repaired(h);
  await listening(h);
  const mic = h.recs.at(-1);
  mic.hear("draft before");
  const counts = h.counts();
  oldPoll.answer(401, { error: "unauthorized" });
  await settle();
  assert.equal(h.document.body.getAttribute("data-view"), "drive");
  assert.equal(h.$("pairing").hidden, true);
  assert.equal(h.$("conv-dest").textContent, "label s1");
  assert.equal(h.state(), ended(L.withDetail(REASON.CALL_FAILED, "HTTP 401")));
  assert.equal(h.$("conv-draft").textContent, "");
  assert.deepEqual(h.counts(), counts);
  assert.equal(mic.aborts, 1);
  mic.hear("draft after");
  assert.equal(h.$("conv-draft").textContent, "");
  assert.equal(h.all(PATH.SEND).length, 0);
});

async function waitingReply(h) {
  const reply = { ...rq("reply", "answered", "never while blocked"), session_id: "s2" };
  const state = snap({ targets: [target("s1"), target("s2")], requests: [reply] });
  await h.answer(POLL, 200, state);
  assert.match(tile(h, "s2").textContent, /Reply waiting/);
  return state;
}

const playPage = () => paired(snap({ targets: [target("s1"), target("s2")] }), DRIVE);

test("a queued Drive Play tap cannot use a conversation's voice, even if its modal guard is bypassed", async () => {
  const h = await playPage();
  const snapWithReply = await waitingReply(h);
  const play = tile(h, "s2");
  await begin(h, snapWithReply);
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  // A queued DOM event can exercise the Play path even though an ordinary
  // user tap cannot reach the inert page. Skip only the overlay's own guard.
  overlay(h).hidden = true;
  play.click();
  overlay(h).hidden = false;
  assert.equal(h.said.length, 0);
  assert.match(tile(h, "s2").textContent, /Reply waiting/);
  assert.equal(h.rec().aborts, 0);
});

test("a queued Drive Play tap cannot interrupt one-shot Dictate or mark the reply heard", async () => {
  const h = await playPage();
  await waitingReply(h);
  const play = tile(h, "s2");
  // The fake DOM can deliver a delayed Desk event despite CSS hiding it.
  h.target("s1").click();
  h.$("dictate").click();
  assert.equal(h.recs.length, 1);
  assert.equal(h.$("dictate").textContent, "Stop");
  play.click();
  assert.equal(h.said.length, 0);
  assert.match(tile(h, "s2").textContent, /Reply waiting/);
  assert.equal(h.rec().aborts, 0);
  h.$("dictate").click();
  tile(h, "s2").click();
  assert.equal(h.utt().text, "label s2: never while blocked");
});

test("a queued Drive Play tap is ignored after retirement", async () => {
  const h = await playPage();
  await waitingReply(h);
  const play = tile(h, "s2");
  await h.answer(STARTUP, 412, { error: "stale page" });
  play.click();
  assert.equal(h.said.length, 0);
  assert.equal(h.$("drive").inert, true);
});
