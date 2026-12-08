// The recognizer's start watchdog: a cold start (the conversation's first
// mic opening, or one more than COLD_AFTER_MS after its latest audiostart)
// gets WATCHDOG_COLD_MS; any other opening gets WATCHDOG_MS. Through `reduce`
// only. Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const L = require("../../llm_switchboard/desk/static/conversation_logic.js");
const { PHASE, EV, FX, TIMER, SAY, REASON, LIMITS } = L;

const DEST = { host: "pi", session_id: "s1", generation: 3, label: "one", epoch: "e1" };
const snap = (over) => Object.assign({
  version: 1, epoch: "e1", sends_enabled: true, voice_confirm_enabled: true, lock_store_error: null,
  targets: [{ session_id: "s1", generation: 3, registration: "replied", enrolled: true, lock: null }],
  requests: []
}, over);

function machine() {
  let c = L.initial();
  const m = { now: 100000, quietAt: 0, paused: false, fx: [] };
  m.ev = (type, fields) => {
    const r = L.reduce(c, Object.assign({ type, now: m.now, quietAt: m.quietAt, voice: true, paused: m.paused }, fields || {}));
    c = r.c;
    m.fx = r.fx;
    return r.fx;
  };
  m.phase = () => c.phase;
  m.reason = () => c.reason;
  // Time passing with the hub answering a beat every 5 s, so the grant stays fresh.
  m.wait = (ms) => {
    const to = m.now + ms;
    while (m.now < to) { m.now = Math.min(to, m.now + 5000); m.ev(EV.BEAT_OK, { startedAt: m.now }); }
  };
  return m;
}
const watchdogMs = (fx) => fx.filter((f) => f.fx === FX.TIMER && f.name === TIMER.WATCHDOG).map((f) => f.ms);

function listening() {
  const m = machine();
  m.ev(EV.START, { dest: DEST });
  m.ev(EV.SNAPSHOT_FETCHED, { snapshot: snap() });
  m.ev(EV.WAKE_OK);
  const fx = m.ev(EV.GRANT_OK, { startedAt: m.now, ctx: { selectedId: "s1", visible: true } });
  assert.equal(m.phase(), PHASE.LISTENING);
  m.first = fx;
  return m;
}

test("the first opening after Start waits the cold limit; the watchdog ends it only then", () => {
  const m = listening();
  assert.deepEqual(watchdogMs(m.first), [LIMITS.WATCHDOG_COLD_MS]);
  assert.ok(LIMITS.WATCHDOG_COLD_MS > LIMITS.WATCHDOG_MS);
  // The controller runs the timer for its ms: nothing fires before it, and
  // the reducer ends only on the timeout itself.
  m.ev(EV.TIMEOUT, { name: TIMER.WATCHDOG });
  assert.equal(m.phase(), PHASE.ENDED);
  assert.equal(m.reason(), REASON.REC_HUNG);
  assert.ok(m.fx.some((f) => f.fx === FX.END && f.reason === REASON.REC_HUNG));
});

test("an audiostart clears the cold watchdog, and a late one after the end is not honoured", () => {
  const m = listening();
  assert.ok(m.ev(EV.REC_AUDIOSTART).some((f) => f.fx === FX.CLEAR_TIMER && f.name === TIMER.WATCHDOG));
  const n = listening();
  n.ev(EV.TIMEOUT, { name: TIMER.WATCHDOG });
  n.ev(EV.REC_AUDIOSTART);
  assert.equal(n.phase(), PHASE.ENDED);
  assert.equal(n.reason(), REASON.REC_HUNG);
});

test("a restart within the cold-after window of an audiostart waits the warm limit", () => {
  const m = listening();
  m.wait(700);
  m.ev(EV.REC_AUDIOSTART);
  m.wait(LIMITS.COLD_AFTER_MS);
  assert.deepEqual(watchdogMs(m.ev(EV.REC_END)), [LIMITS.WATCHDOG_MS]);
  m.ev(EV.REC_AUDIOSTART);
  m.wait(3000);
  assert.deepEqual(watchdogMs(m.ev(EV.REC_END)), [LIMITS.WATCHDOG_MS]);
});

test("an opening more than the cold-after window past the latest audiostart is cold again", () => {
  const m = listening();
  m.ev(EV.REC_AUDIOSTART);
  m.wait(LIMITS.COLD_AFTER_MS + 1);
  assert.deepEqual(watchdogMs(m.ev(EV.REC_END)), [LIMITS.WATCHDOG_COLD_MS]);
  // A start that never opened audio doesn't count as warm: the window runs from the audiostart.
  m.wait(1000);
  assert.deepEqual(watchdogMs(m.ev(EV.REC_END)), [LIMITS.WATCHDOG_COLD_MS]);
});

test("the opening after a long reply is cold, after a short one warm", () => {
  for (const [replyMs, want] of [[LIMITS.COLD_AFTER_MS + 5000, LIMITS.WATCHDOG_COLD_MS], [3000, LIMITS.WATCHDOG_MS]]) {
    const m = listening();
    m.ev(EV.REC_AUDIOSTART);
    m.ev(EV.RESULT, { text: "hello there", final: true });
    m.ev(EV.RESULT, { text: "send it", final: true });
    m.ev(EV.TICKET_OK, { ticket: "t1" });
    m.ev(EV.SEND_OK, { request_id: "r1", state: "handed_off" });
    m.ev(EV.SNAPSHOT, { snapshot: snap({ version: 4, requests: [{ request_id: "r1", session_id: "s1", state: "answered", reply: { text: "t", spoken: "Done." } }] }) });
    m.ev(EV.SAY_END, { kind: SAY.SENT });
    assert.equal(m.phase(), PHASE.SPEAKING);
    m.wait(replyMs);
    m.quietAt = m.now;
    m.now += LIMITS.GUARD_MS;
    const fx = m.ev(EV.SAY_END, { kind: SAY.REPLY });
    assert.equal(m.phase(), PHASE.LISTENING);
    assert.deepEqual(watchdogMs(fx), [want], String(replyMs));
  }
});

test("a Resume after a long listening pause is cold, after a short one warm", () => {
  for (const [pauseMs, want] of [[LIMITS.COLD_AFTER_MS + 5000, LIMITS.WATCHDOG_COLD_MS], [5000, LIMITS.WATCHDOG_MS]]) {
    const m = listening();
    m.ev(EV.REC_AUDIOSTART);
    m.ev(EV.RESULT, { text: "hello", final: true });
    m.paused = true;
    m.ev(EV.PAUSE);
    m.ev(EV.SAY_END, { kind: SAY.CUE });
    assert.equal(m.phase(), PHASE.PAUSED);
    m.wait(pauseMs);
    m.paused = false;
    m.quietAt = m.now - LIMITS.GUARD_MS;
    let fx = m.ev(EV.RESUME);
    if (m.phase() !== PHASE.LISTENING) fx = m.ev(EV.TIMEOUT, { name: TIMER.GUARD });
    const armed = watchdogMs(fx);
    assert.equal(m.phase(), PHASE.LISTENING);
    assert.deepEqual(armed, [want], String(pauseMs));
  }
});
