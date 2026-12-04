// Compare the browser's markup, not form state or listeners. The callers
// put everything captured by a listener in the compared markup.
(function (root) {
  "use strict";

  var Activity = root.DeskActivityView || require("./activity_view.js");

  function replaceIfChanged(container, freshChildren) {
    Activity.neutralize(container);
    if (container.innerHTML === freshChildren.innerHTML) return;
    while (container.firstChild) container.removeChild(container.firstChild);
    while (freshChildren.firstChild) container.appendChild(freshChildren.removeChild(freshChildren.firstChild));
  }

  var exported = { replaceIfChanged: replaceIfChanged };
  root.DeskStableDom = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
