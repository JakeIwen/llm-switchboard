// The unresolved terminal-command ops the page keeps across a reload, the way
// page_session.js keeps the token: one localStorage key, a short list of
// {op_id, run_id, target_label, generation, sent_at_ms}, never the command
// text or any output. Every access is guarded; once storage throws (or is
// absent) the list lives in memory only for the rest of the load. No DOM.
(function (root) {
  "use strict";

  var Logic = root.DeskTerminalLogic || require("./terminal_logic.js");

  var STORAGE_KEY = "desk-command-ops";

  // `win` supplies localStorage. `list()` is the records now kept (valid
  // ones only); `save(records)` replaces them and answers whether they reached
  // storage.
  function create(win) {
    var memoryOnly = false;
    var memory = [];

    function storage(fn) {
      if (memoryOnly) return null;
      try { return fn(win.localStorage); } catch (e) { memoryOnly = true; return null; }
    }

    return {
      key: STORAGE_KEY,
      memoryOnly: function () { return memoryOnly; },
      // The raw stored text, or the memory list as text when storage is unusable.
      read: function (now) {
        var raw = storage(function (s) { return s.getItem(STORAGE_KEY); });
        return Logic.readRecords(memoryOnly ? JSON.stringify(memory) : raw, now);
      },
      save: function (records) {
        memory = records.slice(0, Logic.LIMITS.MAX_UNSETTLED);
        if (storage(function (s) {
          if (memory.length) s.setItem(STORAGE_KEY, JSON.stringify(memory)); else s.removeItem(STORAGE_KEY);
          return true;
        }) !== true) memoryOnly = true;
        return !memoryOnly;
      }
    };
  }

  var api = { create: create, STORAGE_KEY: STORAGE_KEY };
  root.DeskCommandStore = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
