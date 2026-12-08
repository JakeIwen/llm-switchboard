// A retired page (a 412) offers no pause control and confirms no pause it did not save.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, rq, PATH, POLL, settle } = require("./page_harness.js");
const { KEY, DRIVE, control, reachable, tile, tap, pauseNow, listening, cueEnds } = require("./pause_fixture.js");

// ---- A retired page --------------------------------------------------------

test("after a 412 no pause control can be used and nothing is latched or confirmed", async () => {
  const h = await paired(snap({ requests: [rq("other", "pending", undefined)] }));
  await h.answer(POLL, 412, { error: "stale page" });
  assert.equal(h.$("banner-retired").hidden, false);
  assert.deepEqual(reachable(h), [], "no pause control is on offer");
  const before = { ...h.store };
  const page = control.page(h);
  if (page) { page.click(); tap(h, page); }
  assert.equal(h.pause.on(), false, "no latch");
  assert.equal(page ? page.textContent : "Pause listening", "Pause listening", "no label change");
  assert.equal(h.$("listen-pause-line").textContent, "", "no paused line");
  assert.deepEqual(h.store, before);
  assert.equal(h.store[KEY], undefined);
});

test("a conversation open at the 412 offers no pause control either", async () => {
  const h = await listening(await paired());
  await h.answer(PATH.BEAT, 412, { error: "stale page" }).catch(() => {});
  await h.answer(POLL, 412, { error: "stale page" }).catch(() => {});
  for (const node of [control.page(h), control.overlay(h)]) if (node) node.click();
  assert.equal(h.pause.on(), false);
  assert.equal(h.store[KEY], undefined);
});

