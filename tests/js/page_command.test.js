// Terminal commands on the real page (page_harness.js): the Review for a "/"
// draft, the tracked sender (recorded before its POST, never retried, looked
// up every 2 s), the frozen result panel, the unresolved record kept across a
// reload in localStorage (and in memory only when storage fails), and a 412
// after hand-off. Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { settle, page, snap, target, paired } = require("./page_harness.js");
const T = require("../../llm_switchboard/desk/static/terminal_logic.js");
const R = require("../../llm_switchboard/desk/static/page_retire.js");

const TICKET = "/desk/api/ticket";
const CMD = "/desk/api/command";
const OP = "/desk/api/command/op";
const POLL = "/desk/api/state?after=";
const keyFor = (token) => "desk-command-ops:" + createHash("sha256").update(token).digest("hex");
const KEY = keyFor("tok");
const STALE = { error: "stale page" };
const HEX = /^[0-9a-f]{32}$/;
const OPTS = { randomIds: true, fakeClock: true };

const testid = (h, id, root) => (root || h.$("command-ops")).all((k) => k.getAttribute("data-testid") === id);
const panels = (h) => testid(h, "command-op");
const headline = (h, n) => testid(h, "command-headline", panels(h)[n || 0])[0].textContent;
const stored = (h) => (h.store[KEY] ? JSON.parse(h.store[KEY]) : []);

// A draft typed and reviewed: its ticket answered, Review tapped.
async function review(h, text) {
  h.$("draft").value = text;
  h.$("draft").dispatch("input");
  await h.answer(TICKET, 200, { ticket: "t" + h.all(TICKET).length });
  h.$("review-btn").click();
  await settle();
}

// A command through Run command, its POST left open.
async function run(h, text) {
  await review(h, text || "/clear");
  assert.equal(h.$("send-btn").disabled, false);
  h.$("send-btn").click();
  await settle();
  const post = h.pending(CMD)[0];
  assert.ok(post, "no command POST");
  return post;
}

const pairedOn = (first, opts) => paired(first || snap({ run_id: "run1" }), Object.assign({}, OPTS, opts));
const warned = (h) => {
  assert.equal(h.reloads, 0);
  assert.equal(h.$("banner-retired").hidden, false);
  assert.equal(h.$("retired-text").textContent, R.WARNING);
};

test("a /clear draft is reviewed as a command: where it runs and Run command, not a text refusal", async () => {
  const h = await pairedOn();
  await review(h, "/Clear");
  assert.equal(h.$("review-run").hidden, false);
  assert.equal(h.$("review-run").textContent, "Run in label s1's terminal");
  assert.equal(h.$("send-btn").textContent, "Run command");
  assert.equal(h.$("send-btn").hidden, false);
  assert.equal(h.$("send-btn").disabled, false);
  assert.equal(h.$("review-problem").hidden, true);
  assert.equal(h.$("review-expansion").hidden, true);
});

test("a message draft is unchanged: Send, no command lines; + and ! stay refused", async () => {
  const h = await pairedOn();
  await review(h, "hello");
  assert.equal(h.$("send-btn").textContent, "Send");
  assert.equal(h.$("review-run").hidden, true);
  h.$("edit-btn").click();
  h.$("draft").value = "+cp";
  h.$("review-btn").click();
  await settle();
  assert.equal(h.$("review-problem").textContent, "This text cannot be sent: starts with a command character.");
  assert.equal(h.$("send-btn").disabled, true);
});

test("a refused command shows the review problem and cannot run", async () => {
  const h = await pairedOn();
  await review(h, "/help");
  assert.equal(h.$("review-problem").hidden, false);
  assert.equal(h.$("review-problem").textContent, "This text cannot be sent: not on the list.");
  assert.equal(h.$("send-btn").disabled, true);
  h.$("send-btn").click();
  await settle();
  assert.equal(h.all(CMD).length, 0);
});

test("/m and /e show the commands they expand into", async () => {
  const h = await pairedOn();
  await review(h, "/e l");
  assert.equal(h.$("review-expansion").hidden, false);
  assert.equal(h.$("review-expansion").textContent, "runs /effort low");
  h.$("edit-btn").click();
  h.$("draft").value = "/m hl";
  h.$("review-btn").click();
  await settle();
  assert.equal(h.$("review-expansion").textContent, "runs /model (resolved on the Pi), then /effort low");
});

test("a Mac target shows the hint and no Run button, whatever the draft", async () => {
  const mac = target("m1", { host: "mac", label: "mac session" });
  const h = await pairedOn(snap({ run_id: "run1", targets: [target("s1"), mac] }));
  h.target("m1").click();
  await settle();
  await review(h, "/clear");
  assert.equal(h.$("review-run").textContent, "Terminal commands are only available for Pi sessions");
  assert.equal(h.$("send-btn").hidden, true);
  h.$("edit-btn").click();
  h.$("draft").value = "/help";
  h.$("review-btn").click();
  await settle();
  assert.equal(h.$("send-btn").hidden, true);
  assert.equal(h.$("review-run").textContent, "Terminal commands are only available for Pi sessions");
  assert.equal(h.all(CMD).length, 0);
});

test("the op is recorded as unresolved before its POST, without the text", async () => {
  const h = await pairedOn();
  const post = await run(h, "/compact keep the API notes");
  assert.deepEqual(post.body, { ticket: post.body.ticket, text: "/compact keep the API notes", op_id: post.body.op_id });
  assert.match(post.body.op_id, HEX);
  assert.match(post.auth, /^Bearer tok\.act\d+$/);
  const [rec] = stored(h);
  assert.deepEqual(Object.keys(rec).sort(), ["generation", "op_id", "run_id", "sent_at_ms", "target_label"]);
  assert.equal(rec.op_id, post.body.op_id);
  assert.equal(rec.run_id, "run1");
  assert.equal(rec.target_label, "label s1");
  assert.equal(rec.generation, 3);
  assert.doesNotMatch(h.store[KEY], /compact|notes/);
  // The review closed and the panel shows it running, frozen to the label.
  assert.equal(h.$("review").hidden, true);
  assert.equal(headline(h), "Running…");
  assert.equal(testid(h, "command-title")[0].textContent, "Command in label s1's terminal");
});

test("ran: the panel settles, the record goes, the draft clears; the POST was never retried", async () => {
  const h = await pairedOn();
  await run(h, "/clear");
  assert.equal(h.$("draft").value, "/clear", "the draft stays until ran");
  const body = h.pending(CMD)[0].body;
  await h.answer(CMD, 200, { op_id: body.op_id, run_id: "run1", state: "ran", note: "conversation changed", steps: [] });
  assert.equal(headline(h), "Finished running.");
  assert.deepEqual(stored(h), []);
  assert.equal(h.store[KEY], undefined);
  assert.equal(h.$("draft").value, "");
  assert.equal(testid(h, "command-after-clear").length, 1);
  await h.advance(60000);
  assert.equal(h.all(CMD).length, 1);
  assert.equal(h.all(OP).length, 0, "a final state needs no lookups");
});

test("a late ran does not clear the same text typed again or a new Review of it", async () => {
  for (const interaction of ["edit", "review"]) {
    const h = await pairedOn();
    const post = await run(h, "/compact original notes");
    if (interaction === "edit") {
      h.$("draft").value += "!";
      h.$("draft").dispatch("input");
      h.$("draft").value = post.body.text;
      h.$("draft").dispatch("input");
    } else {
      h.$("review-btn").click(); // Same draft, but a new Review and ticket.
      await h.answer(TICKET, 200, { ticket: "new-review" });
      assert.equal(h.$("review").hidden, false);
    }
    await h.answer(CMD, 200, { op_id: post.body.op_id, state: "ran" });
    assert.equal(headline(h), "Finished running.");
    assert.equal(h.$("draft").value, post.body.text, interaction);
    assert.equal(h.$("review").hidden, interaction !== "review");
  }
});

async function expectLookupAfterPost(status, error) {
  const h = await pairedOn();
  const post = await run(h, "/clear");
  const id = post.body.op_id;
  await h.answer(CMD, status, { error });
  assert.equal(headline(h), "Running…");
  assert.equal(stored(h)[0].op_id, id);
  await h.advance(2000);
  assert.deepEqual(h.pending(OP)[0].body, { op_id: id });
  await h.answer(OP, 200, { op_id: id, run_id: "run1", state: "ran" });
  assert.equal(headline(h), "Finished running.");
  assert.equal(h.all(CMD).length, 1);
}

test("503 try again after submission follows the original op without reposting", async () => {
  await expectLookupAfterPost(503, "try again");
});

test("a readable 503 is not a refusal until same-run lookup proves non-admission", async () => {
  const reason = "can't check the name right now";
  for (const [lookupRun, expected] of [
    ["run1", "Not admitted: " + reason + "."],
    ["run2", "Outcome unknown; look at the terminal"]
  ]) {
    const h = await pairedOn();
    const post = await run(h, "/rename New title");
    await h.answer(CMD, 503, { error: reason });
    assert.equal(headline(h), "Running…");
    assert.equal(stored(h)[0].op_id, post.body.op_id);
    assert.ok(!h.store[KEY].includes(reason), "the reason stays in memory only");
    await h.advance(2000);
    assert.deepEqual(h.pending(OP)[0].body, { op_id: post.body.op_id });
    await h.answer(OP, 503, { error: "busy, retry" });
    assert.equal(headline(h), "Running…");
    await h.advance(2000);
    await h.answer(OP, 200, { state: "no record", run_id: lookupRun });
    assert.equal(headline(h), expected);
    assert.equal(h.$("draft").value, "/rename New title");
    assert.equal(h.all(CMD).length, 1);
    assert.deepEqual(stored(h), []);
  }
});

test("409 command already seen follows the original op without reposting", async () => {
  await expectLookupAfterPost(409, "command already seen");
});

test("409 duplicate rename title remains a readable refusal", async () => {
  const h = await pairedOn();
  await run(h, "/rename Taken");
  const reason = "/repo already has a session named “Taken”; pick another name.";
  await h.answer(CMD, 409, { error: reason });
  assert.ok(headline(h).startsWith("Not run: " + reason));
  assert.equal(h.$("draft").value, "/rename Taken");
  await h.advance(2000);
  assert.equal(h.all(OP).length, 0);
  assert.deepEqual(stored(h), []);
});

test("a non-final state is followed by lookups every 2 s, each bounded at 5 s, until final", async () => {
  const h = await pairedOn();
  await run(h, "/clear");
  const id = h.pending(CMD)[0].body.op_id;
  await h.answer(CMD, 200, { op_id: id, run_id: "run1", state: "sent" });
  const answeredAt = h.t;
  assert.equal(h.all(OP).length, 0);
  await h.advance(1999);
  assert.equal(h.all(OP).length, 0);
  await h.advance(1);
  const first = h.all(OP)[0];
  assert.deepEqual(first.body, { op_id: id });
  assert.equal(first.at, answeredAt + 2000);
  // Unanswered: aborted at 5 s, the next one 2 s after that.
  await h.advance(5000);
  assert.equal(first.aborted, true);
  assert.equal(h.all(OP).length, 1);
  await h.advance(2000);
  assert.equal(h.all(OP).length, 2);
  assert.equal(headline(h), "Running…");
  await h.answer(OP, 200, { op_id: id, run_id: "run1", state: "delivered" });
  await h.advance(2000);
  assert.equal(h.all(OP).length, 3);
  await h.answer(OP, 200, { op_id: id, run_id: "run1", state: "declined", reason: "Claude was working" });
  assert.match(headline(h), /^A command is refused when Claude was working when the desk notice reached the session/);
  assert.equal(h.$("draft").value, "/clear", "the draft stays unless it ran");
  await h.advance(60000);
  assert.equal(h.all(OP).length, 3);
  assert.deepEqual(stored(h), []);
});

test("a busy retry keeps polling; the POST is bounded at 12 s and its loss is looked up, not re-sent", async () => {
  const h = await pairedOn();
  const post = await run(h, "/clear");
  const id = post.body.op_id;
  await h.advance(12000);
  assert.equal(post.aborted, true);
  assert.equal(headline(h), "Running…");
  await h.advance(2000);
  await h.answer(OP, 503, { error: "busy, retry" });
  await h.advance(2000);
  await h.answer(OP, 200, { op_id: id, run_id: "run1", state: "ran", steps: [] });
  assert.equal(headline(h), "Finished running.");
  assert.equal(h.all(CMD).length, 1);
});

test("no record in the same run means it was not admitted; in another run it is unknown, not a refusal", async () => {
  for (const [lookupRun, words] of [["run1", "Not admitted."], ["run2", "Outcome unknown; look at the terminal"]]) {
    const h = await pairedOn();
    const post = await run(h, "/clear");
    post.fail();
    await settle();
    await h.advance(2000);
    await h.answer(OP, 200, { state: "no record", run_id: lookupRun });
    assert.equal(headline(h), words);
    assert.deepEqual(stored(h), []);
  }
  // An unknown originating run (no run_id in the snapshot) can't claim a refusal either.
  const h = await pairedOn(snap());
  const post = await run(h, "/clear");
  post.fail();
  await settle();
  await h.advance(2000);
  await h.answer(OP, 200, { state: "no record", run_id: "run1" });
  assert.equal(headline(h), "Outcome unknown; look at the terminal");
});

test("15 minutes after sending, an op the hub can't settle reads unknown and its record goes", async () => {
  const h = await pairedOn();
  const post = await run(h, "/clear");
  post.fail();
  await settle();
  await h.advance(T.LIMITS.GIVE_UP_MS - 1000);
  assert.equal(headline(h), "Running…");
  assert.equal(stored(h).length, 1);
  await h.advance(5000);
  assert.equal(headline(h), "Outcome unknown; look at the terminal");
  assert.deepEqual(stored(h), []);
  const lookups = h.all(OP).length;
  await h.advance(60000);
  assert.equal(h.all(OP).length, lookups, "no lookup after the give-up");
});

test("the last lookup is aborted at the deadline even if the fetch ignores abort", async () => {
  const h = await pairedOn();
  const post = await run(h, "/clear");
  await h.answer(CMD, 200, { state: "sent" });
  await h.advance(T.LIMITS.GIVE_UP_MS - 2000);
  const last = h.pending(OP)[0];
  assert.equal(last.at, post.at + T.LIMITS.GIVE_UP_MS - 2000);
  h.honorAbort = false;
  await h.advance(1999);
  assert.ok(!last.aborted);
  await h.advance(1);
  assert.equal(last.aborted, true);
  assert.equal(headline(h), T.TEXT.UNKNOWN);
  last.answer(200, { state: "ran", op_id: post.body.op_id });
  await settle();
  assert.equal(headline(h), T.TEXT.UNKNOWN);
  assert.equal(h.$("draft").value, "/clear");
});

test("a lookup answer arriving after expiry cannot settle before delayed timers fire", async () => {
  const h = await pairedOn();
  const post = await run(h, "/clear");
  await h.answer(CMD, 200, { state: "sent" });
  await h.advance(2000);
  h.jump(T.LIMITS.GIVE_UP_MS - 2000);
  await h.answer(OP, 200, { state: "ran", op_id: post.body.op_id });
  assert.equal(headline(h), T.TEXT.UNKNOWN);
  assert.deepEqual(stored(h), []);
  assert.equal(h.$("draft").value, "/clear");
});

test("a partial result says what finished and offers no repeat", async () => {
  const h = await pairedOn();
  await run(h, "/m hl");
  const id = h.pending(CMD)[0].body.op_id;
  await h.answer(CMD, 200, { op_id: id, run_id: "run1", state: "partial", required: 2, steps: [
    { command: "model", args: "haiku", status: "finished" }, { command: "effort", args: "low", status: "did not run" }] });
  const text = panels(h)[0].textContent;
  assert.match(text, /1 of 2 steps finished/);
  assert.match(text, /\/model haiku finished; \/effort low did not run/);
  assert.doesNotMatch(text, /safe|repeat|again|retry/i);
  assert.equal(h.$("draft").value, "/m hl");
});

test("the panel is frozen to its op: a target or generation change doesn't move it, and its own lookups settle it", async () => {
  const h = await pairedOn(snap({ run_id: "run1", targets: [target("s1"), target("s2")] }));
  h.target("s1").click();
  await settle();
  await run(h, "/clear");
  const id = h.pending(CMD)[0].body.op_id;
  await h.answer(CMD, 200, { op_id: id, run_id: "run1", state: "sent" });
  h.target("s2").click();
  await settle();
  await h.answer(POLL, 200, snap({ run_id: "run1", targets: [target("s1", { generation: 9 }), target("s2")] }));
  assert.equal(testid(h, "command-title")[0].textContent, "Command in label s1's terminal");
  await h.advance(2000);
  await h.answer(OP, 200, { op_id: id, run_id: "run1", state: "ran", note: "conversation changed", steps: [] });
  assert.equal(headline(h), "Finished running.");
  assert.equal(testid(h, "command-title")[0].textContent, "Command in label s1's terminal");
  assert.equal(testid(h, "command-after-clear").length, 1);
  assert.equal(h.$("draft").value, "", "another target's draft is never the one cleared, and s2's draft was already empty");
  testid(h, "command-after-clear")[0].click();
  assert.equal(h.$("settings").hidden, false);
  testid(h, "command-dismiss")[0].click();
  assert.equal(panels(h).length, 0);
});

test("ran without the observed transition has no After /clear link", async () => {
  const h = await pairedOn();
  await run(h, "/clear");
  await h.answer(CMD, 200, { op_id: h.pending(CMD)[0].body.op_id, run_id: "run1", state: "ran", steps: [] });
  assert.equal(headline(h), "Finished running.");
  assert.equal(testid(h, "command-after-clear").length, 0);
  assert.equal(h.$("draft").value, "", "ran clears the draft");
});

test("/status shows the unavailable-line note with metadata and no After /clear link", async () => {
  const h = await pairedOn();
  await run(h, "/status");
  const output = ["abcd0001", "label s1", "/repo"];
  const note = "status line not visible right now";
  await h.answer(CMD, 200, { state: "ran", output, note });
  assert.equal(headline(h), "Finished running.");
  assert.equal(testid(h, "command-note")[0].textContent, note);
  assert.equal(testid(h, "command-pre")[0].textContent, output.join("\n"));
  assert.equal(testid(h, "command-after-clear").length, 0);
});

test("a second command for the same target waits for the first", async () => {
  const h = await pairedOn();
  await run(h, "/clear");
  await review(h, "/status");
  assert.equal(h.$("send-btn").disabled, true);
  assert.equal(h.$("review-problem").textContent, T.TEXT.RUNNING);
  assert.equal(h.all(CMD).length, 1);
});

test("a 412 on the command POST is not a refusal: the op stays unresolved, the warning shows, nothing is sent", async () => {
  const h = await pairedOn();
  await run(h, "/clear");
  await h.answer(CMD, 412, STALE);
  warned(h);
  assert.equal(stored(h).length, 1, "the record stays for the reload");
  const calls = h.calls.length;
  await h.advance(60000);
  assert.equal(h.calls.length, calls);
  assert.equal(headline(h), "Running…");
});

test("a 412 while lookups run keeps the op unresolved too", async () => {
  const h = await pairedOn();
  await run(h, "/clear");
  const id = h.pending(CMD)[0].body.op_id;
  await h.answer(CMD, 200, { op_id: id, run_id: "run1", state: "sent" });
  await h.advance(2000);
  await h.answer(OP, 412, STALE);
  warned(h);
  assert.equal(stored(h)[0].op_id, id);
});

test("after a reload the stored op is looked up again by the re-activated token, in a frozen panel", async () => {
  const first = await pairedOn();
  await run(first, "/clear");
  const id = first.pending(CMD)[0].body.op_id;
  await first.answer(CMD, 412, STALE);
  warned(first);
  const second = page(Object.assign({}, OPTS, { stored: Object.assign({}, first.store) }));
  await settle();
  const lookup = second.pending(OP)[0];
  assert.ok(lookup, "no lookup after activation");
  assert.deepEqual(lookup.body, { op_id: id });
  assert.match(lookup.auth, /^Bearer tok\.act\d+$/);
  assert.equal(testid(second, "command-title")[0].textContent, "Earlier command in label s1's terminal");
  assert.equal(testid(second, "command-text").length, 0, "the text was never kept");
  await second.answer(OP, 200, { op_id: id, run_id: "run1", state: "ran", steps: [] });
  assert.equal(headline(second), "Finished running.");
  assert.equal(second.store[KEY], undefined);
});

test("without Web Locks, working storage cannot recover or overwrite another pairing's ops", async () => {
  const previous = JSON.stringify([{ op_id: "c".repeat(32), run_id: "run1", target_label: "old pairing",
    generation: 3, sent_at_ms: 0 }]);
  const original = { "desk.token": "tok", [KEY]: previous, "desk-command-ops": previous };
  const h = page(Object.assign({}, OPTS, { noLocks: true, stored: original }));
  h.claimToken = "memory-only";
  await settle();
  await h.advance(2000);
  await h.answer("/desk/api/state", 200, snap({ run_id: "run1" }));
  assert.equal(h.all(OP).length, 0);
  assert.equal(panels(h).length, 0);
  const post = await run(h, "/status");
  await h.answer(CMD, 503, { error: "try again" });
  assert.deepEqual(h.store, original);
  await h.advance(2000);
  await h.answer(OP, 200, { state: "ran", op_id: post.body.op_id });
  assert.equal(headline(h), "Finished running.");
  assert.deepEqual(h.store, original);
});

test("a different persisted pairing only recovers and changes its own records", async () => {
  const first = await pairedOn();
  await run(first, "/clear");
  const h = await pairedOn(null, { stored: Object.assign({}, first.store, { "desk.token": "different" }) });
  assert.equal(h.all(OP).length, 0);
  assert.equal(panels(h).length, 0);
  const post = await run(h, "/status");
  assert.equal(stored(h)[0].op_id, stored(first)[0].op_id);
  assert.equal(JSON.parse(h.store[keyFor("different")])[0].op_id, post.body.op_id);
  await h.answer(CMD, 401, { error: "unauthorized" });
  assert.equal(h.store[KEY], first.store[KEY]);
  assert.equal(h.store[keyFor("different")], undefined);
});

test("without a persisted token, a page holding the Web Lock only uses memory for its ops", async () => {
  const h = await pairedOn();
  delete h.store["desk.token"];
  const post = await run(h, "/status");
  assert.deepEqual(h.store, {});
  await h.answer(CMD, 412, STALE);
  warned(h);
  assert.deepEqual(h.store, {});
});

test("a stored op already 15 minutes old is shown unknown once and dropped without a lookup", async () => {
  const rec = { op_id: "c".repeat(32), run_id: "run1", target_label: "old", generation: 1, sent_at_ms: 1 };
  const h = page({ stored: { "desk.token": "tok", [KEY]: JSON.stringify([rec, { op_id: "bad" }]) } });
  await settle();
  assert.equal(h.all(OP).length, 0);
  assert.equal(headline(h), "Outcome unknown; look at the terminal");
  assert.equal(h.store[KEY], undefined);
});

test("a hub that no longer knows the token ends its ops: a 401 clears the panels and the record", async () => {
  const h = await pairedOn();
  await run(h, "/clear");
  assert.equal(stored(h).length, 1);
  await h.answer(CMD, 401, { error: "unauthorized" });
  assert.equal(panels(h).length, 0);
  assert.equal(h.store[KEY], undefined);
});

test("a 401 on first activation clears only the revoked pairing's stored command records", async () => {
  const first = await pairedOn();
  await run(first, "/clear");
  assert.equal(stored(first).length, 1);
  const other = keyFor("different");
  const otherRecords = JSON.stringify([{ op_id: "c".repeat(32), run_id: "run1", target_label: "other pairing",
    generation: 3, sent_at_ms: 0 }]);
  const h = page(Object.assign({}, OPTS, { manualActivation: true,
    stored: Object.assign({}, first.store, { [other]: otherRecords }) }));
  await settle();
  assert.equal(h.pending("/desk/api/activation")[0].auth, "Bearer tok");
  await h.answer("/desk/api/activation", 401, { error: "unauthorized" });
  assert.deepEqual(h.store, { [other]: otherRecords });
  assert.equal(h.all(OP).length, 0);
  assert.equal(h.all("/desk/api/activate").length, 0);
  assert.equal(h.$("pairing").hidden, false);
});

test("with storage failing the op is kept in memory only: it still settles, and a 412 still warns", async () => {
  const h = await pairedOn();
  h.storageThrows.set = true;
  h.storageThrows.get = true;
  await run(h, "/clear");
  assert.equal(h.store[KEY], undefined, "nothing reached storage");
  const id = h.pending(CMD)[0].body.op_id;
  await h.answer(CMD, 200, { op_id: id, run_id: "run1", state: "sent" });
  await h.advance(2000);
  await h.answer(OP, 200, { op_id: id, run_id: "run1", state: "delivered" });
  await h.advance(2000);
  await h.answer(OP, 412, STALE);
  warned(h);
});

test("memory-only from the start (no localStorage at all): the op runs and settles", async () => {
  const h = page(Object.assign({ noLocks: true }, OPTS));
  h.storageThrows.access = true;
  await settle();
  await h.advance(2000);
  await h.answer(POLL, 200, snap({ run_id: "run1" })).catch(async () => { await h.answer("/desk/api/state", 200, snap({ run_id: "run1" })); });
  await run(h, "/clear");
  const id = h.pending(CMD)[0].body.op_id;
  await h.answer(CMD, 200, { op_id: id, run_id: "run1", state: "ran", steps: [] });
  assert.equal(headline(h), "Finished running.");
  assert.deepEqual(h.store, {});
});

test("a command's status lines reach the page's gate and its 412 is the command sender's own answer", async () => {
  const h = await pairedOn();
  await run(h, "/status");
  const id = h.pending(CMD)[0].body.op_id;
  await h.answer(CMD, 200, { op_id: id, run_id: "run1", state: "ran", output: ["Model: haiku", "Effort: low"] });
  const pre = testid(h, "command-pre");
  assert.equal(pre.length, 1);
  assert.equal(pre[0].textContent, "Model: haiku\nEffort: low");
  // Settled: a later 412 reloads, nothing unresolved.
  await h.answer(POLL, 412, STALE);
  assert.equal(h.reloads, 1);
});

test("ids differ per command and are 32 lowercase hex", async () => {
  const h = await pairedOn(snap({ run_id: "run1", targets: [target("s1"), target("s2")] }));
  h.target("s1").click();
  await settle();
  await run(h, "/clear");
  h.target("s2").click();
  await settle();
  await run(h, "/clear");
  const ids = h.all(CMD).map((c) => c.body.op_id);
  assert.equal(ids.length, 2);
  ids.forEach((id) => assert.match(id, HEX));
  assert.notEqual(ids[0], ids[1]);
  assert.equal(stored(h).length, 2);
});
