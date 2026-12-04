"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { page } = require("./page_harness.js");

test("activity words, invalid and absent readings, and unsettled freshness", () => {
  const h = page(), { write } = h.win.DeskActivityView;
  const node = h.document.createElement("span");
  for (const [value, word] of Object.entries({ working: "Working", idle: "Idle", closed: "Not running", unknown: "Activity unknown" })) {
    write(node, { activity: value }, true);
    assert.equal(node.getAttribute("data-activity"), value);
    assert.equal(node.textContent, word);
    assert.equal(node.firstChild.getAttribute("aria-hidden"), "true");
  }
  for (const [target, fresh] of [[{}, true], [null, true], [{ activity: "__proto__" }, true], [{ activity: "working" }, false]]) {
    write(node, target, fresh);
    assert.equal(node.getAttribute("data-activity"), "unknown");
    assert.equal(node.textContent, "Activity unknown");
  }
});
