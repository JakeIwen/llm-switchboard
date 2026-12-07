// The conversation's screen wake sentinel and its bounded acquisition.
(function (root) {
  "use strict";
  function create(opts) {
    var env = opts.env, clock = opts.clock, fetches = opts.fetches, settle = fetches.settle;
    var nextId = opts.nextId, setTimer = opts.setTimer, clearTimer = opts.clearTimer;
    var L = opts.logic, EV = L.EV, REASON = L.REASON, TIMER = L.TIMER, LIMITS = L.LIMITS;
    var FETCH = opts.FETCH, SPEC = opts.SPEC;
    var wake = null;

    function takeWakeLock() {
      if (!env.wakeLock) return opts.dispatch({ type: EV.FAIL, reason: REASON.NO_WAKE });
      var id = fetches.begin(FETCH.WAKE, SPEC[FETCH.WAKE]);
      setTimer(TIMER.STEP, LIMITS.STEP_MS);
      Promise.resolve().then(function () { return env.wakeLock.request("screen"); }).then(function (sentinel) {
        clock.heard(false, function () { woke(id, sentinel); });
      }, function () {
        clock.heard(true, function () {
          if (!settle(FETCH.WAKE, id)) return;
          clearTimer(TIMER.STEP);
          opts.dispatch({ type: EV.FAIL, reason: REASON.NO_WAKE });
        });
      });
    }

    function woke(id, sentinel) {
      if (!settle(FETCH.WAKE, id)) {
        releaseSentinel(sentinel);
        return;
      }
      clearTimer(TIMER.STEP);
      var wid = nextId();
      wake = { id: wid, sentinel: sentinel };
      sentinel.addEventListener("release", function () {
        if (!wake || wake.id !== wid) return;
        wake = null;
        opts.dispatch({ type: EV.END, reason: REASON.WAKE });
      });
      opts.dispatch({ type: EV.WAKE_OK });
    }

    function releaseSentinel(sentinel) {
      try {
        var p = sentinel.release();
        if (p && p.catch) p.catch(function () { /* already released */ });
      } catch (e) { /* already released */ }
    }

    function releaseWake() {
      if (!wake) return;
      var s = wake.sentinel;
      wake = null;
      releaseSentinel(s);
    }

    return { take: takeWakeLock, release: releaseWake };
  }
  var exported = { create: create };
  root.DeskConversationWake = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
