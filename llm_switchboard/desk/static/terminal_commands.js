// The tablet page's terminal-command sender: the one controller that posts
// a command, follows its op until the hub gives a final state (or it can't
// say), and keeps each unresolved op across a reload (command_store.js). Never
// retries: a lost answer is looked up, not re-sent. Every call goes through
// `api` (hub_api.js), so the bearer and 412 handling are the page's own; a
// 412 after hand-off proves nothing about the op, so the op stays unresolved
// and page_retire.js shows the warning with Reload (`unresolved`, which
// answers for every op whatever call the 412 came on). No DOM of its own.
(function (root) {
  "use strict";

  var Logic = root.DeskTerminalLogic || require("./terminal_logic.js");
  var L = Logic.LIMITS;

  var PATH = Object.freeze({ COMMAND: "/desk/api/command", OP: "/desk/api/command/op" });

  // o: {api, store (command_store.js), session(), retired(), runId(), changed(),
  // onRan(op), now(), randomHex(bytes), setTimer(fn, ms), clearTimer(id)}.
  // An op belongs to the pairing session it started in: a dropped token
  // can't look it up, so `forget` ends them all.
  function create(o) {
    var ops = []; // oldest first
    var now = o.now;

    function persist() {
      o.store.save(Logic.unsettled(ops).map(Logic.recordOf));
    }

    function stopTimer(op) {
      if (op.timer) o.clearTimer(op.timer);
      op.timer = null;
    }

    function trimPanels() {
      while (ops.length > L.MAX_PANELS) {
        var oldest = ops.filter(function (op) { return op.final; })[0];
        if (!oldest) return;
        ops.splice(ops.indexOf(oldest), 1);
      }
    }

    function finish(op) {
      stopTimer(op);
      persist();
      o.changed();
      if (Logic.clearsDraft(op)) o.onRan(op);
    }

    // Moves an op by one answer. An answer of a dropped token, or of an op
    // already over, is dropped.
    function answered(op, r, kind) {
      op.call = null;
      if (op.final || op.session !== o.session() || ops.indexOf(op) === -1) return;
      if (kind === "lookup" && expire(op, remaining(op))) return;
      var judgment = Logic.judge(op, r, kind);
      if (judgment.step === "hold") { stopTimer(op); op.posting = false; return o.changed(); }
      Logic.apply(op, judgment);
      if (op.final) return finish(op);
      o.changed();
      schedule(op, L.LOOKUP_EVERY_MS);
    }

    function remaining(op) { return op.sent_at_ms + L.GIVE_UP_MS - now(); }

    function expire(op, left) {
      if (left > 0) return false;
      Logic.giveUp(op);
      finish(op);
      return true;
    }

    function schedule(op, delay) {
      stopTimer(op);
      if (op.final || o.retired()) return;
      var left = remaining(op);
      if (expire(op, left)) return;
      op.timer = o.setTimer(function () { op.timer = null; lookup(op); }, Math.min(delay, left));
    }

    function lookup(op) {
      if (op.final || op.call || o.retired() || op.session !== o.session()) return;
      var left = remaining(op);
      if (expire(op, left)) return;
      send(op, "lookup", PATH.OP, { op_id: op.op_id }, Math.min(L.LOOKUP_TIMEOUT_MS, left));
    }

    // One bounded call; the answer, or its absence, goes to `answered`.
    function send(op, kind, path, body, bound) {
      var ctl = new AbortController();
      var call = op.call = {};
      var timer = o.setTimer(function () {
        ctl.abort();
        // Apply the lookup deadline even if fetch still delivers an answer.
        if (kind === "lookup") end(null);
      }, bound);
      function end(r) {
        if (op.call !== call) return;
        o.clearTimer(timer);
        answered(op, r, kind);
      }
      o.api("POST", path, body, { signal: ctl.signal }).then(end, function () { end(null); });
    }

    // Records the op as unresolved, then posts it. {refused: words} when it
    // may not start, otherwise {op}. The draft revision is live-page only.
    function run(f) {
      var blocker = Logic.runBlocker(ops, f.key);
      if (blocker) return { refused: blocker };
      var op = Logic.newOp({ opId: o.randomHex(16), runId: o.runId(), label: f.label, generation: f.generation,
        key: f.key, text: f.text, draftRevision: f.draftRevision, now: now(), session: o.session() });
      ops.push(op);
      trimPanels();
      persist(); // before the POST: a lost answer, or a reload, can still find it
      o.changed();
      send(op, "post", PATH.COMMAND, { ticket: f.ticket, text: f.text, op_id: op.op_id }, L.POST_TIMEOUT_MS);
      return { op: op };
    }

    // After an activation: every op the store still holds is looked up again
    // by this token; one past the give-up time is shown unknown once.
    function resume() {
      var kept = o.store.read(now());
      var session = o.session();
      function known(rec) { return ops.some(function (op) { return op.op_id === rec.op_id; }); }
      kept.expired.filter(function (rec) { return !known(rec); }).forEach(function (rec) {
        var op = Logic.opFromRecord(rec, session);
        ops.push(op);
        Logic.giveUp(op);
      });
      kept.live.filter(function (rec) { return !known(rec); }).forEach(function (rec) {
        ops.push(Logic.opFromRecord(rec, session));
      });
      trimPanels();
      persist();
      o.changed();
      Logic.unsettled(ops).forEach(function (op) { if (!op.timer && !op.call) lookup(op); });
    }

    return {
      run: run,
      resume: resume,
      ops: function () { return ops.slice(); },
      dismiss: function (opId) {
        var op = ops.filter(function (x) { return x.op_id === opId && x.final; })[0];
        if (!op) return;
        ops.splice(ops.indexOf(op), 1);
        o.changed();
      },
      // This page holds an op the hub has not settled on this screen. Asked by
      // page_retire.js for any 412: a 412 may follow the hub's hand-off, so
      // even the call it answered leaves the op unresolved.
      unresolved: function () { return Logic.unsettled(ops).length > 0; },
      // The token was dropped: its ops can't be looked up by another token.
      forget: function () {
        ops.forEach(stopTimer);
        ops = [];
        o.store.save([]);
        o.changed();
      },
      PATH: PATH
    };
  }

  // 32 hex digits the page generates for an op id.
  function randomHex(win, bytes) {
    var raw = new Uint8Array(bytes);
    win.crypto.getRandomValues(raw);
    return Array.prototype.map.call(raw, function (b) { return ("0" + b.toString(16)).slice(-2); }).join("");
  }

  var api = { create: create, randomHex: randomHex, PATH: PATH };
  root.DeskTerminalCommands = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
