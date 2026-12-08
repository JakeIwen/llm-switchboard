// Holds only utterance and recognizer identities. Heard words are compared
// here and never returned, stored, or passed to the conversation recognizer.
(function (root) {
  "use strict";
  var L = root.DeskConversationLogic || require("./conversation_logic.js");
  var R = root.DeskStopListenerLogic || require("./stop_listener_logic.js");
  var LIMITS = L.LIMITS, KEY = "desk.stopit";
  var CUT = "Listening for 'stop it' was turned off: speech was cut short while it listened. Reload to try again.";
  var STALL = "Listening for 'stop it' was turned off: speech stalled while it listened. Reload to try again.";
  var CLOSED = "The mic has closed. Listening for 'stop it' stays off. Turn it on again in Settings.";
  var PERMISSION = "Listening for 'stop it' was turned off: microphone permission was denied. Reload to try again.";

  function create(win, env, opts) {
    var attachment = null, session = null, restart = null, held = null;
    var enabled = true, pageLoadWarning = "", releaseWarning = "";
    try { enabled = win.localStorage.getItem(KEY) !== "off"; } catch (e) { /* Memory only. */ }

    function save() {
      try { win.localStorage.setItem(KEY, enabled ? "on" : "off"); return true; }
      catch (e) { return false; }
    }
    function clearRestart() {
      if (restart) env.clearTimeout(restart.handle);
      restart = null;
    }
    function timeout(rec) {
      if (held !== rec || rec.timedOut) return;
      rec.timedOut = true;
      enabled = false;
      releaseWarning = L.BLOCKER.MIC_HUNG;
      if (!save()) releaseWarning += " Turn off 'Listen for stop it' in Settings after reloading.";
      invalidate();
      opts.changed(true);
    }
    function invalidate() {
      attachment = null;
      abortSession();
    }
    function abortSession() {
      clearRestart();
      session = null;
      var rec = held;
      if (!rec || rec.due !== null) return;
      rec.startedAt = null;
      rec.due = env.now() + LIMITS.STOP_RELEASE_MS;
      rec.timer = env.setTimeout(function () { timeout(rec); }, LIMITS.STOP_RELEASE_MS);
      try { rec.browser.abort(); } catch (e) { /* Only its end is release. */ }
    }
    function warning() { return releaseWarning || pageLoadWarning; }
    function qualifies(a) {
      return !!a && attachment === a && a.startedAt !== null && !a.gaveUp && enabled && !pageLoadWarning && opts.allowed();
    }
    function released(rec) {
      if (held !== rec) return;
      if (rec.due !== null && env.now() >= rec.due) timeout(rec);
      var natural = session === rec && qualifies(attachment);
      held = session = null;
      if (rec.timer !== null) env.clearTimeout(rec.timer);
      if (rec.timedOut) releaseWarning = pageLoadWarning ? "" : CLOSED;
      else if (natural) schedule(attachment, rec.startedAt);
      else if (rec.due !== null) start(attachment);
      opts.changed(false);
    }
    function schedule(a, startedAt) {
      a.quick = env.now() - startedAt < LIMITS.QUICK_END_MS ? a.quick + 1 : 0;
      if (a.quick >= LIMITS.QUICK_ENDS) { a.gaveUp = true; return; }
      var ticket = {};
      restart = ticket;
      ticket.handle = env.setTimeout(function () {
        if (restart !== ticket) return;
        restart = null;
        start(a);
      }, LIMITS.STOP_RESTART_MS);
    }
    function result(rec, e) {
      if (session !== rec || rec.errored || !qualifies(attachment)) return;
      for (var i = e.resultIndex; i < e.results.length; i++) {
        if (!e.results[i][0] || !R.matches(e.results[i][0].transcript)) continue;
        var stop = attachment.onStop;
        invalidate();
        stop();
        return;
      }
    }
    function error(rec, code) {
      if (session !== rec) return;
      rec.errored = true;
      var denied = code === L.SPEECH_ERROR.NOT_ALLOWED;
      if (denied) pageLoadWarning = PERMISSION;
      if (denied || code === "service-not-allowed" || code === "audio-capture") {
        // A recognizer error revokes its results, not the reply's acoustic evidence.
        attachment.gaveUp = true;
        attachment.onStop = null;
        abortSession();
      }
      opts.changed(false);
    }
    function start(a) {
      if (!qualifies(a) || held || restart || !env.Recognition) return;
      var browser;
      try { browser = new env.Recognition(); } catch (e) { a.gaveUp = true; return; }
      var rec = { browser: browser, startedAt: env.now(), due: null, timer: null };
      browser.lang = "en-US";
      browser.continuous = false;
      browser.interimResults = true;
      browser.maxAlternatives = 1;
      browser.onend = function () { released(rec); };
      browser.onerror = function (e) { error(rec, e.error); };
      browser.onresult = function (e) { result(rec, e); };
      held = session = rec;
      try { browser.start(); } catch (e) {
        if (held === rec) { held = session = null; if (rec.timer !== null) env.clearTimeout(rec.timer); }
        a.gaveUp = true;
        return;
      }
      a.sessionAt = rec.startedAt;
      opts.changed(false);
    }
    function attach(u, onStop) {
      invalidate();
      attachment = { u: u, onStop: onStop, startedAt: null, sessionAt: null, quick: 0, gaveUp: false };
      u.addEventListener("start", utteranceStarted.bind(null, u));
    }
    function utteranceStarted(u) {
      var a = attachment;
      if (!a || a.u !== u || a.startedAt !== null) return;
      a.startedAt = env.now();
      start(a);
    }
    // Callers do this before the same terminal event can reach the reducer.
    // Page-caused cancellation has already revoked the attachment.
    function terminal(u, type) {
      var a = attachment;
      if (!a || a.u !== u) return false;
      var reason = R.suspension({ type: type, hadSession: a.sessionAt !== null, startedAt: a.startedAt,
        sessionAt: a.sessionAt, estimate: L.estimateMs(u.text), now: env.now(), open: !!session });
      if (reason) pageLoadWarning = reason === R.SUSPEND.STALL ? STALL : CUT;
      invalidate();
      return !!reason;
    }
    // Listening was paused page-wide: the session's results, its pending
    // restart and the recognizer are revoked and the attachment gives up for
    // this utterance, but its acoustic evidence stays, as after a recognizer
    // failure, so a suspicious end is still classified. It reports a change
    // only when it revoked a session or a pending restart: a report with
    // nothing revoked would read, in a guarded conversation restart, as the
    // listener's release and park the conversation before the tapped
    // pause's own "Paused." cue was delivered.
    function quiet() {
      var revoked = session !== null || restart !== null;
      if (attachment) { attachment.gaveUp = true; attachment.onStop = null; }
      abortSession();
      if (revoked) opts.changed(false);
    }
    function setEnabled(value) {
      enabled = value && !(held && held.timedOut);
      if (enabled && releaseWarning === CLOSED) releaseWarning = "";
      save();
      if (!enabled) invalidate();
      opts.changed(false);
    }
    function blocker() {
      if (!held) return null;
      if (held.timedOut) return L.BLOCKER.MIC_HUNG;
      return held.due === null ? L.BLOCKER.NOT_QUIET : L.BLOCKER.MIC_CLOSING;
    }
    function wire($) {
      var box = $("stop-listener-enabled");
      box.addEventListener("change", function () { setEnabled(box.checked); });
      return function render() {
        box.checked = enabled;
        var line = warning();
        ["stop-listener-warning", "conv-stop-listener-warning"].forEach(function (id) {
          $(id).textContent = line;
          $(id).hidden = !line;
        });
      };
    }
    return { wire: wire, attach: attach, terminal: terminal, invalidate: invalidate, quiet: quiet, blocker: blocker, setEnabled: setEnabled,
      draftingReleased: function () { start(attachment); }, enabled: function () { return enabled; }, warning: warning,
      releaseDue: function () { return held ? held.due : null; },
      listening: function (u) { return !!session && !session.errored && attachment.u === u; } };
  }
  var exported = { create: create };
  root.DeskStopListener = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
