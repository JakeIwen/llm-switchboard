// Pure decisions for the tablet page's terminal commands (docs/voice-desk.md,
// "Terminal commands"), kept apart from the DOM so node can test them: how a
// draft routes, what Review shows, the unresolved op records the page keeps
// across a reload, how each answer of the hub moves an op, and the words an
// op is shown in. No DOM, no fetch, no storage.
(function (root) {
  "use strict";

  var Rule = root.DeskCommandRule || require("./command_rule.js");
  var TextRule = root.DeskTextRule || require("./text_rule.js");

  var PI = "pi";
  var LIMITS = Object.freeze({
    POST_TIMEOUT_MS: 12000, // the command POST
    LOOKUP_EVERY_MS: 2000, // between one lookup's end and the next
    LOOKUP_TIMEOUT_MS: 5000, // each lookup
    GIVE_UP_MS: 15 * 60 * 1000, // after the POST was sent: the outcome is unknown
    MAX_UNSETTLED: 4, // ops kept unresolved at once (and in storage)
    MAX_PANELS: 8 // result panels on screen, oldest finished one dropped first
  });

  // The hub's op states (command_protocol.CommandOpState) and the two ends a
  // lookup alone can give: the hub did not admit the op in the same run, or it
  // can't say.
  var STATE = Object.freeze({
    PENDING: "pending", SENT: "sent", DELIVERED: "delivered", REFUSED: "refused", RAN: "ran", PARTIAL: "partial",
    DECLINED: "declined", FAILED: "failed", UNKNOWN: "unknown"
  });
  var FINAL = Object.freeze([STATE.REFUSED, STATE.RAN, STATE.PARTIAL, STATE.DECLINED, STATE.FAILED, STATE.UNKNOWN]);
  var NO_RECORD = "no record";
  var BUSY_RETRY = "busy, retry";
  var COMMAND_SEEN = "command already seen";
  var CLAUDE_WORKING = "Claude was working";
  var CALLER_FAILED = "command caller failed";
  var CONVERSATION_CHANGED = "conversation changed";
  var STATUS_NOT_VISIBLE = "status line not visible right now";

  var TEXT = Object.freeze({
    MAC_ONLY: "Terminal commands are only available for Pi sessions",
    RUN: "Run command",
    RUNNING: "Running…",
    UNKNOWN: "Outcome unknown; look at the terminal",
    NOT_ADMITTED: "Not admitted",
    // docs/voice-desk.md: the one sentence for a command refused as busy.
    BUSY: "A command is refused when Claude was working when the desk notice reached the session, or between " +
      "then and the command being queued, or when the command waited more than 2 s to run.",
    CONVERSATION_CHANGED: "The conversation in this terminal changed",
    AFTER_CLEAR: "After /clear",
    TOO_MANY: "Too many commands are still unsettled. Look at their terminals first.",
    COMMANDS_OFF: "Terminal commands are off"
  });

  var LINK = Object.freeze({ AFTER_CLEAR: "after_clear" });

  function isFinal(state) { return FINAL.indexOf(state) !== -1; }

  // ---- Routing and Review -------------------------------------------------

  // A draft routes by its first character after the same normalization the
  // message flow applies: "/" is a terminal command; "+" and "!" stay refused
  // by the text rule.
  function isCommandDraft(text) {
    return typeof text === "string" && TextRule.normalizeText(text).charAt(0) === "/";
  }

  // What Review says of a draft that starts with "/": {mac, problem, command,
  // expansion, runnable}. A Mac target is never offered a Run button; its hint
  // outranks the draft's own refusal because nothing could run either way.
  function reviewOf(text, dest) {
    var parsed = Rule.parseCommand(text);
    var mac = !!dest && dest.host !== PI;
    var problem = parsed.reason || null;
    return { mac: mac, hint: mac ? TEXT.MAC_ONLY : "", problem: problem, command: problem ? null : parsed,
      expansion: problem ? "" : expansionText(parsed), runnable: !mac && !problem };
  }

  // What the desk expands a shortcut into, in the words of the built-ins.
  function expansionText(command) {
    if (command.name !== Rule.NAME.M && command.name !== Rule.NAME.E) return "";
    var steps = Rule.expectedSteps(command).map(function (s) {
      return "/" + s.command + " " + (s.args === null ? "(resolved on the Pi)" : s.args);
    });
    return "runs " + steps.join(", then ");
  }

  function runInText(label) { return "Run in " + label + "'s terminal"; }

  // The review problem line, as the message flow words its own.
  function problemText(problem) { return "This text cannot be sent: " + problem.replace(/\.$/, "") + "."; }

  // ---- Unresolved op records ---------------------------------------------

  var OP_ID = /^[0-9a-f]{32}$/;

  function isOpId(value) { return typeof value === "string" && OP_ID.test(value); }

  // One new op, recorded as unresolved before its POST. `runId` is the hub
  // run of the snapshot the page held ("" when it held none).
  function newOp(f) {
    return { op_id: f.opId, run_id: typeof f.runId === "string" ? f.runId : "", label: f.label,
      generation: f.generation, key: f.key || null, text: f.text || "", draftRevision: f.draftRevision, sent_at_ms: f.now, session: f.session,
      posting: true, state: null, final: false, outcome: null, answer: null, postError: "", resumed: false };
  }

  // The record kept in storage: never the text, a reply or any output.
  function recordOf(op) {
    return { op_id: op.op_id, run_id: op.run_id, target_label: op.label, generation: op.generation,
      sent_at_ms: op.sent_at_ms };
  }

  // An op read back from storage after a reload: a frozen panel with no text.
  function opFromRecord(rec, session) {
    var op = newOp({ opId: rec.op_id, runId: rec.run_id, label: rec.target_label, generation: rec.generation,
      key: null, text: "", now: rec.sent_at_ms, session: session });
    op.posting = false;
    op.resumed = true;
    return op;
  }

  function validRecord(rec) {
    return !!rec && typeof rec === "object" && isOpId(rec.op_id) && typeof rec.run_id === "string" &&
      rec.run_id.length <= 128 && typeof rec.target_label === "string" && rec.target_label.length <= 512 &&
      typeof rec.generation === "number" && isFinite(rec.generation) && typeof rec.sent_at_ms === "number" &&
      isFinite(rec.sent_at_ms);
  }

  // The stored list as JSON text, or null, split into the ops still worth
  // looking up and those past the give-up time (shown unknown once).
  function readRecords(raw, now) {
    var live = [], expired = [], seen = {};
    var list;
    try { list = raw ? JSON.parse(raw) : []; } catch (e) { list = []; }
    if (!Array.isArray(list)) list = [];
    list.forEach(function (rec) {
      if (!validRecord(rec) || seen[rec.op_id]) return;
      seen[rec.op_id] = true;
      var kept = { op_id: rec.op_id, run_id: rec.run_id, target_label: rec.target_label, generation: rec.generation,
        sent_at_ms: rec.sent_at_ms };
      (giveUpDue(kept.sent_at_ms, now) ? expired : live).push(kept);
    });
    return { live: live.slice(0, LIMITS.MAX_UNSETTLED), expired: expired };
  }

  function giveUpDue(sentAt, now) { return now - sentAt >= LIMITS.GIVE_UP_MS; }

  function unsettled(ops) { return ops.filter(function (op) { return !op.final; }); }

  // A new command needs room, and no unsettled op of the same target.
  function runBlocker(ops, key) {
    var open = unsettled(ops);
    if (open.length >= LIMITS.MAX_UNSETTLED) return TEXT.TOO_MANY;
    if (key && open.some(function (op) { return op.key && op.key.host === key.host && op.key.session_id === key.session_id; })) {
      return TEXT.RUNNING;
    }
    return "";
  }

  // ---- The hub's answers ---------------------------------------------------

  // What one answer does to an op. `r` is {status, data}, or null when no
  // answer came; `kind` is "post" or "lookup". Returns {step, outcome}:
  //   step "final": the op ends, `outcome` {state, answer, notAdmitted?}
  //   step "continue": lookups go on (optionally keep a readable POST 503 error)
  //   step "hold": a 412 after hand-off: unresolved, nothing more is asked
  //     until a re-activation resumes it
  // Never throws on a malformed body: what can't be read keeps lookups going.
  function judge(op, r, kind) {
    if (!r) return { step: "continue" };
    var data = r.data && typeof r.data === "object" ? r.data : null;
    var error = data && typeof data.error === "string" ? data.error : "";
    if (r.status === 412 || r.status === 401) return { step: "hold" };
    if (r.status === 200 && data) {
      if (data.state === NO_RECORD) {
        if (kind !== "lookup") return { step: "continue" };
        // The same run did not admit the op; another run (or an unknown
        // one) can't say.
        if (op.run_id && typeof data.run_id === "string" && data.run_id === op.run_id) {
          return { step: "final", outcome: { state: STATE.UNKNOWN, notAdmitted: true, answer: data } };
        }
        return { step: "final", outcome: { state: STATE.UNKNOWN, answer: data } };
      }
      if (typeof data.state === "string" && (data.op_id === undefined || data.op_id === op.op_id)) {
        if (isFinal(data.state)) return { step: "final", outcome: { state: data.state, answer: data } };
        return { step: "continue", answer: data };
      }
      return { step: "continue" };
    }
    if (kind === "post") {
      // The hub can answer 503 after dispatch, or 409 if it already saw
      // this op ID. Neither tells us the outcome of the original command.
      if (r.status === 503 && error) return { step: "continue", postError: error };
      if (r.status === 409 && error === COMMAND_SEEN) return { step: "continue" };
      if (error && [400, 403, 404, 409, 429].indexOf(r.status) !== -1) return refusedBy(error);
      return { step: "continue" };
    }
    if (r.status === 503 && error === BUSY_RETRY) return { step: "continue" };
    // A 4xx that is not a rate limit or a timeout can't change by asking again.
    if (r.status >= 400 && r.status < 500 && r.status !== 429 && r.status !== 408) {
      return { step: "final", outcome: { state: STATE.UNKNOWN, answer: null } };
    }
    return { step: "continue" };
  }

  function refusedBy(reason) {
    return { step: "final", outcome: { state: STATE.REFUSED, answer: { state: STATE.REFUSED, reason: reason } } };
  }

  // Applies a judgment to the op in place (the controller owns the objects).
  function apply(op, judgment) {
    op.posting = false;
    if (judgment.postError) op.postError = judgment.postError;
    if (judgment.answer) { op.answer = judgment.answer; op.state = judgment.answer.state; }
    if (judgment.step === "final") {
      op.final = true;
      op.outcome = judgment.outcome;
      op.state = judgment.outcome.state;
      op.answer = judgment.outcome.answer || op.answer;
    }
    return op;
  }

  // The give-up: the outcome can't be learnt.
  function giveUp(op) {
    return apply(op, { step: "final", outcome: { state: STATE.UNKNOWN, answer: null } });
  }

  // ---- Words ----------------------------------------------------------------

  function finishedWithCallerFailure(step) {
    return step.status === "finished" && step.reason === CALLER_FAILED;
  }

  function stepLine(step) {
    var name = "/" + step.command + (step.args ? " " + step.args : "");
    var line = name + " " + step.status;
    if (finishedWithCallerFailure(step)) return line + " (its caller failed)";
    return step.reason ? line + " (" + step.reason + ")" : line;
  }

  function listOf(value) { return Array.isArray(value) ? value : []; }

  // The panel of an op: {title, tone, headline, steps, pre, diagnostic, link, final}. Claims no
  // change and never offers a partial command as safe to repeat.
  function describe(op) {
    var a = op.answer || {};
    var steps = listOf(a.steps).filter(function (s) { return s && typeof s === "object"; });
    var view = { title: (op.resumed ? "Earlier command in " : "Command in ") + op.label + "'s terminal", tone: "", headline: "",
      steps: steps.length ? steps.map(stepLine).join("; ") : "", pre: [], diagnostic: "", link: null, final: op.final,
      command: op.text };
    steps.forEach(function (s) { if (typeof s.text === "string" && s.text) view.pre.push(s.text); });
    var output = Array.isArray(a.output) ? a.output.join("\n") : (typeof a.output === "string" ? a.output : "");
    if (output) view.pre.push(output);
    if (typeof a.diagnostic === "string" && a.diagnostic) view.diagnostic = a.diagnostic;
    var reason = typeof a.reason === "string" ? a.reason : "";
    var callerFailed = reason === CALLER_FAILED || steps.some(finishedWithCallerFailure);
    var state = op.final ? (op.outcome ? op.outcome.state : op.state) : op.state;
    if (!op.final) {
      view.headline = TEXT.RUNNING;
    } else if (op.outcome && op.outcome.notAdmitted) {
      view.tone = "warn";
      view.headline = op.postError ? TEXT.NOT_ADMITTED + ": " + op.postError.replace(/\.$/, "") + "." : TEXT.NOT_ADMITTED + ".";
    } else if (state === STATE.RAN) {
      view.tone = "ok";
      view.headline = "Finished running.";
      if (a.note === STATUS_NOT_VISIBLE) view.note = a.note;
    } else if (state === STATE.PARTIAL) {
      var done = steps.filter(function (s) { return s.status === "finished"; }).length;
      view.tone = "warn";
      view.headline = "Partly done" + (typeof a.required === "number" ? ": " + done + " of " + a.required + " steps finished" : "") +
        ". Look at the terminal.";
    } else if (state === STATE.DECLINED || state === STATE.REFUSED) {
      view.tone = "bad";
      view.headline = reason === CLAUDE_WORKING ? TEXT.BUSY : "Not run" + (reason ? ": " + reason : "") + ".";
    } else if (state === STATE.FAILED) {
      view.tone = "bad";
      view.headline = callerFailed ? "The built-in finished. Its caller failed. Look at the terminal." :
        "A step failed. Look at the terminal.";
    } else {
      view.tone = "warn";
      view.headline = TEXT.UNKNOWN;
    }
    if (op.final && a.note === CONVERSATION_CHANGED && (state === STATE.RAN ||
        (state === STATE.FAILED && callerFailed))) {
      view.note = TEXT.CONVERSATION_CHANGED;
      view.link = { kind: LINK.AFTER_CLEAR, text: TEXT.AFTER_CLEAR };
    }
    return view;
  }

  // Whether a finished op should clear the draft it came from: only `ran`.
  function clearsDraft(op) { return op.final && op.outcome && op.outcome.state === STATE.RAN; }

  var api = {
    PI: PI, LIMITS: LIMITS, STATE: STATE, TEXT: TEXT, LINK: LINK, NO_RECORD: NO_RECORD, isFinal: isFinal,
    isCommandDraft: isCommandDraft, reviewOf: reviewOf, expansionText: expansionText, runInText: runInText,
    problemText: problemText, isOpId: isOpId, newOp: newOp, recordOf: recordOf, opFromRecord: opFromRecord,
    readRecords: readRecords, giveUpDue: giveUpDue, unsettled: unsettled, runBlocker: runBlocker, judge: judge,
    apply: apply, giveUp: giveUp, describe: describe, clearsDraft: clearsDraft
  };
  root.DeskTerminalLogic = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
