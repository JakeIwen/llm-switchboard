// The listening pause through the controller (conversation.js) with fake
// recognition, speech and timers (controller_harness.js): the flag sampled
// for every event, FX.PAUSE_ON's order, listenPause() and the view's fields.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const L = require("../../llm_switchboard/desk/static/conversation_logic.js");
const { harness, listening, sent, snap, rq, flush } = require("./controller_harness.js");
const { PATH } = require("../../llm_switchboard/desk/static/conversation.js");
const { PHASE, CUE, REASON, LIMITS, EV } = L;

const starts = (h) => h.recs.reduce((n, r) => n + r.starts, 0);

// A recognition event carrying several results at once.
function results(rec, texts) {
  rec.fire("result", { resultIndex: 0, results: texts.map((text) => {
    const r = [{ transcript: text }];
    r.isFinal = true;
    return r;
  }) });
}

// Listening with "hello" drafted, paused by the tap and parked on the cue's end.
async function parked() {
  const h = await listening(harness({ pause: true }));
  await h.hear("hello");
  h.paused = true;
  h.ctl.listenPause(true);
  assert.equal(h.utt().text, CUE.PAUSED);
  await h.finish();
  assert.equal(h.phase(), PHASE.PAUSED);
  return h;
}

test("the spoken command latches the flag before the recognizer's abort and before any synthesis", async () => {
  const h = await listening(harness({ pause: true }));
  await h.hear("hello");
  const rec = h.rec(), said = h.said.length;
  await h.hear("Pause listening");
  assert.deepEqual(h.order.slice(-3), [["pauseOn"], ["abort", true], ["speak", CUE.PAUSED, true]]);
  assert.equal(h.pauseOns, 1);
  assert.equal(rec.aborts, 1);
  assert.equal(h.said.length, said + 1);
  assert.equal(h.view().listenPaused, true);
  await h.finish();
  assert.equal(h.phase(), PHASE.PAUSED);
  assert.equal(h.view().draft, "hello");
  assert.equal(h.view().opening, false);
  await h.alive(60000);
  assert.equal(h.recs.length, 1);
  assert.equal(starts(h), 1);
  assert.equal(h.all(PATH.TICKET).length, 0);
});

test("the tap's pause never calls pauseOn; Resume opens one recognizer after the guard, draft kept", async () => {
  const h = await parked();
  assert.equal(h.pauseOns, 0);
  assert.equal(h.recs[0].aborts, 1);
  assert.equal(h.view().listenPaused, true);
  h.paused = false;
  h.ctl.listenPause(false);
  assert.equal(h.phase(), PHASE.PAUSED);
  assert.equal(h.view().opening, true);
  assert.equal(h.view().listenPaused, false);
  assert.equal(h.recs.length, 1);
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.phase(), PHASE.LISTENING);
  assert.equal(h.view().opening, false);
  assert.equal(h.recs.length, 2);
  assert.equal(starts(h), 2);
  assert.equal(h.view().draft, "hello");
});

test("Pause tapped again while a resume waits on its guard: no recognizer, the phase stays paused", async () => {
  const h = await parked();
  h.paused = false;
  h.ctl.listenPause(false);
  assert.equal(h.view().opening, true);
  h.paused = true;
  h.ctl.listenPause(true);
  assert.equal(h.view().opening, false);
  await h.alive(5000);
  assert.equal(h.phase(), PHASE.PAUSED);
  assert.equal(h.recs.length, 1);
});

test("results after the pause in the same recognition event never reach the reducer", async () => {
  const h = await listening(harness({ pause: true }));
  await h.hear("hello");
  const seen = [], reduce = L.reduce;
  L.reduce = (c, ev) => { seen.push(ev.type); return reduce(c, ev); };
  try {
    results(h.rec(), ["pause listening", "send it", "secret words"]);
    await flush();
  } finally {
    L.reduce = reduce;
  }
  assert.deepEqual(seen.filter((t) => t === EV.RESULT).length, 1);
  await h.finish();
  h.rec().result("send it");
  h.rec().fire("end");
  await flush();
  h.paused = false;
  h.ctl.listenPause(false);
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.view().draft, "hello");
  assert.equal(h.all(PATH.TICKET).length, 0);
  assert.equal(h.all(PATH.SEND).length, 0);
  assert.equal(h.recs.length, 2);
});

test("a recognizer's results, end and error after its identity was dropped do nothing", async () => {
  const h = await parked();
  const old = h.recs[0];
  old.result("send it");
  old.result("words", false);
  old.fire("error", { error: "network" });
  old.fire("end");
  await h.alive(2000);
  assert.equal(h.phase(), PHASE.PAUSED);
  assert.equal(h.view().interim, "");
  assert.equal(h.view().draft, "hello");
  assert.equal(h.recs.length, 1);
  assert.equal(h.all(PATH.TICKET).length, 0);
});

test("a pause after a reply parks at the reply's end and opens a new turn on Resume", async () => {
  const h = await listening(harness({ pause: true }));
  await sent(h, "r1");
  await h.finish();
  h.ctl.snapshot(snap({ requests: [rq("r1", "answered", "Done.")] }));
  await flush();
  assert.equal(h.phase(), PHASE.SPEAKING);
  h.paused = true;
  h.ctl.listenPause(true);
  assert.equal(h.phase(), PHASE.SPEAKING);
  await h.finish();
  assert.equal(h.phase(), PHASE.PAUSED);
  assert.equal(h.recs.length, 1);
  assert.equal(h.said.filter((u) => u.text === CUE.PAUSED).length, 0);
  h.paused = false;
  h.ctl.listenPause(false);
  await h.advance(LIMITS.GUARD_MS);
  assert.equal(h.phase(), PHASE.LISTENING);
  assert.equal(h.recs.length, 2);
  assert.equal(h.all(PATH.SEND).length, 1);
});

test("listenPause takes the outside-event order: a drafting limit already passed ends the conversation by it", async () => {
  const h = await listening(harness({ pause: true }));
  await h.hear("hello");
  await h.alive(LIMITS.IDLE_MS - 600);
  h.t += 600; // a stalled page: the idle timer has not run yet
  h.paused = true;
  h.ctl.listenPause(true);
  assert.equal(h.phase(), PHASE.ENDED);
  assert.equal(h.view().reason, REASON.IDLE);
  assert.equal(h.said.filter((u) => u.text === CUE.PAUSED).length, 0);
});

test("at the pause limit: a silencing status or End keeps its own reason; a usable snapshot and a Resume end by the limit", async () => {
  const cases = [
    ["a 401", (h) => h.ctl.hubStatus(401), REASON.UNPAIRED],
    ["a 412", (h) => h.ctl.hubStatus(412), L.withDetail(REASON.CALL_FAILED, "HTTP 412")],
    ["End", (h) => h.ctl.endTap(), REASON.END_TAPPED],
    ["a foreign request", (h) => h.ctl.snapshot(snap({ requests: [rq("x", "pending")] })), REASON.PAUSED],
    ["Resume", (h) => { h.paused = false; h.ctl.listenPause(false); }, REASON.PAUSED]
  ];
  for (const [name, act, reason] of cases) {
    const h = await parked();
    await h.alive(LIMITS.PAUSE_MS - 1000);
    assert.equal(h.phase(), PHASE.PAUSED, name);
    await h.alive(999);
    h.t += 1; // exactly at the limit, before the pause timer's callback runs
    act(h);
    await flush();
    assert.equal(h.phase(), PHASE.ENDED, name);
    assert.equal(h.view().reason, reason, name);
    assert.equal(h.recs.length, 1, name);
  }
});

test("the pause limit ends a parked conversation silently and opens nothing", async () => {
  const h = await parked();
  const said = h.said.length;
  await h.alive(LIMITS.PAUSE_MS);
  assert.equal(h.phase(), PHASE.ENDED);
  assert.equal(h.view().reason, REASON.PAUSED);
  assert.equal(h.view().endCue, false);
  assert.equal(h.said.length, said);
  assert.equal(h.recs.length, 1);
  assert.equal(h.view().listenPaused, true, "the page-wide pause stays on");
});

test("with no pause dependencies the view reports no pause and FX.PAUSE_ON is harmless", async () => {
  const h = await listening(harness());
  assert.equal(h.view().listenPaused, false);
  assert.equal(h.view().opening, false);
  await h.hear("pause listening");
  assert.equal(h.utt().text, CUE.PAUSED);
});
