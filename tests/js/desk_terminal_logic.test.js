// static/terminal_logic.js: routing a draft, the Mac hint, the op's states in
// words, the records kept across a reload, and what each answer of the hub
// does to an op. Run by tests/test_desk_hosts_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const STATIC = path.join(__dirname, "..", "..", "llm_switchboard", "desk", "static");
const T = require(path.join(STATIC, "terminal_logic.js"));

const ID = "a".repeat(32);
const op = (over) => Object.assign(T.newOp({ opId: ID, runId: "run1", label: "work", generation: 3,
  key: { host: "pi", session_id: "s1" }, text: "/clear", now: 1000, session: 1 }), over);
const settled = (o, r, kind) => T.apply(o, T.judge(o, r, kind || "lookup"));
const reply = (data, status) => ({ status: status || 200, data });

test("a draft routes by its first character; + and ! are not commands", () => {
  assert.equal(T.isCommandDraft("/clear"), true);
  assert.equal(T.isCommandDraft("  \n/Clear"), true);
  assert.equal(T.isCommandDraft("hello /clear"), false);
  assert.equal(T.isCommandDraft("+cp"), false);
  assert.equal(T.isCommandDraft("!ls"), false);
  assert.equal(T.isCommandDraft(""), false);
});

test("Review: a Pi command is runnable, a refusal is the problem, a Mac target gets the hint and no Run", () => {
  const pi = { host: "pi" }, mac = { host: "mac" };
  const ok = T.reviewOf("/Clear", pi);
  assert.deepEqual([ok.runnable, ok.problem, ok.mac, ok.command.name], [true, null, false, "clear"]);
  assert.equal(T.reviewOf("/help", pi).problem, "not on the list");
  assert.equal(T.reviewOf("/help", pi).runnable, false);
  const onMac = T.reviewOf("/clear", mac);
  assert.deepEqual([onMac.mac, onMac.runnable, onMac.hint], [true, false, "Terminal commands are only available for Pi sessions"]);
  // The hint outranks the draft's own refusal: nothing could run either way.
  assert.equal(T.reviewOf("/help", mac).hint, T.TEXT.MAC_ONLY);
  assert.equal(T.runInText("work"), "Run in work's terminal");
  assert.equal(T.problemText("m: Claude has no ultra effort; M is max."), "This text cannot be sent: m: Claude has no ultra effort; M is max.");
  assert.equal(T.problemText("empty"), "This text cannot be sent: empty.");
});

test("Review shows what /m and /e expand into", () => {
  assert.equal(T.reviewOf("/e l", { host: "pi" }).expansion, "runs /effort low");
  assert.equal(T.reviewOf("/m hl", { host: "pi" }).expansion, "runs /model (resolved on the Pi), then /effort low");
  assert.equal(T.reviewOf("/m h", { host: "pi" }).expansion, "runs /model (resolved on the Pi)");
  assert.equal(T.reviewOf("/clear", { host: "pi" }).expansion, "");
});

test("states in words: running, the busy sentence, the reason, unknown", () => {
  assert.equal(T.describe(op({ state: "sent" })).headline, "Running…");
  assert.equal(T.describe(op()).headline, "Running…");
  const busy = settled(op(), reply({ state: "declined", reason: "Claude was working" }));
  assert.equal(T.describe(busy).headline, "A command is refused when Claude was working when the desk notice reached the session, " +
    "or between then and the command being queued, or when the command waited more than 2 s to run.");
  const other = settled(op(), reply({ state: "declined", reason: "session changed" }));
  assert.equal(T.describe(other).headline, "Not run: session changed.");
  const refused = settled(op(), reply({ state: "refused", reason: "timed out" }));
  assert.equal(T.describe(refused).headline, "Not run: timed out.");
  const unknown = settled(op(), reply({ state: "unknown" }));
  assert.equal(T.describe(unknown).headline, "Outcome unknown; look at the terminal");
  assert.equal(T.describe(settled(op(), reply({ state: "failed", steps: [] }))).tone, "bad");
});

test("every expanded step and its status is shown, with direct text and the diagnostic", () => {
  const o = settled(op(), reply({ state: "partial", required: 2, diagnostic: "resolver took 2 s", steps: [
    { command: "model", args: "haiku", status: "finished", text: "Set model to haiku" },
    { command: "effort", args: "low", status: "did not run" }] }));
  const v = T.describe(o);
  assert.equal(v.steps, "/model haiku finished; /effort low did not run");
  assert.deepEqual(v.pre, ["Set model to haiku"]);
  assert.equal(v.diagnostic, "resolver took 2 s");
  const status = T.describe(settled(op(), reply({ state: "ran", output: ["Model: haiku", "Effort: low"] })));
  assert.deepEqual(status.pre, ["Model: haiku\nEffort: low"]);
  assert.deepEqual(T.describe(settled(op(), reply({ state: "ran", output: "one" }))).pre, ["one"]);
});

test("a partial result counts steps and never claims a change or offers a repeat", () => {
  const o = settled(op(), reply({ state: "partial", required: 2, steps: [
    { command: "model", args: "haiku", status: "finished" }, { command: "effort", args: "low", status: "failed", reason: "TypeError" }] }));
  const v = T.describe(o);
  assert.match(v.headline, /1 of 2 steps finished/);
  assert.doesNotMatch(JSON.stringify(v), /safe|repeat|again|retry|changed to/i);
  assert.doesNotMatch(T.describe(settled(op(), reply({ state: "ran", steps: [] }))).headline, /changed|set to|safe/i);
});

test("a caller failure preserves the finished built-in and confirmed clear, without offering a retry", () => {
  const clear = settled(op({text: "/clear"}), reply({state: "failed", reason: "command caller failed",
    note: "conversation changed", steps: [{command: "clear", status: "finished", reason: "command caller failed"}]}));
  const v = T.describe(clear);
  assert.equal(v.headline, "The built-in finished. Its caller failed. Look at the terminal.");
  assert.equal(v.steps, "/clear finished (its caller failed)");
  assert.equal(v.note, "The conversation in this terminal changed");
  assert.deepEqual(v.link, {kind: "after_clear", text: "After /clear"});
  assert.equal(T.clearsDraft(clear), false);
  assert.doesNotMatch(JSON.stringify(v), /safe|repeat|again|retry/i);
  const partial = settled(op(), reply({state: "partial", required: 2, reason: "command caller failed", steps: [
    {command: "model", status: "finished", reason: "command caller failed"}, {command: "effort", status: "did not run"}]}));
  assert.equal(T.describe(partial).steps, "/model finished (its caller failed); /effort did not run");
});

test("a finished clear step alone can establish caller failure and preserve the confirmed transition", () => {
  const v = T.describe(settled(op({text: "/clear"}), reply({state: "failed", required: 1,
    note: "conversation changed", steps: [{command: "clear", args: "", status: "finished", reason: "command caller failed"}]})));
  assert.equal(v.headline, "The built-in finished. Its caller failed. Look at the terminal.");
  assert.equal(v.steps, "/clear finished (its caller failed)");
  assert.equal(v.note, "The conversation in this terminal changed");
  assert.deepEqual(v.link, {kind: "after_clear", text: "After /clear"});
});

test("the After /clear link and changed-conversation line require a confirmed transition", () => {
  const ran = settled(op(), reply({ state: "ran", note: "conversation changed" }));
  const v = T.describe(ran);
  assert.equal(v.note, "The conversation in this terminal changed");
  assert.deepEqual(v.link, { kind: "after_clear", text: "After /clear" });
  assert.equal(T.describe(settled(op(), reply({ state: "ran" }))).link, null);
  assert.equal(T.describe(settled(op(), reply({ state: "partial", note: "conversation changed" }))).link, null);
  assert.equal(T.describe(settled(op(), reply({ state: "unknown", note: "conversation changed" }))).link, null);
});

test("the panel is its op's own: the label and generation at send time, whatever the target does after", () => {
  const o = op({ label: "work" });
  const before = T.describe(o).title;
  o.key = { host: "pi", session_id: "other" }; // a later selection never rewrites it
  assert.equal(T.describe(o).title, before);
  assert.equal(before, "Command in work's terminal");
  assert.equal(T.describe(T.opFromRecord(T.recordOf(o), 2)).title, "Earlier command in work's terminal");
});

test("a lookup's no record: the same run did not admit it, another run or an unknown one can't say", () => {
  const same = settled(op({ run_id: "run1" }), reply({ state: "no record", run_id: "run1" }));
  assert.equal(T.describe(same).headline, "Not admitted.");
  assert.equal(same.final, true);
  const other = settled(op({ run_id: "run1" }), reply({ state: "no record", run_id: "run2" }));
  assert.equal(T.describe(other).headline, "Outcome unknown; look at the terminal");
  const unknownOrigin = settled(op({ run_id: "" }), reply({ state: "no record", run_id: "run2" }));
  assert.equal(T.describe(unknownOrigin).headline, "Outcome unknown; look at the terminal");
  const bothEmpty = settled(op({ run_id: "" }), reply({ state: "no record", run_id: "" }));
  assert.equal(T.describe(bothEmpty).headline, "Outcome unknown; look at the terminal");
});

test("judging answers: non-final goes on, a final ends, busy retry and lost answers keep polling, a 412 holds", () => {
  assert.equal(T.judge(op(), reply({ state: "sent" }), "post").step, "continue");
  assert.equal(T.judge(op(), reply({ state: "delivered" }), "lookup").step, "continue");
  assert.equal(T.judge(op(), reply({ state: "ran" }), "lookup").step, "final");
  assert.equal(T.judge(op(), reply({ error: "busy, retry" }, 503), "lookup").step, "continue");
  assert.equal(T.judge(op(), null, "lookup").step, "continue");
  assert.equal(T.judge(op(), null, "post").step, "continue");
  assert.equal(T.judge(op(), reply(null), "lookup").step, "continue");
  assert.equal(T.judge(op(), reply({ error: "stale page" }, 412), "post").step, "hold");
  assert.equal(T.judge(op(), reply({ error: "stale page" }, 412), "lookup").step, "hold");
  assert.equal(T.judge(op(), reply({ error: "unauthorized" }, 401), "lookup").step, "hold");
  assert.equal(T.judge(op(), reply({ state: "ran", op_id: "b".repeat(32) }), "lookup").step, "continue", "another op's answer is discarded");
  assert.equal(T.judge(op(), reply({ error: "oops" }, 500), "lookup").step, "continue");
  assert.equal(T.judge(op(), reply({ error: "already looked up" }, 409), "lookup").step, "final");
});

test("a POST refused before the hub reserved anything is final; an answer that can't say is looked up", () => {
  const refused = T.judge(op(), reply({ error: "a terminal command is still running" }, 409), "post");
  assert.equal(refused.step, "final");
  assert.equal(T.describe(T.apply(op(), refused)).headline, "Not run: a terminal command is still running.");
  assert.equal(T.judge(op(), reply({ error: "try again" }, 503), "post").step, "continue");
  assert.equal(T.judge(op(), reply({ error: "boom" }, 500), "post").step, "continue");
  assert.equal(T.judge(op(), reply({ error: "token store unreadable" }, 503), "post").step, "continue");
  assert.equal(T.judge(op(), reply(null, 200), "post").step, "continue");
});

test("polling bounds: a 2 s cadence, 5 s lookups, a 12 s POST, 15 minutes to give up", () => {
  assert.deepEqual([T.LIMITS.LOOKUP_EVERY_MS, T.LIMITS.LOOKUP_TIMEOUT_MS, T.LIMITS.POST_TIMEOUT_MS, T.LIMITS.GIVE_UP_MS],
    [2000, 5000, 12000, 900000]);
  assert.equal(T.giveUpDue(1000, 1000 + 899999), false);
  assert.equal(T.giveUpDue(1000, 1000 + 900000), true);
  const o = T.giveUp(op());
  assert.equal(o.final, true);
  assert.equal(T.describe(o).headline, "Outcome unknown; look at the terminal");
});

test("the stored record has the op's ids, label, generation and send time, never its text or output", () => {
  const o = op({ text: "/compact secret words" });
  assert.deepEqual(T.recordOf(o), { op_id: ID, run_id: "run1", target_label: "work", generation: 3, sent_at_ms: 1000 });
  assert.doesNotMatch(JSON.stringify(T.recordOf(o)), /secret|compact/);
});

test("reading stored records: valid ones only, at most 4, one per id, the old ones split off", () => {
  const rec = (n, at) => ({ op_id: String(n).repeat(32), run_id: "r", target_label: "x", generation: 1, sent_at_ms: at });
  const now = 10 * 60 * 1000 * 10;
  const raw = JSON.stringify([rec(1, now - 1000), rec(2, now - 1000), rec(2, now - 1000), rec(3, now - T.LIMITS.GIVE_UP_MS),
    rec(4, now), rec(5, now), rec(6, now), { op_id: "bad", run_id: "r", target_label: "x", generation: 1, sent_at_ms: 1 },
    { op_id: "7".repeat(32), run_id: 5, target_label: "x", generation: 1, sent_at_ms: 1 }, null, "x"]);
  const got = T.readRecords(raw, now);
  assert.deepEqual(got.live.map((r) => r.op_id[0]), ["1", "2", "4", "5"]);
  assert.deepEqual(got.expired.map((r) => r.op_id[0]), ["3"]);
  assert.deepEqual(T.readRecords("not json", now), { live: [], expired: [] });
  assert.deepEqual(T.readRecords('{"a":1}', now), { live: [], expired: [] });
  assert.deepEqual(T.readRecords(null, now), { live: [], expired: [] });
});

test("a new command needs room and no unsettled op of its target", () => {
  const key = (n) => ({ host: "pi", session_id: "s" + n });
  const ops = [1, 2, 3].map((n) => op({ op_id: String(n).repeat(32), key: key(n) }));
  assert.equal(T.runBlocker(ops, key(9)), "");
  assert.equal(T.runBlocker(ops, key(2)), T.TEXT.RUNNING);
  assert.equal(T.runBlocker(ops.concat(op({ op_id: "4".repeat(32), key: key(4) })), key(9)), T.TEXT.TOO_MANY);
  const done = settled(ops[1], reply({ state: "ran" }));
  assert.equal(T.runBlocker([ops[0], done, ops[2]], key(2)), "");
});

test("only ran clears the draft", () => {
  assert.equal(T.clearsDraft(settled(op(), reply({ state: "ran" }))), true);
  for (const state of ["refused", "partial", "declined", "failed", "unknown"]) {
    assert.equal(T.clearsDraft(settled(op(), reply({ state }))), false, state);
  }
  assert.equal(T.clearsDraft(op()), false);
});
