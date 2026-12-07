// Decisions about a single stop-only attachment; never returns heard text.
(function (root) {
  "use strict";
  var L = root.DeskConversationLogic || require("./conversation_logic.js");
  var SUSPEND = Object.freeze({ CUT: "cut", STALL: "stall" });
  var TERMINAL = L.SPEECH_TERMINAL;

  function matches(text) { return (" " + L.normalizeCommand(text) + " ").includes(" " + L.STOP_WORDS + " "); }

  function suspension(e) {
    if (!e.hadSession || e.pageCaused) return null;
    if (e.type === TERMINAL.WATCHDOG) return SUSPEND.STALL;
    if (e.type === TERMINAL.ERROR && (e.open || e.now - e.sessionAt <= L.LIMITS.STOP_BLAME_MS)) return SUSPEND.CUT;
    if (e.type === TERMINAL.END && e.estimate >= L.LIMITS.STOP_MIN_ESTIMATE_MS && e.now - e.startedAt < e.estimate / 4) return SUSPEND.CUT;
    return null;
  }

  var exported = { matches: matches, suspension: suspension, SUSPEND: SUSPEND, TERMINAL: TERMINAL };
  root.DeskStopListenerLogic = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
