// The activity display trusts only a timely poll for the snapshot on screen.
(function (root) {
  "use strict";

  var WORDS = { working: "Working", idle: "Idle", closed: "Not running", unknown: "Activity unknown" };

  function write(node, target, fresh) {
    var value = fresh && target && target.activity;
    if (typeof value !== "string" || !Object.prototype.hasOwnProperty.call(WORDS, value)) value = "unknown";
    if (node.getAttribute("data-activity") === value && node.textContent === WORDS[value] &&
        node.firstChild && node.firstChild.nodeType === 1) return;
    // Publish the safe word before building the decorative dot: a render
    // fault can leave a half-built chip to be invalidated or repaired.
    node.textContent = WORDS[value];
    node.setAttribute("data-activity", value);
    var dot = node.ownerDocument.createElement("span");
    dot.setAttribute("aria-hidden", "true");
    node.insertBefore(dot, node.firstChild);
  }

  function neutralize(container) {
    Array.prototype.forEach.call(container.querySelectorAll("[data-activity]"), function (node) { write(node); });
  }

  function create(doc, abortMs) {
    var generation = 0, fresh = false, immediate = false;
    function invalidate() {
      fresh = false;
      try {
        Array.prototype.forEach.call(doc.querySelectorAll("[data-activity]"), function (node) {
          try { write(node); } catch (e) { /* A broken node must not stop the other chips or polling. */ }
        });
      } catch (e) { /* Invalidation never throws back into the page's fault handler. */ }
    }
    function lifecycle() { generation++; invalidate(); }
    function visible() { return doc.visibilityState === "visible"; }
    doc.addEventListener("visibilitychange", function () { lifecycle(); if (visible()) immediate = true; });
    doc.addEventListener("freeze", lifecycle);
    doc.addEventListener("resume", lifecycle);
    root.addEventListener("pagehide", lifecycle);
    root.addEventListener("pageshow", lifecycle);

    return {
      invalidate: invalidate,
      clear: function () {
        fresh = false;
        ["detail-activity", "conv-activity"].forEach(function (id) {
          var node = doc.getElementById(id);
          node.textContent = "";
          node.removeAttribute("data-activity");
        });
      },
      request: function () {
        var poll = { generation: generation, started: root.performance.now(), immediate: immediate && visible() };
        if (poll.immediate) immediate = false;
        return poll;
      },
      received: function (poll, aborted) {
        fresh = visible() && poll.generation === generation && !aborted &&
          root.performance.now() - poll.started < abortMs;
      },
      fresh: function () { return fresh && visible(); }
    };
  }

  var exported = { WORDS: WORDS, write: write, neutralize: neutralize, create: create };
  root.DeskActivityView = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
