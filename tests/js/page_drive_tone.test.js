"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, voiceSend, PATH, POLL, L, settle } = require("./page_harness.js");
const { G } = require("./grant_ids.js");

function tile(h) { return h.$("drive-grid").querySelectorAll("[data-binding]")[0]; }

async function driving(opts) {
  const h = await paired(undefined, { hash: "#drive", ...opts });
  tile(h).click();
  await settle();
  await h.answer(PATH.STATE, 200, snap());
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.state(), "Listening.");
  return h;
}

async function silentEnd(h) {
  await h.answer(POLL, 503, { error: "unavailable" });
  assert.match(h.state(), /Conversation ended: .*503/);
  assert.equal(h.said.length, 0);
}

test("a silent Drive end sounds once and blocks Start through its actual end and guard", async () => {
  const h = await driving();
  await silentEnd(h);
  const notes = h.contexts[0].notes;
  assert.equal(notes.length, 2);
  assert.ok(notes[0].frequency.value > notes[1].frequency.value);
  h.$("conv-end").click();
  assert.equal(tile(h).disabled, true);
  notes[0].end();
  assert.equal(tile(h).disabled, true);
  notes[1].end();
  assert.equal(tile(h).disabled, true);
  await h.advance(L.LIMITS.GUARD_MS);
  assert.equal(tile(h).disabled, false);
  assert.equal(notes.length, 2);
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 1);
});

test("a closing cue, hidden ending, or unresolved AudioContext unlock never schedules a tone", async () => {
  const cued = await driving();
  cued.$("conv-end").click();
  assert.match(cued.utt().text, /End was tapped/);
  cued.utt().fire("end");
  assert.equal(cued.contexts[0].notes.length, 0);

  const hidden = await driving();
  hidden.document.visibilityState = "hidden";
  await hidden.fire("visibilitychange");
  hidden.document.visibilityState = "visible";
  await hidden.fire("visibilitychange");
  assert.equal(hidden.contexts[0].notes.length, 0);

  const pending = await driving({ holdAudioResume: true });
  await silentEnd(pending);
  pending.contexts[0].resumed();
  await settle();
  await pending.fire("synth:voiceschanged");
  assert.equal(pending.contexts[0].notes.length, 0);
});

for (const fence of ["freeze", "window:pagehide", "hide", "Desk switch", "401", "412", "fallback"]) {
  test(`${fence} disconnects every scheduled tone before releasing its guard`, async () => {
    const h = await driving();
    await silentEnd(h);
    const ctx = h.contexts[0];
    ctx.state = "suspended";
    let releaseResume;
    if (fence === "hide") {
      h.document.visibilityState = "hidden";
      await h.fire("visibilitychange");
    } else if (fence === "401") {
      await h.answer(PATH.RELEASE, 401, { error: "unauthorized" });
    } else if (fence === "412") {
      await h.answer(PATH.RELEASE, 412, { error: "stale page" });
      assert.equal(h.$("drive").inert, true);
    } else if (fence === "Desk switch") {
      h.$("conv-end").click();
      h.$("drive-toggle").click();
      assert.equal(h.document.body.getAttribute("data-view"), null);
    } else if (fence === "fallback") {
      h.$("conv-end").click();
      await h.advance(2000);
      assert.equal(tile(h).disabled, true);
      await h.advance(L.LIMITS.GUARD_MS);
      assert.equal(tile(h).disabled, false);
      const resume = ctx.resume.bind(ctx);
      ctx.resume = () => new Promise((resolve) => { releaseResume = () => resume().then(resolve); });
      tile(h).click();
      await settle();
      assert.equal(h.pending(PATH.STATE).length, 1);
    } else await h.fire(fence);
    assert.ok(ctx.notes.every((n) => n.disconnected && n.stoppedAt === undefined));
    if (fence === "fallback") {
      assert.equal(ctx.state, "suspended");
      await h.answer(PATH.STATE, 200, snap());
      await h.answer(PATH.GRANT, 200, { grant: G.g2, expires_in: 15 });
      assert.equal(h.state(), "Listening.");
      releaseResume();
      await settle();
      assert.equal(ctx.state, "running");
      assert.equal(h.state(), "Listening.");
    }
    ctx.notes.forEach((n) => n.end());
    assert.equal(ctx.notes.length, 2);
  });
}


test("the send's late body amends the end reason without replaying its tone", async () => {
  const h = await driving();
  await voiceSend(h, "test words");
  const response = await h.headers(PATH.SEND, 409);
  assert.match(h.state(), /HTTP 409/);
  const ctx = h.contexts[0];
  assert.equal(ctx.notes.length, 2);
  ctx.notes[1].end();
  await response.arrive({ error: "busy" });
  assert.match(h.state(), /not sent: busy/);
  assert.equal(ctx.notes.length, 2);
  await h.answer(POLL, 200, snap());
  assert.equal(ctx.notes.length, 2);
});
