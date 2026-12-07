"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { snap, target, rq, L } = require("./page_harness.js");
const Drive = require("../../llm_switchboard/desk/static/drive_logic.js");
const { ACTION } = Drive;

const start = { recognizer: true, voice: true, canStart: true, tapSending: false };
const lock = { lock_id: "k", earlier_run: true };
const heard = () => false, unheard = (r) => !!r.reply;
function tile(over, requests = [], check = unheard, playing = null, page = null) {
  const t = target("s1", over);
  return Drive.tile(t, snap({ targets: [t], requests }), page, check, playing);
}

test("Drive status precedence and evidence independent of action", () => {
  const waiting = rq("r1", "answered", "reply"), pending = rq("r2", "pending");
  const play = tile({ lock }, [waiting, pending]);
  assert.equal(play.action, ACTION.PLAY);
  assert.equal(play.status, "Reply waiting");
  assert.equal(play.evidence, "Unknown (earlier hub run) — Open Desk to check or clear");
  assert.deepEqual(JSON.parse(play.binding), [ACTION.PLAY, "pi", "s1", 3, "e1", "r1"]);
  const stop = tile({ blocked_by_session_id: "other-session" }, [waiting], unheard, { host: "pi", session_id: "s1", requestId: "r0" });
  assert.equal(stop.action, ACTION.STOP);
  assert.equal(stop.status, L.PHRASES[L.EV.STOP_REPLY]);
  assert.match(stop.evidence, /^Busy on other-se — Open Desk/);
  assert.equal(tile({ lock }, [pending]).status, "Locked");
  assert.equal(tile({}, [pending]).status, "Request outstanding");
  assert.match(tile({ enrolled: false }).status, /^Unavailable: /);
  assert.equal(tile({}, [waiting], heard).status, "Tap to talk");
  assert.equal(tile({}, [], heard, null, L.BLOCKER.NO_VOICE).status, "Unavailable");
  assert.equal(tile({}, [waiting, rq("older", "answered", "oldest")]).reply.request_id, "older");
});

test("Drive tile collision detail and binding distinguish the target, epoch and generation", () => {
  const a = target("s1", { label: "same", cwd: "/one", launch_id: "keep" });
  const b = target("s1", { host: "mac", label: "same", cwd: "/two", generation: 4 });
  const before = snap({ epoch: "e2", targets: [a, b] });
  const row = Drive.tile(a, before, null, heard);
  assert.equal(row.detail, "/one · s1 · Temporary conversation");
  assert.equal(Drive.tile(b, before, null, heard).detail, "/two · s1");
  assert.notEqual(row.binding, Drive.tile(b, before, null, heard).binding);
  assert.notEqual(row.binding, Drive.tile(a, { ...before, epoch: "e3" }, null, heard).binding);
});

test("Drive checks each switch blocker but a tap's lifetime evidence is not one", () => {
  const keys = ["draft", "review", "dictating", "settings", "confirmation", "sending", "clearing", "acknowledging", "clearUnknown", "ackUnknown", "sound"];
  const reasons = keys.map((key) => Drive.switchBlocker({ [key]: true }));
  assert.equal(new Set(reasons).size, keys.length);
  assert.ok(reasons.every(Boolean));
  assert.equal(Drive.switchBlocker({ tapUnknown: true, handedOff: true }), null);
  assert.equal(Drive.pageBlocker(snap(), start), null);
  for (const [opts, reason] of [[{ recognizer: false }, L.BLOCKER.NO_RECOGNIZER], [{ voice: false }, L.BLOCKER.NO_VOICE],
    [{ tapSending: true }, L.BLOCKER.TAP_SEND], [{ canStart: false }, L.BLOCKER.NOT_QUIET]]) {
    assert.equal(Drive.pageBlocker(snap(), { ...start, ...opts }), reason);
  }
  assert.equal(Drive.pageBlocker(snap({ sends_enabled: false }), start), L.BLOCKER.SENDS_OFF);
  assert.equal(Drive.pageBlocker(snap({ voice_confirm_enabled: false }), start), L.BLOCKER.VOICE_OFF);
});

test("auto-close requires an ordinary reason and no unresolved current send", () => {
  for (const reason of [L.REASON.END_TAPPED, L.REASON.STOPPED, L.REASON.IDLE]) {
    assert.equal(Drive.ordinaryEnd({ phase: L.PHASE.ENDED, reason, ownUnresolved: false }), true);
    assert.equal(Drive.ordinaryEnd({ phase: L.PHASE.ENDED, reason, ownUnresolved: true }), false);
  }
  for (const reason of Object.values(L.REASON).filter((r) => ![L.REASON.END_TAPPED, L.REASON.STOPPED, L.REASON.IDLE].includes(r))) {
    assert.equal(Drive.ordinaryEnd({ phase: L.PHASE.ENDED, reason }), false, reason);
  }
  assert.equal(Drive.ordinaryEnd({ phase: L.PHASE.LISTENING, reason: L.REASON.IDLE }), false);
});
