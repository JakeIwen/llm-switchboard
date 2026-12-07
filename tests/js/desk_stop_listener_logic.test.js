"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { matches, suspension, SUSPEND, TERMINAL } = require("../../llm_switchboard/desk/static/stop_listener_logic.js");

for (const [words, expected] of [["stop it", true], ["Please, STOP IT! Now.", true], ["  stop\t IT ", true],
  ["stop its", false], ["nonstop it", false], ["stop. it's", false], ["stop italic", false], ["stopping it", false]]) {
  test(`stop listener word boundaries: ${words}`, () => assert.equal(matches(words), expected));
}

function evidence(type, overrides) {
  return { type, startedAt: 0, sessionAt: 100, estimate: 4000, hadSession: true, now: 500, open: true, ...overrides };
}

test("only an uncommanded long reply cut before a quarter of its estimate is suspicious", () => {
  assert.equal(suspension(evidence(TERMINAL.END, { now: 999 })), SUSPEND.CUT);
  assert.equal(suspension(evidence(TERMINAL.END, { now: 1000 })), null);
  assert.equal(suspension(evidence(TERMINAL.END, { estimate: 2999 })), null);
  assert.equal(suspension(evidence(TERMINAL.END, { estimate: 3000 })), SUSPEND.CUT);
});

test("an outside error is suspicious during or near a listening session", () => {
  assert.equal(suspension(evidence(TERMINAL.ERROR, { now: 5000 })), SUSPEND.CUT);
  assert.equal(suspension(evidence(TERMINAL.ERROR, { open: false, now: 1600 })), SUSPEND.CUT);
  assert.equal(suspension(evidence(TERMINAL.ERROR, { open: false, now: 1601 })), null);
});

for (const type of Object.values(TERMINAL)) {
  test(`${type}: the listener is not blamed without listening or for page-caused sound`, () => {
    assert.equal(suspension(evidence(type, { hadSession: false })), null);
    assert.equal(suspension(evidence(type, { pageCaused: true })), null);
    assert.notEqual(suspension(evidence(type)), null);
  });
}
