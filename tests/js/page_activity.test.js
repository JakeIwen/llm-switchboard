"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { PATH, POLL, paired, snap, target, rq, playFor, listen, settle, tapRefresh, repaired, tapTicket, L } = require("./page_harness.js");

function withActivity(value, extra) {
  return snap({ targets: [target("s1", { activity: value })], ...extra });
}
function chip(node) { return node.getAttribute("data-activity"); }
function listChip(h) { return h.target("s1").querySelectorAll("[data-activity]")[0]; }
function shows(h, value) {
  assert.equal(chip(listChip(h)), value);
  if (!h.$("detail").hidden) assert.equal(chip(h.$("detail-activity")), value);
  if (!h.$("conv-overlay").hidden && !h.$("conv-activity").hidden) assert.equal(chip(h.$("conv-activity")), value);
}

async function tapTarget(h, id) { h.target(id).click(); await settle(); }

async function lifecycle(h, visibility) {
  h.document.visibilityState = visibility;
  await h.fire("visibilitychange");
}

test("full activity-only and same-version renders keep controls, draft, and focus", async () => {
  const first = withActivity("working", { requests: [rq("answer", "answered", "original")],
    targets: [target("s1", { activity: "working" }), target("s2")], links: [{ host: "mac", state: "up" }] });
  const h = await paired(first);
  await tapTarget(h, "s1");
  h.$("enroll-input").value = "typed";
  h.$("enroll-host").value = "mac";
  const option = h.$("enroll-host").children[1], settings = h.$("enroll-list").firstChild;
  const keep = h.target("s2"), play = playFor(h, "answer");
  keep.focus();
  tapTicket(h);
  await h.answer(PATH.TICKET, 200, { ticket: "tap-ticket" });
  h.$("review-btn").click();
  assert.equal(h.$("review").hidden, false);
  const stableState = () => [h.$("draft").value, h.$("detail-title").textContent, h.$("review").hidden,
    h.$("send-result").textContent, h.state(), h.said.length];
  const before = stableState();
  const next = { ...first, version: first.version + 1, targets: [{ ...first.targets[0], activity: "idle" }, first.targets[1]] };
  for (const snapshot of [next, next]) {
    await h.answer(POLL, 200, snapshot);
    shows(h, "idle");
    assert.deepEqual(stableState(), before);
    assert.equal(h.target("s2"), keep);
    assert.equal(playFor(h, "answer"), play);
    assert.equal(h.$("enroll-list").firstChild, settings);
    assert.equal(h.$("enroll-host").children[1], option);
    assert.equal(h.$("enroll-host").value, "mac");
    assert.equal(h.$("enroll-input").value, "typed");
    assert.equal(h.document.activeElement, keep);
  }
  play.click();
  assert.equal(h.utt().text, "original");
  await h.answer(POLL, 200, { ...next, requests: [rq("answer", "answered", "changed")] });
  assert.notEqual(playFor(h, "answer"), play);
  playFor(h, "answer").click();
  assert.equal(h.utt().text, "changed");
  keep.click();
  assert.equal(h.$("detail-title").textContent, "label s2");
});

test("a kept Working chip keeps the same dot through repeated full renders", async () => {
  const first = withActivity("working"), h = await paired(first);
  const button = h.target("s1"), activity = listChip(h), dot = activity.firstChild;
  const next = { ...first, version: first.version + 1 };
  for (const snapshot of [next, next]) {
    await h.answer(POLL, 200, snapshot);
    assert.equal(h.target("s1"), button);
    assert.equal(listChip(h), activity);
    assert.equal(chip(activity), "working");
    assert.equal(activity.firstChild, dot);
  }
  await h.answer(POLL, 200, withActivity("working", { targets: [target("s1", { label: "changed", activity: "working" })] }));
  assert.notEqual(h.target("s1"), button);
});

test("overlay uses the real destination and a due controller timer runs in an activity-only snapshot", async () => {
  const initial = withActivity("working"), h = await paired(initial);
  await tapTarget(h, "s1");
  await listen(h, undefined, initial);
  shows(h, "working");
  assert.equal(h.$("conv-activity").hidden, false);
  await h.answer(POLL, 200, withActivity("idle"));
  shows(h, "idle");
  h.jump(L.LIMITS.IDLE_MS);
  // Advance a poll in the same page; the controller settles overdue limits
  // itself before the harness runs any timer callback.
  await h.answer(POLL, 200, withActivity("working"));
  assert.equal(h.$("conv-activity").hidden, true);
  assert.match(h.state(), /ended/i);
});

test("the overlay follows the next conversation destination, not the first one", async () => {
  const first = snap({ targets: [target("s1", { activity: "working" }), target("s2", { activity: "closed" })] });
  const h = await paired(first);
  await tapTarget(h, "s1");
  await listen(h, undefined, first);
  assert.equal(chip(h.$("conv-activity")), "working");
  h.$("conv-end").click();
  await settle();
  assert.equal(h.$("conv-activity").hidden, true);
  h.utt().fire("end");
  await h.advance(L.LIMITS.GUARD_MS);
  h.$("conv-end").click();
  await tapTarget(h, "s2");
  await listen(h, undefined, first);
  assert.equal(h.$("conv-activity").hidden, false);
  assert.equal(chip(h.$("conv-activity")), "closed");
});

test("hide, show, freeze, resume, pagehide and pageshow invalidate; one immediate poll follows a show", async () => {
  const h = await paired(withActivity("idle"));
  await tapTarget(h, "s1");
  await lifecycle(h, "hidden");
  shows(h, "unknown");
  await h.answer(POLL, 200, withActivity("working"));
  shows(h, "unknown");
  assert.equal(h.pending(POLL).length, 1);
  await lifecycle(h, "visible");
  h.jump(2000);
  await h.answer(POLL, 200, withActivity("closed", { targets: [target("s1", { activity: "closed", label: "applied" })] }));
  assert.equal(h.$("detail-title").textContent, "applied");
  shows(h, "unknown");
  await h.answer(PATH.STATE, 200, withActivity("working"));
  shows(h, "working");
  assert.equal(h.pending(PATH.STATE).length, 0);
  for (const event of ["freeze", "resume", "window:pagehide", "window:pageshow"]) {
    await h.fire(event);
    shows(h, "unknown");
    await h.answer(POLL, 200, withActivity("idle"));
    shows(h, "unknown");
    await h.answer(POLL, 200, withActivity("idle"));
    shows(h, "idle");
  }
});

test("abort timer and elapsed deadline independently disqualify a late response", async () => {
  for (const timerFirst of [true, false]) {
    const h = await paired(withActivity("working"));
    h.honorAbort = false;
    if (timerFirst) {
      await h.advance(35000);
      h.jump(-1); // Make elapsed alone pass; the abort still fired.
    } else h.jump(35000);
    await h.answer(POLL, 200, withActivity("idle"));
    shows(h, "unknown");
    await h.answer(POLL, 200, withActivity("idle"));
    shows(h, "idle");
  }
});

test("poll loss and render faults invalidate without rebuilding; successful renders repair", async () => {
  const h = await paired(withActivity("working"));
  await tapTarget(h, "s1");
  h.pending(POLL)[0].fail();
  await settle();
  assert.equal(h.$("conn").textContent, "Disconnected, retrying");
  shows(h, "unknown");
  await h.advance(1000);
  await h.answer(POLL, 200, withActivity("idle"));
  shows(h, "idle");
  const real = h.win.DeskStableDom.replaceIfChanged;
  let fault = 0;
  h.win.DeskStableDom.replaceIfChanged = (container, next) => {
    if (container === h.$("enroll-list") && fault) {
      if (container.firstChild) container.removeChild(container.firstChild);
      throw new Error("render fault");
    }
    return real(container, next);
  };
  const same = withActivity("working");
  for (fault = 1; fault <= 2; fault++) {
    await h.answer(POLL, 200, same);
    shows(h, "unknown");
    assert.equal(h.$("enroll-list").firstChild, null);
    assert.match(h.$("conn").textContent, /Page error/);
  }
  fault = 0;
  await h.answer(POLL, 200, same);
  shows(h, "working");
  assert.ok(h.$("enroll-list").firstChild);
});

test("a fault drawing a chip's decorative dot cannot leave a stale word on screen", async () => {
  const h = await paired(withActivity("idle"));
  await tapTarget(h, "s1");
  const detail = h.$("detail-activity"), insert = detail.insertBefore;
  detail.insertBefore = () => { throw new Error("decorative render fault"); };
  await h.answer(POLL, 200, withActivity("working"));
  shows(h, "unknown");
  assert.equal(detail.textContent, "Activity unknown");
  assert.equal(detail.firstChild, null);
  detail.insertBefore = insert;
  await h.answer(POLL, 200, withActivity("working"));
  shows(h, "working");
  assert.equal(detail.firstChild.getAttribute("aria-hidden"), "true");
});

test("tap refresh, earlier pairing poll, and conversation fetch cannot supply display freshness", async () => {
  const h = await paired(withActivity("working"));
  await tapTarget(h, "s1");
  const refresh = await tapRefresh(h);
  refresh.answer(200, withActivity("idle"));
  await settle();
  shows(h, "working");
  const earlier = await repaired(h);
  earlier.answer(200, withActivity("working"));
  await settle();
  shows(h, "unknown");
  await tapTarget(h, "s1");
  await listen(h, undefined, withActivity("working"));
  shows(h, "unknown");
  await h.answer(POLL, 200, withActivity("idle"));
  shows(h, "idle");
});

test("401 clears both fixed chips while 412 keeps the snapshot but invalidates it", async () => {
  const h = await paired(withActivity("working"));
  await tapTarget(h, "s1");
  await listen(h, undefined, withActivity("idle"));
  await h.answer(POLL, 401, { error: "unauthorized" });
  await lifecycle(h, "hidden");
  await lifecycle(h, "visible");
  for (const id of ["detail-activity", "conv-activity"]) {
    assert.equal(chip(h.$(id)), null);
    assert.equal(h.$(id).textContent, "");
  }
  assert.equal(h.$("targets").firstChild, null);
  const retired = await paired(withActivity("working"));
  await retired.answer(POLL, 412, { error: "stale page" });
  shows(retired, "unknown");
  assert.ok(retired.target("s1"));
});
