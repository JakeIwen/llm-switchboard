// The listening pause in the conversation reducer (conversation_pause.js),
// through `reduce` only. Run by tests/test_desk_conversation_js.py with
// `node --test`. `paused` is the page-wide flag the controller samples into
// every event; here each machine carries it like `voice`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const L = require("../../llm_switchboard/desk/static/conversation_logic.js");
const { PHASE, OPEN, EV, FX, TIMER, SAY, REASON, CUE, LIMITS, COMMAND } = L;

const DEST = { host: "pi", session_id: "s1", generation: 3, label: "one", epoch: "e1" };

function target(over) {
  return Object.assign({ session_id: "s1", generation: 3, registration: "replied", enrolled: true, lock: null }, over);
}
function snap(over) {
  return Object.assign({
    version: 1, epoch: "e1", sends_enabled: true, voice_confirm_enabled: true, lock_store_error: null,
    targets: [target()], requests: []
  }, over);
}
function rq(id, state, reply) {
  return { request_id: id, session_id: "s1", state: state, reply: reply || null };
}

// A conversation driven event by event, with its own clock, quietAt and
// pause flag; `log` keeps every effect, so mic openings and sends are counted.
function machine() {
  let c = L.initial();
  const m = { now: 100000, quietAt: 0, voice: true, paused: false, fx: [], log: [] };
  m.ev = (type, fields) => {
    const r = L.reduce(c, Object.assign({ type: type, now: m.now, quietAt: m.quietAt, voice: m.voice, paused: m.paused },
      fields || {}));
    c = r.c;
    m.fx = r.fx;
    m.log.push(...r.fx);
    return r.fx;
  };
  m.c = () => c;
  m.phase = () => c.phase;
  m.count = (kind) => m.log.filter((f) => f.fx === kind).length;
  m.timer = (name) => m.ev(EV.TIMEOUT, { name: name });
  // Time passing with the hub answering a beat every 5 s, so the grant stays fresh.
  m.to = (t) => {
    while (m.now < t) {
      m.now = Math.min(t, m.now + 5000);
      if (c.freshUntil > 0 && L.active(c)) m.ev(EV.BEAT_OK, { startedAt: m.now });
    }
  };
  m.wait = (ms) => m.to(m.now + ms);
  // The page's tap: the flag latches, then its event is reduced.
  m.pause = () => { m.paused = true; return m.ev(EV.PAUSE); };
  m.resume = () => { m.paused = false; return m.ev(EV.RESUME); };
  m.say = (text) => m.ev(EV.RESULT, { text: text, final: true });
  m.cueEnd = (kind) => m.ev(EV.SAY_END, { kind: kind || SAY.CUE });
  return m;
}

function find(fx, kind, props) {
  return fx.filter((f) => f.fx === kind && Object.keys(props || {}).every((k) => f[k] === props[k]));
}
function has(fx, kind, props) { return find(fx, kind, props).length > 0; }
function ended(m, reason) {
  assert.equal(m.phase(), PHASE.ENDED);
  assert.equal(m.c().reason, reason);
  assert.ok(has(m.fx, FX.END, { reason: reason }), JSON.stringify(m.fx));
}

function listening(s) {
  const m = machine();
  m.ev(EV.START, { dest: DEST });
  m.ev(EV.SNAPSHOT_FETCHED, { snapshot: s || snap() });
  m.ev(EV.WAKE_OK);
  m.ev(EV.GRANT_OK, { startedAt: m.now, ctx: { selectedId: "s1", visible: true } });
  assert.equal(m.phase(), PHASE.LISTENING);
  assert.equal(m.count(FX.LISTEN), 1);
  return m;
}

// Listening with "hello" drafted, then paused by the tap and parked on the
// "Paused." cue's own end.
function parked(m) {
  m = m || listening();
  m.say("hello");
  m.pause();
  m.cueEnd();
  assert.equal(m.phase(), PHASE.PAUSED);
  return m;
}

// listening -> sending -> waiting on request `id`.
function waiting(m, id) {
  m.say("hello there");
  m.say("send it");
  m.ev(EV.TICKET_OK, { ticket: "t1" });
  m.ev(EV.SEND_OK, { request_id: id || "r1", state: "handed_off" });
  m.cueEnd(SAY.SENT);
  assert.equal(m.phase(), PHASE.WAITING);
  return m;
}

// waiting -> speaking the reply to r1.
function speaking(m) {
  waiting(m);
  m.ev(EV.SNAPSHOT, { snapshot: snap({ version: 2, requests: [rq("r1", "answered", { text: "t", spoken: "Done." })] }) });
  assert.equal(m.phase(), PHASE.SPEAKING);
  return m;
}

test("the vocabulary names the pause once, and the phrase table covers it", () => {
  assert.equal(PHASE.PAUSED, "paused");
  assert.deepEqual(Object.values(OPEN).sort(), ["restart", "resume", "turn"]);
  assert.equal(LIMITS.PAUSE_MS, 600000);
  assert.equal(L.PHRASES[COMMAND.PAUSE], "Pause listening");
  assert.equal(L.command("Pause listening."), COMMAND.PAUSE);
  assert.equal(L.command("undefined"), null);
  assert.equal(CUE.PAUSED, "Paused.");
  assert.equal(REASON.PAUSED, "listening was paused for ten minutes");
  assert.equal(L.SPOKEN_ENDS.indexOf(REASON.PAUSED), -1);
});

test("the spoken command latches the flag first, says Paused. and parks on the cue's end with the draft kept", () => {
  const m = listening();
  m.say("hello");
  const fx = m.say("Pause listening.");
  assert.equal(fx[0].fx, FX.PAUSE_ON);
  assert.equal(find(fx, FX.PAUSE_ON).length, 1);
  assert.ok(fx.findIndex((f) => f.fx === FX.STOP_LISTEN) > 0);
  assert.ok(has(fx, FX.SAY, { text: CUE.PAUSED, kind: SAY.CUE }));
  assert.ok(has(fx, FX.CLEAR_TIMER, { name: TIMER.TURN }) && has(fx, FX.CLEAR_TIMER, { name: TIMER.IDLE }));
  assert.equal(m.phase(), PHASE.READING);
  assert.equal(m.c().draft, "hello");
  assert.equal(m.c().turnAt, null);
  m.paused = true; // the controller ran FX.PAUSE_ON
  const end = m.cueEnd();
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.ok(has(end, FX.TIMER, { name: TIMER.PAUSE, ms: LIMITS.PAUSE_MS }));
  assert.equal(m.c().pauseAt, m.now + LIMITS.PAUSE_MS);
  assert.equal(m.c().pendingOpen, OPEN.RESUME);
  assert.equal(m.c().draft, "hello");
  assert.equal(m.count(FX.LISTEN), 1);
});

test("the tap in listening says Paused. without FX.PAUSE_ON and parks the same way", () => {
  const m = listening();
  m.say("hello");
  const fx = m.pause();
  assert.equal(find(fx, FX.PAUSE_ON).length, 0);
  assert.ok(has(fx, FX.SAY, { text: CUE.PAUSED }));
  assert.ok(has(fx, FX.STOP_LISTEN));
  m.cueEnd();
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.equal(m.c().draft, "hello");
  assert.equal(m.count(FX.LISTEN), 1);
  assert.equal(m.count(FX.PAUSE_ON), 0);
});

test("a pause event reduced after the flag went off again is ignored", () => {
  const m = listening();
  const fx = m.ev(EV.PAUSE);
  assert.deepEqual(fx, []);
  assert.equal(m.phase(), PHASE.LISTENING);
});

test("heard while the flag is on: dropped from the draft and taken as the pause", () => {
  const m = listening();
  m.say("hello");
  m.paused = true;
  const interim = m.ev(EV.RESULT, { text: "secret words", final: false });
  assert.ok(!has(interim, FX.INTERIM, { text: "secret words" }));
  assert.ok(has(interim, FX.SAY, { text: CUE.PAUSED }));
  m.say("more secret words");
  m.say("send it");
  m.ev(EV.COMMAND, { command: COMMAND.SEND });
  m.cueEnd();
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.equal(m.c().draft, "hello");
  assert.equal(m.count(FX.TICKET), 0);
  assert.equal(m.count(FX.SEND), 0);
});

test("the phrase inside a longer result is dictation", () => {
  const m = listening();
  const fx = m.say("please pause listening for a moment");
  assert.equal(m.phase(), PHASE.LISTENING);
  assert.equal(m.c().draft, "please pause listening for a moment");
  assert.equal(find(fx, FX.SAY).length, 0);
  assert.equal(find(fx, FX.PAUSE_ON).length, 0);
});

test("a pause during an outstanding guard: neither the old guard nor a release opens a mic before the cue's own end plus the guard", () => {
  for (const resumeEarly of [false, true]) {
    const m = listening();
    m.say("hello");
    m.quietAt = m.now; // a sound just ended: the restart waits on the guard
    m.ev(EV.REC_END);
    assert.equal(m.c().guardFor, OPEN.RESTART);
    m.wait(100);
    const fx = m.pause();
    assert.ok(has(fx, FX.CLEAR_TIMER, { name: TIMER.GUARD }));
    assert.equal(m.c().guardFor, null);
    if (resumeEarly) m.resume();
    m.wait(1000);
    m.timer(TIMER.GUARD);
    m.ev(EV.STOP_RELEASE, { expired: false });
    if (!resumeEarly) m.resume();
    m.timer(TIMER.GUARD);
    m.ev(EV.STOP_RELEASE, { expired: false });
    assert.equal(m.count(FX.LISTEN), 1, "resumeEarly " + resumeEarly);
    assert.equal(m.phase(), PHASE.READING);
    m.quietAt = m.now;
    m.cueEnd();
    assert.equal(m.c().guardFor, OPEN.RESUME);
    m.wait(LIMITS.GUARD_MS - 1);
    m.ev(EV.STOP_RELEASE, { expired: false });
    assert.equal(m.count(FX.LISTEN), 1);
    m.wait(1);
    m.timer(TIMER.GUARD);
    assert.equal(m.count(FX.LISTEN), 2);
    assert.equal(m.phase(), PHASE.LISTENING);
    assert.equal(m.c().draft, "hello");
  }
});

test("an existing cue (Scratch) also revokes a guard armed for an earlier opening", () => {
  const m = listening();
  m.quietAt = m.now;
  m.ev(EV.REC_END);
  assert.equal(m.c().guardFor, OPEN.RESTART);
  const fx = m.ev(EV.COMMAND, { command: COMMAND.SCRATCH });
  assert.ok(has(fx, FX.CLEAR_TIMER, { name: TIMER.GUARD }));
  m.wait(1000);
  m.timer(TIMER.GUARD);
  m.ev(EV.STOP_RELEASE, { expired: false });
  assert.equal(m.count(FX.LISTEN), 1);
  assert.equal(m.phase(), PHASE.READING);
});

test("a tapped Send during the guard between two recognizers revokes the guard: no mic opens while sending", () => {
  const m = listening();
  m.say("hello");
  m.quietAt = m.now;
  m.ev(EV.REC_END);
  assert.equal(m.c().guardFor, OPEN.RESTART);
  const fx = m.ev(EV.COMMAND, { command: COMMAND.SEND });
  assert.equal(m.phase(), PHASE.SENDING);
  assert.ok(has(fx, FX.CLEAR_TIMER, { name: TIMER.GUARD }));
  assert.equal(m.c().guardFor, null);
  m.wait(1000);
  m.timer(TIMER.GUARD);
  m.ev(EV.STOP_RELEASE, { expired: false });
  assert.equal(m.phase(), PHASE.SENDING);
  assert.equal(m.count(FX.LISTEN), 1);
  assert.equal(m.count(FX.TICKET), 1);
});

test("paused just before the turn limit: the old limits never end it, and Resume starts them fresh with the draft kept", () => {
  const m = listening();
  m.say("hello");
  m.wait(150000);
  m.say("more"); // the idle limit now falls after the turn's
  m.to(m.c().turnAt - 1);
  m.pause();
  m.cueEnd();
  m.wait(60000);
  m.timer(TIMER.TURN);
  m.timer(TIMER.IDLE);
  assert.equal(m.phase(), PHASE.PAUSED);
  m.resume();
  assert.equal(m.phase(), PHASE.LISTENING);
  assert.equal(m.count(FX.LISTEN), 2);
  assert.equal(m.c().draft, "hello more");
  assert.equal(m.c().turnAt, m.now + LIMITS.TURN_MS);
  assert.equal(m.c().idleAt, m.now + LIMITS.IDLE_MS);
  assert.ok(has(m.fx, FX.TIMER, { name: TIMER.TURN }) && has(m.fx, FX.CLEAR_TIMER, { name: TIMER.PAUSE }));
  assert.equal(m.c().pauseAt, null);
  assert.equal(m.c().pendingOpen, null);
});

test("Pause tapped during a long read-back: not ended by the old limits, draft kept; after a limit passed it ends by that limit", () => {
  const m = listening();
  m.say("hello");
  m.wait(150000);
  m.say("read it back"); // a long read-back; the idle limit now falls after the turn's
  assert.equal(m.phase(), PHASE.READING);
  m.to(m.c().turnAt - 1);
  const fx = m.pause();
  assert.equal(find(fx, FX.SAY).length, 0, "no Paused. cue over a read-back");
  assert.equal(find(fx, FX.CUT_REPLY).length + find(fx, FX.STOP_LISTEN).length, 0);
  m.wait(60000);
  m.timer(TIMER.TURN);
  assert.equal(m.phase(), PHASE.READING);
  m.cueEnd(SAY.READBACK);
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.equal(m.c().draft, "hello");
  assert.equal(m.c().pendingOpen, OPEN.RESUME);

  const late = listening();
  late.say("hello");
  late.wait(150000);
  late.say("read it back");
  late.to(late.c().turnAt);
  late.pause();
  ended(late, REASON.TURN);
});

test("a pause in listening after a limit passed ends the conversation by that limit", () => {
  const m = listening();
  m.to(m.c().idleAt);
  m.pause();
  ended(m, REASON.IDLE);
  assert.equal(m.count(FX.SAY), 0);
});

test("Resume before the Paused. cue ends opens on that cue's end, with fresh limits and the draft kept", () => {
  const m = listening();
  m.say("hello");
  m.pause();
  m.wait(1000);
  m.resume();
  assert.equal(m.phase(), PHASE.READING);
  assert.equal(m.count(FX.LISTEN), 1);
  m.wait(1000);
  m.cueEnd();
  assert.equal(m.phase(), PHASE.LISTENING);
  assert.equal(m.count(FX.LISTEN), 2);
  assert.equal(m.c().draft, "hello");
  assert.equal(m.c().turnAt, m.now + LIMITS.TURN_MS);
  assert.equal(find(m.log, FX.TIMER, { name: TIMER.PAUSE }).length, 0, "never parked, no pause limit");
});

test("a pause requested in starting parks at the grant, which keeps the start's new turn", () => {
  const m = machine();
  m.ev(EV.START, { dest: DEST });
  m.pause();
  assert.equal(m.phase(), PHASE.STARTING);
  m.ev(EV.SNAPSHOT_FETCHED, { snapshot: snap() });
  m.ev(EV.WAKE_OK);
  m.ev(EV.GRANT_OK, { startedAt: m.now, ctx: { selectedId: "s1", visible: true } });
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.equal(m.c().pendingOpen, OPEN.TURN);
  assert.equal(m.count(FX.LISTEN), 0);
  assert.equal(m.count(FX.SAY), 0);
  m.ev(EV.TICK);
  assert.equal(m.phase(), PHASE.PAUSED);
  m.resume();
  assert.equal(m.phase(), PHASE.LISTENING);
  assert.equal(m.count(FX.LISTEN), 1);
});

test("a pause requested in sending, waiting, speaking or stopping parks where the mic would have opened, with no cue", () => {
  for (const when of ["sending", "waiting", "speaking", "stopping"]) {
    const m = listening();
    if (when === "sending") {
      m.say("hello there");
      m.say("send it");
      m.pause();
      assert.equal(m.phase(), PHASE.SENDING);
      m.ev(EV.TICKET_OK, { ticket: "t1" });
      m.ev(EV.SEND_OK, { request_id: "r1", state: "handed_off" });
      m.cueEnd(SAY.SENT);
      m.ev(EV.SNAPSHOT, { snapshot: snap({ version: 2, requests: [rq("r1", "answered", { text: "t", spoken: "Done." })] }) });
    } else if (when === "waiting") {
      waiting(m);
      m.pause();
      m.ev(EV.SNAPSHOT, { snapshot: snap({ version: 2, requests: [rq("r1", "answered", { text: "t", spoken: "Done." })] }) });
    } else {
      speaking(m);
      m.pause();
    }
    assert.equal(m.phase(), PHASE.SPEAKING, when);
    assert.equal(m.c().pauseAt, null, "the limit has not started: " + when);
    if (when === "stopping") {
      m.ev(EV.STOP_REPLY, { serial: m.c().serial, id: 7, liveReplyId: 7 });
      assert.equal(m.phase(), PHASE.STOPPING);
      m.ev(EV.STOP_TERMINAL, { id: 7, settled: true });
      assert.equal(m.c().guardAfterStop, true);
    } else {
      m.ev(EV.SAY_END, { kind: SAY.REPLY });
    }
    assert.equal(m.phase(), PHASE.PAUSED, when);
    assert.equal(m.c().pendingOpen, OPEN.TURN, when);
    assert.equal(m.c().pauseAt, m.now + LIMITS.PAUSE_MS, when);
    assert.equal(m.count(FX.LISTEN), 1, when);
    assert.equal(find(m.log, FX.SAY, { text: CUE.PAUSED }).length, 0, when);
    assert.equal(m.count(FX.SEND), 1, when);
  }
});

test("a queued recognizer end reduced after the flag went on parks with no cue", () => {
  const m = listening();
  m.say("hello");
  m.paused = true;
  const fx = m.ev(EV.REC_END);
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.equal(find(fx, FX.SAY).length, 0);
  assert.equal(m.c().pendingOpen, OPEN.RESUME);
  assert.equal(m.c().draft, "hello");
  assert.equal(m.count(FX.LISTEN), 1);
});

test("an ordinary recognizer restart keeps the turn's limits", () => {
  const m = listening();
  const turnAt = m.c().turnAt;
  m.wait(2000);
  const fx = m.ev(EV.REC_END);
  assert.ok(has(fx, FX.LISTEN));
  assert.equal(find(fx, FX.TIMER, { name: TIMER.TURN }).length, 0);
  assert.equal(m.c().turnAt, turnAt);
});

test("resume after a reply opens a new turn; mid-turn it keeps the draft", () => {
  const turn = listening();
  speaking(turn);
  turn.pause();
  turn.cueEnd(SAY.REPLY);
  turn.wait(5000);
  turn.resume();
  assert.equal(turn.phase(), PHASE.LISTENING);
  assert.equal(turn.c().draft, "");
  assert.equal(turn.c().turnAt, turn.now + LIMITS.TURN_MS);

  const mid = parked();
  mid.wait(5000);
  mid.resume();
  assert.equal(mid.c().draft, "hello");
  assert.equal(mid.c().quickEnds, 0);
});

test("a resume delayed by the guard, a post-stop uncertainty or a late release, with Pause tapped again while it waits", () => {
  for (const delay of ["guard", "uncertain", "release"]) {
    const m = listening();
    speaking(m);
    m.pause();
    if (delay === "uncertain") {
      m.ev(EV.STOP_REPLY, { serial: m.c().serial, id: 7, liveReplyId: 7 });
      m.ev(EV.STOP_TERMINAL, { id: 7, settled: true });
    } else {
      m.ev(EV.SAY_END, { kind: SAY.REPLY });
    }
    assert.equal(m.phase(), PHASE.PAUSED);
    const pauseAt = m.c().pauseAt;
    m.wait(10000);
    const fields = delay === "guard" ? { quietAt: m.now } : delay === "uncertain" ? { uncertainUntil: m.now + 3000 }
      : { releaseDue: m.now + 1500 };
    m.paused = false;
    m.ev(EV.RESUME, fields);
    assert.equal(m.phase(), PHASE.PAUSED, delay);
    assert.equal(m.c().guardFor, OPEN.TURN, delay);
    assert.equal(m.count(FX.LISTEN), 1, delay);
    m.pause();
    assert.equal(m.c().guardFor, null, delay);
    assert.equal(m.c().pauseAt, pauseAt, delay);
    m.wait(5000);
    m.timer(TIMER.GUARD);
    m.ev(EV.STOP_RELEASE, { expired: false });
    assert.equal(m.phase(), PHASE.PAUSED, delay);
    assert.equal(m.count(FX.LISTEN), 1, delay);
    m.resume();
    assert.equal(m.phase(), PHASE.LISTENING, delay);
    assert.equal(m.count(FX.LISTEN), 2, delay);
  }
});

test("the pause limit ends a parked conversation silently, by its timer or a Resume at or after it", () => {
  for (const how of ["timer", "resume at pauseAt", "resume after a stalled loop"]) {
    const m = parked();
    m.to(m.c().pauseAt + (how === "resume after a stalled loop" ? 30000 : 0));
    if (how === "timer") m.timer(TIMER.PAUSE);
    else m.resume();
    ended(m, REASON.PAUSED);
    assert.equal(find(m.fx, FX.END)[0].cue, false, how);
    assert.equal(m.count(FX.LISTEN), 1, how);
    assert.equal(m.c().pauseAt, null);
    assert.equal(m.c().pendingOpen, null);
  }
  const early = parked();
  early.to(early.c().pauseAt - 1);
  early.timer(TIMER.PAUSE);
  assert.equal(early.phase(), PHASE.PAUSED);
});

test("re-entering the park never extends the limit", () => {
  const m = parked();
  const pauseAt = m.c().pauseAt;
  m.wait(100000);
  m.paused = false;
  m.ev(EV.RESUME, { quietAt: m.now });
  assert.equal(m.c().guardFor, OPEN.RESUME);
  m.paused = true;
  m.wait(LIMITS.GUARD_MS);
  const fx = m.timer(TIMER.GUARD);
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.equal(find(fx, FX.TIMER, { name: TIMER.PAUSE }).length, 0);
  assert.equal(m.c().pauseAt, pauseAt);
});

test("a resume's guard timer or a non-expired release at exactly pauseAt opens no mic and ends by the pause limit", () => {
  for (const ev of ["guard", "release"]) {
    const m = parked();
    m.to(m.c().pauseAt - 100);
    m.paused = false;
    m.ev(EV.RESUME, { quietAt: m.now });
    assert.equal(m.c().guardFor, OPEN.RESUME);
    m.to(m.c().pauseAt);
    if (ev === "guard") m.timer(TIMER.GUARD);
    else m.ev(EV.STOP_RELEASE, { expired: false });
    ended(m, REASON.PAUSED);
    assert.equal(m.count(FX.LISTEN), 1, ev);
  }
});

test("an expired listener release ends a paused reply and a parked conversation; a late release restarts nothing", () => {
  const during = listening();
  speaking(during);
  during.pause();
  during.ev(EV.STOP_RELEASE, { expired: true });
  ended(during, REASON.REC_HUNG);
  assert.equal(find(during.fx, FX.END)[0].cue, false);

  const m = listening();
  speaking(m);
  m.pause();
  m.ev(EV.SAY_END, { kind: SAY.REPLY });
  m.ev(EV.STOP_RELEASE, { expired: true });
  ended(m, REASON.REC_HUNG);
  m.resume();
  m.ev(EV.STOP_RELEASE, { expired: false });
  assert.equal(m.phase(), PHASE.ENDED);
  assert.equal(m.count(FX.LISTEN), 1);
});

test("every finish applies while parked", () => {
  const cases = [
    ["end tapped", (m) => m.ev(EV.END, { reason: REASON.END_TAPPED }), REASON.END_TAPPED],
    ["a 401", (m) => m.ev(EV.HUB_STATUS, { status: 401 }), REASON.UNPAIRED],
    ["a 500", (m) => m.ev(EV.HUB_STATUS, { status: 500 }), L.withDetail(REASON.CALL_FAILED, "HTTP 500")],
    ["the target gone", (m) => m.ev(EV.SNAPSHOT, { snapshot: snap({ version: 9, targets: [] }) }), REASON.TARGET],
    ["a foreign request", (m) => m.ev(EV.SNAPSHOT, { snapshot: snap({ version: 9, requests: [rq("x", "pending")] }) }), REASON.FOREIGN],
    ["freshness lost", (m) => { m.now = m.c().freshUntil + 1; m.ev(EV.TICK); }, REASON.HUB_LOST]
  ];
  for (const [name, act, reason] of cases) {
    const m = parked();
    act(m);
    assert.equal(m.phase(), PHASE.ENDED, name);
    assert.equal(m.c().reason, reason, name);
    assert.equal(m.c().pauseAt, null, name);
  }
});

test("beats keep a parked conversation fresh", () => {
  const m = parked();
  for (let i = 0; i < 4; i++) {
    m.wait(4000);
    m.ev(EV.BEAT_OK, { startedAt: m.now });
    m.ev(EV.TICK);
  }
  assert.equal(m.phase(), PHASE.PAUSED);
});

test("late results, end and error of the dropped recognizer, and a tapped command, do nothing while parked", () => {
  const m = parked();
  for (const [type, fields] of [[EV.RESULT, { text: "send it", final: true }], [EV.RESULT, { text: "words", final: false }],
    [EV.REC_END, {}], [EV.REC_ERROR, { error: "network" }], [EV.REC_START_FAILED, {}],
    [EV.COMMAND, { command: COMMAND.SEND }], [EV.COMMAND, { command: COMMAND.STOP }]]) {
    assert.deepEqual(m.ev(type, fields), [], type);
    assert.equal(m.phase(), PHASE.PAUSED, type);
  }
  assert.equal(m.c().draft, "hello");
  assert.equal(m.count(FX.TICKET), 0);
});

test("send it after a resume sends only the kept draft", () => {
  const m = parked();
  m.wait(5000);
  m.resume();
  m.say("send it");
  assert.equal(m.phase(), PHASE.SENDING);
  m.ev(EV.TICKET_OK, { ticket: "t1" });
  assert.deepEqual(find(m.log, FX.SEND).map((f) => f.text), ["hello"]);
  assert.equal(m.count(FX.TICKET), 1);
});

test("a second pause while parked with nothing waiting changes nothing", () => {
  const m = parked();
  const before = m.c();
  m.pause();
  assert.equal(m.phase(), PHASE.PAUSED);
  assert.equal(m.c().pauseAt, before.pauseAt);
  assert.equal(m.count(FX.LISTEN), 1);
});
