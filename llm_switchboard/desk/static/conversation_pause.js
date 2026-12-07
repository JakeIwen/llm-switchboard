// Conversation mode's part of the page-wide listening pause (docs/voice-desk.md,
// "Pausing listening"): the reducer's `paused` phase, where every mic opening
// parks while the flag is on, and the pause, resume and pause-limit events.
// The flag itself is the page's (listen_pause.js); the controller samples it
// into `ev.paused` for every event when it is dequeued, so nothing here
// stores it. Pure: the reducer (conversation_logic.js) calls create() with
// its own steps, and the tests reach these rules through `reduce`
// (tests/js/conversation_pause.test.js).
(function (root) {
  "use strict";

  var V = root.DeskConversationVocabulary || require("./conversation_vocabulary.js");
  var PHASE = V.PHASE, OPEN = V.OPEN, LIMITS = V.LIMITS, TIMER = V.TIMER, FX = V.FX;
  var SAY = V.SAY, CUE = V.CUE, REASON = V.REASON;

  // h: the reducer's {finish, toListening, speakInTurn, admissionProblem,
  // closeMic, revokeGuard, timer, clearTimer}.
  function create(h) {
    // The pause limit is a due time (equality counts as passed). It bounds
    // time parked in `paused` only.
    function expired(c, ev) {
      return c.phase === PHASE.PAUSED && c.pauseAt !== null && ev.now >= c.pauseAt;
    }

    // The idle and turn limits stop when a pause is accepted; the opening
    // after Resume starts them fresh (OPEN.RESUME or OPEN.TURN).
    function stopClocks(c, fx) {
      c.turnAt = c.idleAt = null;
      fx.push(h.clearTimer(TIMER.IDLE), h.clearTimer(TIMER.TURN));
    }

    // A drafting limit that has already passed, whether or not its timer ran.
    function limitPassed(c, ev) {
      if (c.turnAt !== null && ev.now >= c.turnAt) return REASON.TURN;
      if (c.idleAt !== null && ev.now >= c.idleAt) return REASON.IDLE;
      return null;
    }

    // Where a mic opening goes while the flag is on (toListening, with the
    // kind already replaced by a pending one): no mic and the draft
    // untouched; the opening a resume will make is kept, a new turn's as
    // TURN and any other as RESUME. The limit starts at the first park and
    // re-entry never extends it. `guardAfterStop` is kept for the resume.
    function park(c, ev, fx, kind) {
      c.phase = PHASE.PAUSED;
      c.pendingOpen = kind === OPEN.TURN ? OPEN.TURN : OPEN.RESUME;
      c.guardFor = null;
      fx.push(h.clearTimer(TIMER.GUARD));
      h.closeMic(fx);
      stopClocks(c, fx);
      if (c.pauseAt !== null) return;
      c.pauseAt = ev.now + LIMITS.PAUSE_MS;
      fx.push(h.timer(TIMER.PAUSE, LIMITS.PAUSE_MS));
    }

    // A mic opened: what the pause kept is spent.
    function opened(c, fx) {
      if (c.pauseAt !== null) fx.push(h.clearTimer(TIMER.PAUSE));
      c.pauseAt = c.pendingOpen = null;
    }

    // A pause accepted while listening, tapped or spoken. The spoken one has
    // the controller latch the page's flag first (FX.PAUSE_ON), before the
    // recognizer's abort and before any synthesis; the cue's own `end` then
    // reaches toListening, which parks with the draft kept.
    function accept(c, fx, spoken) {
      if (spoken) fx.push({ fx: FX.PAUSE_ON });
      stopClocks(c, fx);
      c.pendingOpen = OPEN.RESUME;
      h.speakInTurn(c, fx, CUE.PAUSED, SAY.CUE);
    }

    // Input reduced in `listening` while the flag is on, or the tap's own
    // EV.PAUSE: through the input's admission, so a limit already passed
    // ends the conversation as today; otherwise what was heard is dropped
    // and the pause is accepted.
    function heardWhilePaused(c, fx, ev) {
      var why = h.admissionProblem(c, ev);
      if (why) return h.finish(c, fx, why);
      accept(c, fx, false);
    }

    var ON_PAUSE = {};
    ON_PAUSE[PHASE.LISTENING] = heardWhilePaused;
    // A cue or read-back inside a turn plays on, neither cut nor followed by
    // "Paused."; its own `end` parks with the draft kept.
    ON_PAUSE[PHASE.READING] = function (c, fx, ev) {
      var why = limitPassed(c, ev);
      if (why) return h.finish(c, fx, why);
      stopClocks(c, fx);
      c.pendingOpen = c.pendingOpen || OPEN.RESUME;
    };
    // A resume waiting on its guard is called off; the limit stands.
    ON_PAUSE[PHASE.PAUSED] = function (c, fx) { h.revokeGuard(c, fx); };

    // The flag went on. Taken only while it still is (a Resume may already
    // have followed); in every other phase the next opening parks.
    function onPause(c, fx, ev) {
      if (ev.paused && ON_PAUSE[c.phase]) ON_PAUSE[c.phase](c, fx, ev);
    }

    // The flag went off: only a parked conversation opens its mic, through
    // the ordinary admission, guard and release waits, never at or after
    // the limit.
    function onResume(c, fx, ev) {
      if (c.phase !== PHASE.PAUSED) return;
      if (expired(c, ev)) return h.finish(c, fx, REASON.PAUSED);
      h.toListening(c, ev, fx, c.pendingOpen || OPEN.RESUME);
    }

    function onTimeout(c, fx, ev) {
      if (expired(c, ev)) h.finish(c, fx, REASON.PAUSED);
    }

    return { expired: expired, park: park, opened: opened, accept: accept, heardWhilePaused: heardWhilePaused,
      onPause: onPause, onResume: onResume, onTimeout: onTimeout };
  }

  var api = { create: create };
  root.DeskConversationPause = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
