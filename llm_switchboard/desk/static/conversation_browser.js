// Bind browser speech, timers and wake lock to the controller’s environment.
(function (root) {
  "use strict";

  // Timer functions are wrapped: called as env.setTimeout, the browser's own
  // would throw "Illegal invocation".
  function browserEnv(win) {
    return {
      Recognition: win.SpeechRecognition || win.webkitSpeechRecognition, synth: win.speechSynthesis,
      Utterance: win.SpeechSynthesisUtterance, AbortController: win.AbortController,
      now: function () { return win.performance.now(); },
      setTimeout: function (fn, ms) { return win.setTimeout(fn, ms); },
      clearTimeout: function (handle) { win.clearTimeout(handle); },
      wakeLock: (win.navigator && win.navigator.wakeLock) || null
    };
  }

  root.DeskConversationBrowser = browserEnv;
  if (typeof module !== "undefined" && module.exports) module.exports = browserEnv;
})(typeof window !== "undefined" ? window : globalThis);
