// The page's own sound, as far as the page can know it (docs/voice-desk.md,
// "Speech output", the completion rule). One tracker per page, owned by the
// conversation controller (conversation.js), which shares it with the tap
// flow's speech through conv.track(). No DOM; node drives it through the
// controller's tests.
//
// Two kinds of bookkeeping meet here. `sounding` is acoustic: every
// utterance this page submitted, the conversation's and the tracked ones,
// until a terminal event (its own `end` or `error`) or a cancel this page
// issued. Listeners stay attached after either, so a real `end` or `error`
// that comes later still moves `quietAt`, which the guard before every mic
// opening measures from: sound may have played until then. An utterance
// stopped before its own end makes sound uncertain for twice its estimate.
// A terminal event from an utterance the page had already written off (its
// own end or error came, or the page cancelled it) is late: it proves the
// page's earlier assumption of quiet may have been wrong, and the owner
// hears of it through `onLate(entry)`.
(function (root) {
  "use strict";

  var L = root.DeskConversationLogic || require("./conversation_logic.js");

  // opts: {env: {synth, setTimeout, clearTimeout, now}, onChange(): the
  // quiet rules have passed or a tracked utterance changed state,
  // onLate(entry): a late terminal event, after its bookkeeping;
  // `entry.offAt` is when the page wrote that utterance off, and
  // `entry.estimate` its estimated duration}.
  function create(opts) {
    var env = opts.env;
    var sounding = [];       // submitted utterances with no terminal event yet
    // The latest submission: the one the engine plays, since every page
    // path cancels through cancel() before it speaks.
    var latest = null;
    var quietAt = -Infinity; // the latest end, error or cancel of this page's speech
    var uncertainty = new Map(), retiredCut = 0;
    var reservations = 0, reservationGuardUntil = 0, stopGuardUntil = 0;
    var cuts = 0;            // utterances stopped before their end, ever
    var quietHandle = null;  // tells the page when the quiet rules have passed

    function changed() { if (opts.onChange) opts.onChange(); }

    function pruneUncertainty() {
      var now = env.now();
      uncertainty.forEach(function (cut, key) {
        if (cut.until > now || key.settling) return;
        retiredCut = Math.max(retiredCut, cut.number);
        uncertainty.delete(key);
      });
    }

    function markUncertain(estimate, owner) {
      pruneUncertainty();
      uncertainty.set(owner || {}, { number: ++cuts, until: env.now() + estimate * L.SPEECH_DEADLINE_FACTOR });
    }

    function uncertainUntil(except) {
      var until = 0;
      uncertainty.forEach(function (cut, key) { if (key !== except) until = Math.max(until, cut.until); });
      return until;
    }

    function unsettledSince(number) {
      return retiredCut > number || Array.from(uncertainty.values()).some(function (cut) { return cut.number > number; });
    }

    function settledCut(entry, until) {
      uncertainty.delete(entry);
      stopGuardUntil = Math.max(stopGuardUntil, until);
      soundChanged();
    }

    // Start's quiet period and the guard pass with time, not with an event:
    // one timer tells the page when they have.
    function soundChanged() {
      if (quietHandle !== null) env.clearTimeout(quietHandle);
      quietHandle = null;
      var wait = Math.max(uncertainUntil(), stopGuardUntil, quietAt + L.LIMITS.GUARD_MS) - env.now();
      if (wait > 0) quietHandle = env.setTimeout(function () { quietHandle = null; changed(); }, wait);
    }

    function disarm(entry) {
      if (entry.watchdog === null) return;
      env.clearTimeout(entry.watchdog);
      entry.watchdog = null;
    }

    // A newer submission supersedes the latest one: its watchdog is
    // disarmed at once, so it can never cancel the newer speech.
    function enter(estimate) {
      if (latest) disarm(latest);
      latest = { estimate: estimate, watchdog: null, offAt: null };
      sounding.push(latest);
      return latest;
    }

    // Registers a submitted utterance; the returned `heard(error)` is its
    // own terminal event, early or late.
    function submit(estimate) {
      var entry = enter(estimate);
      return { entry: entry, heard: heardBy(entry) };
    }

    function heardBy(entry) {
      var estimate = entry.estimate;
      return function heard(error, settling) {
        quietAt = env.now();
        var i = sounding.indexOf(entry);
        if (i >= 0) {
          sounding.splice(i, 1);
          entry.offAt = quietAt;
          if (error) markUncertain(estimate, entry);
        }
        if (i < 0 && !settling && opts.onLate) opts.onLate(entry);
        // After the late-event decision, which may renew the uncertain
        // period: the page is told when that one has passed too.
        soundChanged();
      };
    }

    // Every cancel the page issues comes through here, so no utterance is
    // stopped without its bookkeeping. It ends every submitted utterance
    // still sounding: sound is marked uncertain first and their watchdogs
    // disarmed, then `between()` runs (the controller clears its
    // utterance's id there), then the voice is cancelled. With nothing of
    // the page's sounding, the cancel is cleanup and stops nothing it knows of.
    function cancel(between) {
      var stopped = sounding;
      sounding = [];
      stopped.forEach(function (entry) {
        entry.offAt = env.now();
        markUncertain(entry.estimate, entry);
        disarm(entry);
      });
      if (between) between();
      if (opts.beforeCancel) opts.beforeCancel();
      if (stopped.length) quietAt = env.now();
      try { env.synth.cancel(); } catch (e) { /* nothing queued */ }
      soundChanged();
    }

    // A page utterance that hasn't ended within twice its estimate is
    // overdue: `overdue()` cancels it as cleanup. The watchdog acts only
    // while that very utterance is the one the engine plays; a superseded
    // or cancelled one has no authority over newer speech. Its real end or
    // error, whenever it comes, still moves the guard.
    function track(u, overdue, beforeTerminal) {
      var entry = enter(L.estimateMs(u.text || ""));
      var heard = heardBy(entry);
      entry.watchdog = env.setTimeout(function () {
        entry.watchdog = null;
        if (entry === latest && sounding.indexOf(entry) !== -1) overdue();
      }, entry.estimate * L.SPEECH_DEADLINE_FACTOR);
      function done(error, e) {
        if (beforeTerminal) beforeTerminal(error, e);
        var current = entry === latest && sounding.indexOf(entry) !== -1;
        disarm(entry);
        heard(error);
        // The first error of the utterance the engine plays asks synthesis to
        // stop, as the conversation's own speech does on one; a superseded or
        // written-off utterance's error has no authority over newer speech.
        if (error && current) cancel();
        changed();
      }
      u.addEventListener("end", function (e) { done(false, e); });
      u.addEventListener("error", function (e) { done(true, e); });
      return function unsubmitted() {
        var i = sounding.indexOf(entry);
        if (i < 0) return;
        sounding.splice(i, 1);
        disarm(entry);
        changed();
      };
    }

    // Something of this page's may still be sounding at `now`: an utterance
    // with no terminal event, or an uncertain period running.
    function busy(now) {
      return sounding.length > 0 || reservations > 0 || now < Math.max(uncertainUntil(), reservationGuardUntil, stopGuardUntil);
    }

    function reserve() {
      reservations++;
      var held = true;
      return function release() {
        if (!held) return;
        held = false;
        reservations--;
        quietAt = env.now();
        reservationGuardUntil = quietAt + L.LIMITS.GUARD_MS;
        soundChanged();
        changed();
      };
    }

    return {
      settledCut: settledCut, uncertainUntil: uncertainUntil, unsettledSince: unsettledSince,
      reserve: reserve, submit: submit, cancel: cancel, track: track, busy: busy, markUncertain: markUncertain,
      sounding: function () { return sounding.length; },
      quietAt: function () { return quietAt; }, stopGuardUntil: function () { return stopGuardUntil; },
      cuts: function () { return cuts; }
    };
  }

  var exported = { create: create };
  root.DeskSoundTracker = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
