// Mirror of llm_switchboard/desk/command_rule.py; both run
// desk-mod/runner/hooks/command_rule_cases.json. Pure, no DOM. The name is
// matched case-insensitively because the tablet capitalizes a draft's first
// letter ("/Clear").
(function (root) {
  "use strict";

  var Rule = root.DeskTextRule || require("./text_rule.js");

  var MAX_COMPACT_LENGTH = 400;
  var MAX_TITLE_LENGTH = 120;
  var EFFORT_LETTERS = Object.freeze({ l: "low", m: "medium", h: "high", x: "xhigh", M: "max" });
  var EFFORT_LEVELS = Object.freeze(["low", "medium", "high", "xhigh", "max", "auto"]);
  var MODEL = /^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,63}$/;
  var MODEL_SPEC = /^[a-z][lmhxM]?$/;
  var PRINTABLE_ASCII = /^[ -~]*$/;

  // Refusal words, one each (refusals.py).
  var REFUSAL = Object.freeze({
    EMPTY: "empty",
    NOT_LISTED: "not on the list",
    ARGUMENT_REQUIRED: "command needs an argument",
    ARGUMENT_UNEXPECTED: "command takes no argument",
    ARGUMENT_INVALID: "invalid command argument",
    SINGLE_ASCII_LINE: "command must be one printable ASCII line",
    MODEL_ULTRA: "m: Claude has no ultra effort; M is max.",
    EFFORT_ULTRA: "e: Claude has no ultra effort; M is max."
  });

  var NAME = Object.freeze({
    CLEAR: "clear", COMPACT: "compact", MODEL: "model", EFFORT: "effort", M: "m", E: "e", RENAME: "rename",
    STATUS: "status"
  });

  var NONE = "none", OPTIONAL = "optional", REQUIRED = "required";

  function isLevel(arg) { return EFFORT_LEVELS.indexOf(arg) !== -1; }

  // name -> {argument, valid(arg)}
  var COMMANDS = Object.freeze((function () {
    var rules = {};
    rules[NAME.CLEAR] = { argument: NONE, valid: Boolean };
    rules[NAME.COMPACT] = { argument: OPTIONAL, valid: function (a) { return a.length <= MAX_COMPACT_LENGTH; } };
    rules[NAME.MODEL] = { argument: REQUIRED, valid: function (a) { return MODEL.test(a); } };
    rules[NAME.EFFORT] = { argument: REQUIRED, valid: isLevel };
    rules[NAME.M] = { argument: REQUIRED, valid: function (a) { return MODEL_SPEC.test(a); } };
    rules[NAME.E] = { argument: REQUIRED, valid: function (a) { return Object.prototype.hasOwnProperty.call(EFFORT_LETTERS, a); } };
    rules[NAME.RENAME] = { argument: REQUIRED, valid: function (a) { return a.length <= MAX_TITLE_LENGTH; } };
    rules[NAME.STATUS] = { argument: NONE, valid: Boolean };
    return rules;
  })());

  function has(name) { return Object.prototype.hasOwnProperty.call(COMMANDS, name); }

  function refusal(reason) { return { reason: reason }; }

  function parsed(name, arg) {
    return { name: name, arg: arg, required: name === NAME.M && arg.length === 2 ? 2 : 1 };
  }

  // The text is printable ASCII here, so Python's whitespace split is a split on spaces.
  function cleanTitle(arg) { return arg.split(" ").filter(Boolean).join(" "); }

  // A name and exact argument already split (no trim): {name, arg, required} or {reason}.
  function validateArgument(name, arg) {
    if (typeof name !== "string" || !has(name)) return refusal(REFUSAL.NOT_LISTED);
    if (typeof arg !== "string" || !PRINTABLE_ASCII.test(arg)) return refusal(REFUSAL.SINGLE_ASCII_LINE);
    var rule = COMMANDS[name];
    if (arg !== arg.replace(/^ +| +$/g, "")) return refusal(REFUSAL.ARGUMENT_INVALID);
    if (!arg && rule.argument === REQUIRED) return refusal(REFUSAL.ARGUMENT_REQUIRED);
    if (arg && rule.argument === NONE) return refusal(REFUSAL.ARGUMENT_UNEXPECTED);
    if (name === NAME.M && /^[a-z]U$/.test(arg)) return refusal(REFUSAL.MODEL_ULTRA);
    if (name === NAME.E && arg === "U") return refusal(REFUSAL.EFFORT_ULTRA);
    if (arg && !rule.valid(arg)) return refusal(REFUSAL.ARGUMENT_INVALID);
    if (name === NAME.RENAME) arg = cleanTitle(arg);
    return parsed(name, arg);
  }

  // A Review draft after the same outer normalization as a desk prompt.
  function parseCommand(text) {
    if (typeof text !== "string") return refusal(REFUSAL.EMPTY);
    text = Rule.normalizeText(text);
    if (!text) return refusal(REFUSAL.EMPTY);
    if (!PRINTABLE_ASCII.test(text)) return refusal(REFUSAL.SINGLE_ASCII_LINE);
    if (text.charAt(0) !== "/") return refusal(REFUSAL.NOT_LISTED);
    var rest = text.slice(1), cut = rest.indexOf(" ");
    var name = (cut === -1 ? rest : rest.slice(0, cut)).toLowerCase();
    return validateArgument(name, cut === -1 ? "" : rest.slice(cut + 1));
  }

  // `readSelection`'s line shape plus the built-ins' argument rules:
  // {model, effort} (effort null for a model-only line) or null.
  function validateResolverOutput(spec, stdout) {
    if (typeof spec !== "string" || !MODEL_SPEC.test(spec) || typeof stdout !== "string") return null;
    var lines = stdout.replace(/^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$/g, "").split("\n");
    if (lines.length !== spec.length || !MODEL.test(lines[0])) return null;
    var effort = lines.length === 2 ? lines[1] : null;
    if (effort !== null && !isLevel(effort)) return null;
    return { model: lines[0], effort: effort };
  }

  // The built-in commands a parsed command runs, in order; an `m`'s model is
  // unresolved (args null) until the Pi's resolver ran. `status` has none.
  function expectedSteps(command, resolvedModel) {
    var name = command.name, arg = command.arg;
    if (name === NAME.STATUS) return [];
    if (name === NAME.E) return [{ command: NAME.EFFORT, args: EFFORT_LETTERS[arg] }];
    if (name === NAME.M) {
      var steps = [{ command: NAME.MODEL, args: resolvedModel === undefined ? null : resolvedModel }];
      if (command.required === 2) steps.push({ command: NAME.EFFORT, args: EFFORT_LETTERS[arg.charAt(1)] });
      return steps;
    }
    return [{ command: name, args: arg }];
  }

  var api = {
    NAME: NAME, REFUSAL: REFUSAL, EFFORT_LETTERS: EFFORT_LETTERS, EFFORT_LEVELS: EFFORT_LEVELS,
    parseCommand: parseCommand, validateArgument: validateArgument, validateResolverOutput: validateResolverOutput,
    expectedSteps: expectedSteps
  };
  root.DeskCommandRule = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
