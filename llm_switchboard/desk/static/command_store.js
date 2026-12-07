// Unresolved terminal-command ops kept across reload for the persisted
// pairing, never the command text or output. Without that pairing's Web
// Lock and persisted token, or when storage throws, use just this page's
// memory. Old unscoped records cannot establish who owns them. No DOM.
(function (root) {
  "use strict";

  var Logic = root.DeskTerminalLogic || require("./terminal_logic.js");
  var KEY_PREFIX = "desk-command-ops:";

  // `persistedPairing` supplies the persisted token's hash, or null.
  function create(win, persistedPairing) {
    var storageFailed = false;
    var memory = [];

    function storage(fn) {
      if (storageFailed) return null;
      var scope = persistedPairing();
      if (!scope) return null;
      try { return fn(win.localStorage, KEY_PREFIX + scope); }
      catch (e) { storageFailed = true; return null; }
    }

    return {
      read: function (now) {
        var raw = storage(function (s, key) { return s.getItem(key); });
        return Logic.readRecords(raw === null ? JSON.stringify(memory) : raw, now);
      },
      save: function (records) {
        memory = records.slice(0, Logic.LIMITS.MAX_UNSETTLED);
        storage(function (s, key) {
          if (memory.length) s.setItem(key, JSON.stringify(memory)); else s.removeItem(key);
        });
      }
    };
  }

  var api = { create: create };
  root.DeskCommandStore = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
