// Compare the browser's markup, not form state or listeners. The callers
// put everything captured by a listener in the compared markup.
(function (root) {
  "use strict";

  var Activity = root.DeskActivityView || require("./activity_view.js");

  function sameMarkup(container, freshChildren) {
    var fresh = freshChildren.innerHTML;
    if (container.innerHTML === fresh) return true;
    if (!container.querySelectorAll("[data-activity]").length) return false;
    // Normalize only a detached copy so a kept Working dot keeps pulsing.
    var comparison = container.cloneNode(true);
    Activity.neutralize(comparison);
    return comparison.innerHTML === fresh;
  }

  function replaceIfChanged(container, freshChildren) {
    if (sameMarkup(container, freshChildren)) return;
    while (container.firstChild) container.removeChild(container.firstChild);
    while (freshChildren.firstChild) container.appendChild(freshChildren.removeChild(freshChildren.firstChild));
  }

  var exported = { replaceIfChanged: replaceIfChanged };
  root.DeskStableDom = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
