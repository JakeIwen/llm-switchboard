"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { page } = require("./page_harness.js");

test("same markup (apart from chip values) keeps buttons and their focus", () => {
  const h = page(), { replaceIfChanged } = h.win.DeskStableDom, { write } = h.win.DeskActivityView;
  function tree(value) {
    const container = h.document.createElement("div"), button = h.document.createElement("button");
    button.textContent = "name";
    const chip = h.document.createElement("span");
    write(chip, { activity: value }, true);
    button.appendChild(chip);
    container.appendChild(button);
    return container;
  }
  for (const change of [b => b.setAttribute("data-key", "new"), b => b.textContent = "changed",
                        b => b.appendChild(h.document.createElement("i"))]) {
    const old = tree("working"), incoming = tree("unknown"), button = old.firstChild;
    button.focus();
    replaceIfChanged(old, incoming);
    assert.equal(old.firstChild, button);
    assert.equal(h.document.activeElement, button);
    const next = incoming.firstChild;
    change(next);
    replaceIfChanged(old, incoming);
    assert.equal(old.firstChild, next);
    assert.equal(h.document.activeElement, null);
  }
});
