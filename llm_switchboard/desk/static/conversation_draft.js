// Conversation mode's words (docs/voice-desk.md, "Conversation mode"): which
// final results are spoken commands, how the rest joins the draft, whether a
// draft can be sent, and how long an utterance should take. Pure; the
// reducer (conversation_logic.js) uses these and re-exports them.
(function (root) {
  "use strict";

  var Rule = root.DeskTextRule || require("./text_rule.js");
  var V = root.DeskConversationVocabulary || require("./conversation_vocabulary.js");
  var COMMAND = V.COMMAND, LIMITS = V.LIMITS;

  var COMMAND_BY_PHRASE = Object.freeze(Object.fromEntries(Object.values(COMMAND).flatMap(function (cmd) {
    return [V.PHRASES[cmd]].concat(V.PHRASE_ALTERNATES[cmd] || []).map(function (phrase) {
      return [normalizeCommand(phrase), cmd];
    });
  })));
  var SCRATCH_SUFFIX = " " + normalizeCommand(V.PHRASES[COMMAND.SCRATCH]);

  function utf8Bytes(text) { return new TextEncoder().encode(text).length; }

  function normalizeCommand(text, splitPunctuation) {
    return String(text).toLowerCase().replace(/\p{P}/gu, splitPunctuation ? " " : "").replace(/\s+/g, " ").trim();
  }

  function command(text) {
    var norm = normalizeCommand(text);
    if (Object.prototype.hasOwnProperty.call(COMMAND_BY_PHRASE, norm)) return COMMAND_BY_PHRASE[norm];
    // A recognizer may join a thought and its retraction in one final result.
    // Scratch is safe at the end of that result; send still needs its own.
    var words = normalizeCommand(text, true);
    return (" " + words).endsWith(SCRATCH_SUFFIX) ? COMMAND.SCRATCH : null;
  }

  // Appends a final result word for word. A result that would take the
  // draft past the limit clears it all, so no prefix can be sent unnoticed.
  function appendDraft(draft, text) {
    var piece = String(text).trim();
    if (!piece) return { draft: draft, overflow: false };
    var next = draft ? draft + " " + piece : piece;
    if (utf8Bytes(next) > LIMITS.MAX_DRAFT_BYTES) return { draft: "", overflow: true };
    return { draft: next, overflow: false };
  }

  // The hub's text rule (text_rule.js mirrors text_rule.py) plus the voice
  // limit; null when sendable.
  function draftProblem(draft) {
    return Rule.checkText(draft) || (utf8Bytes(draft) > LIMITS.MAX_DRAFT_BYTES ? "too long for a voice send" : null);
  }

  // About 150 words a minute plus a second of start-up. The spike measured
  // about 190 words a minute, so twice this is roughly 2.5 times real speech.
  function estimateMs(text) {
    var words = String(text).trim().split(/\s+/).filter(Boolean).length;
    return 1000 + words * 400;
  }

  var api = {
    normalizeCommand: normalizeCommand, command: command, appendDraft: appendDraft,
    draftProblem: draftProblem, estimateMs: estimateMs
  };
  root.DeskConversationDraft = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
