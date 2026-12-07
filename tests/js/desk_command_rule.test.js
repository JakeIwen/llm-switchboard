// static/command_rule.js against the cases desk-mod/runner/hooks/command_rule_cases.json,
// the table command_rule.py and the runner's hooks run too. Run by
// tests/test_desk_hosts_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const ROOT = path.join(__dirname, "..", "..");
const R = require(path.join(ROOT, "llm_switchboard", "desk", "static", "command_rule.js"));
const CASES = JSON.parse(fs.readFileSync(path.join(ROOT, "desk-mod", "runner", "hooks", "command_rule_cases.json"), "utf8"));

test("every parse case: the same command or the same refusal as the Python rule", () => {
  assert.ok(CASES.parse.length > 40);
  for (const row of CASES.parse) {
    const got = R.parseCommand(row.text);
    const label = JSON.stringify(row.text.slice(0, 40));
    if (row.expected.reason !== undefined) {
      assert.deepEqual(got, { reason: row.expected.reason }, label);
    } else {
      assert.deepEqual(got, row.expected, label);
    }
  }
});

test("every resolver case: the line shape the runner reads", () => {
  assert.ok(CASES.resolver.length > 10);
  for (const row of CASES.resolver) {
    assert.deepEqual(R.validateResolverOutput(row.spec, row.stdout), row.expected, JSON.stringify(row));
  }
});

test("the tablet's capitalized first letter is the same command", () => {
  assert.deepEqual(R.parseCommand("/Clear"), R.parseCommand("/clear"));
  assert.deepEqual(R.parseCommand("/Effort high").arg, "high");
});

test("expanded steps: the shortcut's built-ins in order, an unresolved model has no args", () => {
  assert.deepEqual(R.expectedSteps(R.parseCommand("/e l")), [{ command: "effort", args: "low" }]);
  assert.deepEqual(R.expectedSteps(R.parseCommand("/m hl")), [
    { command: "model", args: null }, { command: "effort", args: "low" }]);
  assert.deepEqual(R.expectedSteps(R.parseCommand("/m h")), [{ command: "model", args: null }]);
  assert.deepEqual(R.expectedSteps(R.parseCommand("/m hm"), "haiku")[0], { command: "model", args: "haiku" });
  assert.deepEqual(R.expectedSteps(R.parseCommand("/status")), []);
  assert.deepEqual(R.expectedSteps(R.parseCommand("/compact keep API")), [{ command: "compact", args: "keep API" }]);
});
