"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { page, paired } = require("./page_harness.js");

const KEY = "desk-theme";
const mode = (h) => h.document.documentElement.dataset.theme;
const label = (h) => h.$("theme-label").textContent;

test("Settings cycles and remembers Auto, Light and Dark across loads", async () => {
  const h = await paired();
  h.$("settings-toggle").click();
  const button = h.$("theme-toggle");
  assert.equal(h.$("settings").hidden, false);
  assert.equal(mode(h), "auto");
  assert.equal(label(h), "Theme: Auto");
  assert.match(button.getAttribute("aria-label"), /device setting.*Light theme/);
  for (const [choice, text, next] of [["light", "Light", "Dark"], ["dark", "Dark", "Auto"], ["auto", "Auto", "Light"]]) {
    button.click();
    assert.equal(mode(h), choice);
    assert.equal(label(h), "Theme: " + text);
    assert.ok(button.title.endsWith(`Tap for ${next} theme.`));
    const reloaded = page({ stored: h.store });
    assert.equal(mode(reloaded), choice);
    assert.equal(label(reloaded), "Theme: " + text);
  }
});

test("unrecognized and unavailable storage still allow a choice for this load", () => {
  for (const storageThrows of [{}, { get: true, set: true }, { access: true }]) {
    const h = page({ stored: { [KEY]: "invalid" }, storageThrows });
    assert.equal(mode(h), "auto");
    h.$("theme-toggle").click();
    assert.equal(mode(h), "light");
    assert.equal(label(h), "Theme: Light");
    assert.equal(h.store[KEY], Object.keys(storageThrows).length ? "invalid" : "light");
  }
});
