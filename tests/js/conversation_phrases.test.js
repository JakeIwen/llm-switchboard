"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const L = require("../../llm_switchboard/desk/static/conversation_logic.js");

// A one-word keyphrase would fire on ordinary speech and mislead the person
// reading the button that shows it; every spoken command is at least two words.
test("every spoken phrase is at least two words", () => {
  for (const [key, phrase] of Object.entries(L.PHRASES)) {
    assert.ok(phrase.trim().split(/\s+/).length >= 2, `${key}: ${JSON.stringify(phrase)}`);
  }
});

test("every alternate spelling is at least two words and belongs to a command", () => {
  for (const [cmd, list] of Object.entries(L.PHRASE_ALTERNATES)) {
    assert.ok(Object.values(L.COMMAND).includes(cmd), cmd);
    for (const phrase of list) assert.ok(phrase.trim().split(/\s+/).length >= 2, `${cmd}: ${JSON.stringify(phrase)}`);
  }
});

test("the recognizer's other spelling mutes too; the old and partial words are dictation", () => {
  assert.equal(L.command("Mute the mike."), L.COMMAND.PAUSE);
  assert.equal(L.command("mute the mic"), L.COMMAND.PAUSE);
  assert.equal(L.command("mute"), null);
  assert.equal(L.command("mute the mic please"), null);
  assert.equal(L.command("please mute the mike"), null);
  assert.equal(L.command("pause listening"), null);
});
