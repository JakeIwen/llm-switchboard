// Compare the browser's markup, not form state or listeners. The callers
// put everything captured by a listener in the compared markup.
(function (root) {
  "use strict";

  var Activity = root.DeskActivityView || require("./activity_view.js");

  function element(document, tag, props, kids) {
    var node = document.createElement(tag);
    Object.keys(props || {}).forEach(function (k) {
      if (k === "text") node.textContent = props[k];
      else if (k === "class") node.className = props[k];
      else node.setAttribute(k, props[k]);
    });
    (kids || []).forEach(function (kid) { node.appendChild(kid); });
    return node;
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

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
    clear(container);
    while (freshChildren.firstChild) container.appendChild(freshChildren.removeChild(freshChildren.firstChild));
  }

  var exported = { replaceIfChanged: replaceIfChanged, element: element, clear: clear };
  root.DeskStableDom = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
