// Loaded before the stylesheet and the body: a saved choice must win on first paint.
(function (win, doc) {
  "use strict";
  var KEY = "desk-theme", MODES = ["auto", "light", "dark"];
  var LABELS = { auto: "Auto", light: "Light", dark: "Dark" };
  var mode = "auto";
  try {
    var stored = win.localStorage.getItem(KEY);
    if (MODES.includes(stored)) mode = stored;
  } catch (e) { /* Unavailable storage leaves the choice in memory. */ }

  function apply() { doc.documentElement.dataset.theme = mode; }
  function next() { return MODES[(MODES.indexOf(mode) + 1) % MODES.length]; }
  apply();

  doc.addEventListener("DOMContentLoaded", function () {
    var button = doc.getElementById("theme-toggle");
    function render() {
      var current = LABELS[mode] + (mode === "auto" ? " (device setting)" : "");
      var label = "Theme: " + current + ". Tap for " + LABELS[next()] + " theme.";
      button.setAttribute("aria-label", label);
      button.title = label;
      doc.getElementById("theme-label").textContent = "Theme: " + LABELS[mode];
    }
    button.addEventListener("click", function () {
      mode = next();
      apply();
      render();
      try { win.localStorage.setItem(KEY, mode); }
      catch (e) { /* The new choice still works for this load. */ }
    });
    render();
  });
})(window, document);
