// The conversation's speech recognizer, for the controller (conversation.js):
// at most one at a time, each with its own id, and its callbacks honored only
// while it is the current one. Stopping clears the id BEFORE the abort, and
// the handlers stay attached, so the `end` of an aborted recognizer is seen
// and dropped. No DOM of its own; the controller's tests in tests/js/ drive it.
(function (root) {
  "use strict";

  var L = root.DeskConversationLogic || require("./conversation_logic.js");
  var PHASE = L.PHASE, EV = L.EV, REASON = L.REASON, LIMITS = L.LIMITS;

  // o: {env, nextId(), dispatch(ev), phase(), quietAt(), changed(), released()}: the controller's
  // browser objects, its one id counter, its event queue, the reducer's
  // phase and when this page's sound last went quiet.
  // Only the stop-only listener waits for drafting recognizers whose
  // results were revoked. Keep a count rather than retaining those objects.
  function micOwnership() {
    var owned = 0;
    return { held: function () { return owned > 0; }, acquire: function () {
      var released = false;
      owned++;
      return function () {
        if (released) return false;
        released = true;
        owned--;
        return true;
      };
    } };
  }

  function create(o) {
    var env = o.env;
    var rec = null;              // {id, r, capturing}: revocable result ownership
    var ownership = micOwnership();
    var lastFinalAt = -Infinity; // when the conversation's mic last gave a final result

    function start() {
      // Started only from listening, and never inside the guard: the
      // reducer promises both; a broken promise fails closed.
      if (o.phase() !== PHASE.LISTENING) return;
      if (env.now() - o.quietAt() < LIMITS.GUARD_MS) {
        return o.dispatch({ type: EV.END, reason: REASON.REC_FAILED, detail: "guard" });
      }
      stop();
      var r;
      try {
        r = new env.Recognition();
      } catch (e) {
        return o.dispatch({ type: EV.REC_START_FAILED });
      }
      var id = o.nextId();
      rec = { id: id, r: r, capturing: false };
      function mine() { return !!rec && rec.id === id; }
      r.lang = "en-US";
      r.continuous = false;
      r.interimResults = true;
      r.maxAlternatives = 1;
      // The browser owns its start sound. A start() call is not evidence of
      // capture; these events update the display, not recognition admission.
      r.onaudiostart = function () {
        if (!mine()) return;
        rec.capturing = true;
        o.dispatch({ type: EV.REC_AUDIOSTART });
      };
      r.onaudioend = function () {
        if (!mine() || !rec.capturing) return;
        rec.capturing = false;
        o.changed();
      };
      r.onresult = function (e) {
        for (var i = e.resultIndex; i < e.results.length; i++) {
          // Checked per result: one result (pause listening, send it) can
          // drop this recognizer, and the rest of its event goes with it.
          if (!mine()) return;
          var result = e.results[i];
          if (result.isFinal) lastFinalAt = env.now();
          o.dispatch({ type: EV.RESULT, text: result[0].transcript, final: !!result.isFinal });
        }
      };
      r.onerror = function (e) { if (mine()) o.dispatch({ type: EV.REC_ERROR, error: e && e.error }); };
      var release = ownership.acquire();
      r.onend = function () {
        if (!release()) return;
        if (mine()) {
          rec = null;
          o.dispatch({ type: EV.REC_END });
        }
        o.released();
      };
      try {
        r.start();
      } catch (e) {
        release();
        if (!mine()) return;
        rec = null;
        o.dispatch({ type: EV.REC_START_FAILED });
      }
    }

    function stop() {
      if (!rec) return;
      var r = rec.r;
      rec = null;
      try { r.abort(); } catch (e) { /* already stopped */ }
    }

    return {
      start: start, stop: stop,
      open: function () { return !!rec; }, owned: ownership.held, capturing: function () { return !!rec && rec.capturing; },
      lastFinalAt: function () { return lastFinalAt; }
    };
  }

  var api = { create: create, micOwnership: micOwnership };
  root.DeskConversationRecognition = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
