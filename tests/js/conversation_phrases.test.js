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
