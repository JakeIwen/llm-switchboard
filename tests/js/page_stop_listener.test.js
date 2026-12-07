"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, target, rq, playFor, settle, converse, tapRefresh, PATH, POLL, L } = require("./page_harness.js");
const LIMITS = L.LIMITS;
const stop = (h) => h.$("page-playback").firstChild;
const reply = (id, words = "A reply.", over) => ({ ...rq(id, "answered", words), ...over });
const tile = (h, id = "s1") => h.$("drive-grid").querySelectorAll("[data-binding]")
  .find((t) => t.getAttribute("data-session") === id);
const after = (h, requests, targets) => h.answer(POLL, 200, snap({ requests, ...(targets ? { targets } : {}) }));

for (const mode of ["Desk auto", "Desk Play", "Drive tile", "Drive auto"]) {
  test(`${mode}: a stop-only listener starts at utterance start and a spoken interim stops exactly that playback`, async () => {
    const r = reply("r"), drive = mode.startsWith("Drive"), auto = mode.endsWith("auto");
    const initial = !drive && !auto ? [r] : [];
    const h = await paired(snap({ requests: initial }), { hash: drive ? "#drive" : "" });
    if (!initial.length) await after(h, [r]);
    if (auto && drive) await h.advance(0);
    else if (!auto) (drive ? tile(h) : playFor(h, "r")).click();
    const u = h.utt();
    assert.ok(u);
    assert.equal(h.recs.length, 0);
    u.fire("start");
    assert.equal(h.recs.length, 1);
    const rec = h.rec();
    rec.hear("unrelated words", true);
    assert.ok(stop(h));
    rec.hear("Hey, stop it please", false);
    assert.equal(rec.aborts, 1);
    assert.equal(stop(h), null);
    rec.hear("send it", true);
    rec.end();
    await h.advance(LIMITS.STOP_RESTART_MS);
    assert.equal(h.recs.length, 1);
    assert.equal(h.$("draft").value, "");
    assert.equal(h.all(PATH.TICKET).length, 0);
    assert.equal(h.all(PATH.SEND).length, 0);
    assert.equal(h.$("stop-listener-warning").hidden, true);
  });
}

test("the old stop control cannot stop a replacement or move its mic to the draft", async () => {
  const a = reply("a"), b = reply("b", "Another reply.");
  const h = await paired(snap({ requests: [a, b] }));
  h.cancelTiming = "never";
  playFor(h, "a").click();
  h.utt().fire("start");
  const u = h.utt(), rec = h.rec(), stale = stop(h);
  playFor(h, "b").click();
  h.utt().fire("start");
  assert.equal(rec.aborts, 1);
  assert.equal(h.recs.length, 1);
  const cancels = h.synth.cancels;
  stale.click();
  rec.hear("stop it", false);
  u.fire("error", { error: "canceled" });
  assert.equal(h.synth.cancels, cancels);
  assert.ok(stop(h));
  rec.end();
  assert.equal(h.recs.length, 2);
  h.rec().hear("stop it");
  assert.equal(stop(h), null);
  assert.equal(h.synth.cancels, cancels + 1);
});

for (const method of ["button", "hash"]) {
  test(`Stop it survives a ${method} switch and the target disappearing`, async () => {
    const t = target("s2"), r = reply("other", "Other target.", { session_id: "s2" });
    const h = await paired(snap({ targets: [target("s1"), t] }), { hash: "#drive" });
    await after(h, [r], [target("s1"), t]);
    await h.advance(0);
    h.utt().fire("start");
    const button = stop(h), rec = h.rec();
    assert.equal(button.textContent, L.PHRASES[L.EV.STOP_REPLY]);
    assert.equal(button.getAttribute("aria-describedby"), "playback-context");
    assert.equal(h.$("page-playback").querySelectorAll("[id]")[0].textContent, "Reading label s2");
    if (method === "button") h.$("drive-toggle").click();
    else { h.win.location.hash = ""; await h.fire("window:hashchange"); }
    assert.equal(h.document.body.getAttribute("data-view"), null);
    assert.equal(stop(h), button);
    await after(h, [], [target("s1")]);
    assert.equal(stop(h), button);
    assert.equal(rec.aborts, 0);
    rec.hear("stop it");
    assert.equal(stop(h), null);
  });
}

test("an error and its end restart once; three quick ends give up on this utterance", async () => {
  const h = await paired();
  await after(h, [reply("r")]);
  h.utt().fire("start");
  for (let count = 1; count <= LIMITS.QUICK_ENDS; count++) {
    const rec = h.rec();
    rec.error("no-speech");
    assert.equal(h.recs.length, count);
    rec.end();
    rec.end();
    await h.advance(LIMITS.STOP_RESTART_MS);
  }
  assert.equal(h.recs.length, LIMITS.QUICK_ENDS);
  assert.ok(stop(h));
});

for (const [event, warning] of [["error", /cut short/], ["early end", /cut short/], ["watchdog", /stalled/]]) {
  test(`${event} during stop recognition suspends it for the page load`, async () => {
    const h = await paired(), r = reply("r", "Words ".repeat(12));
    h.onRecAbort = (rec) => rec.end();
    await after(h, [r]);
    const u = h.utt();
    u.fire("start");
    if (event === "watchdog") await h.advance(L.estimateMs(u.text) * L.SPEECH_DEADLINE_FACTOR);
    else u.fire(event === "error" ? "error" : "end", { error: "synthesis-failed" });
    assert.match(h.$("stop-listener-warning").textContent, warning);
    playFor(h, "r").click();
    h.utt().fire("start");
    assert.equal(h.recs.length, 1);
  });
}

test("not-allowed suspends recognition; the settings switch persists disabling it, without cutting playback", async () => {
  const h = await paired(), r = reply("r");
  await after(h, [r]);
  h.utt().fire("start");
  const rec = h.rec();
  rec.error("not-allowed");
  rec.end();
  assert.match(h.$("stop-listener-warning").textContent, /permission/);
  assert.ok(stop(h));
  const box = h.$("stop-listener-enabled");
  box.checked = false;
  box.dispatch("change");
  assert.equal(h.store["desk.stopit"], "off");
  assert.equal(h.synth.speaking, true);
  const reload = await paired(undefined, { stored: h.store });
  await after(reload, [r]);
  reload.utt().fire("start");
  assert.equal(reload.recs.length, 0);
});

test("a release timeout still fails closed if saving the switch throws", async () => {
  const h = await paired();
  h.storageThrows.set = true;
  await after(h, [reply("r")]);
  h.utt().fire("start");
  stop(h).click();
  await h.advance(LIMITS.STOP_RELEASE_MS);
  assert.match(h.$("stop-listener-warning").textContent, /Turn off 'Listen for stop it' in Settings after reloading/);
  assert.equal(h.$("dictate").disabled, true);
  h.rec().end();
  await h.advance(L.estimateMs(h.utt().text) * L.SPEECH_DEADLINE_FACTOR);
  assert.equal(h.$("dictate").disabled, false);
  assert.match(h.$("stop-listener-warning").textContent, /mic has closed/);
  playFor(h, "r").click();
  h.utt().fire("start");
  assert.equal(h.recs.length, 1);
  h.utt().fire("end");
  const box = h.$("stop-listener-enabled");
  box.checked = true;
  box.dispatch("change");
  playFor(h, "r").click();
  h.utt().fire("start");
  assert.equal(h.recs.length, 2);
  assert.equal(h.$("stop-listener-warning").hidden, true);
});

for (const [cause, warning] of [["permission denial", /permission was denied/],
  ["suspect early end", /speech was cut short/], ["speech watchdog", /speech stalled/]]) {
  test(`${cause} still suspends the stop listener after a release timeout and late end`, async () => {
    const h = await paired(), r = reply("r", cause === "permission denial" ? "A reply." : "Words ".repeat(12));
    await after(h, [r]);
    const u = h.utt();
    u.fire("start");
    const rec = h.rec();
    if (cause === "permission denial") { rec.error("not-allowed"); u.fire("end"); }
    else if (cause === "suspect early end") u.fire("end");
    else await h.advance(L.estimateMs(u.text) * L.SPEECH_DEADLINE_FACTOR);
    const line = h.$("stop-listener-warning");
    assert.match(line.textContent, warning);
    await h.advance(LIMITS.STOP_RELEASE_MS);
    assert.match(line.textContent, /The mic did not close/);
    assert.equal(h.$("dictate").disabled, true);
    rec.end();
    const box = h.$("stop-listener-enabled");
    box.checked = true;
    box.dispatch("change");
    playFor(h, "r").click();
    h.utt().fire("start");
    assert.equal(h.recs.length, 1, "turning on the switch cannot lift a page-load suspension");
    assert.match(line.textContent, warning);
    assert.doesNotMatch(line.textContent, /mic did not close|Turn it on again in Settings/);
    const reloaded = await paired(undefined, { stored: h.store });
    await after(reloaded, [r]);
    reloaded.utt().fire("start");
    assert.equal(reloaded.recs.length, 1);
  });
}

test("Dictate prevents Desk auto and Play; already playing audio prevents Dictate", async () => {
  const h = await paired();
  h.$("dictate").click();
  await settle();
  await after(h, [reply("r")]);
  assert.equal(h.said.length, 0);
  assert.equal(playFor(h, "r").disabled, true);
  assert.match(h.$("replies").textContent, /Dictate is listening/);
  h.$("dictate").click();
  playFor(h, "r").click();
  assert.equal(h.said.length, 1);
  assert.equal(h.$("dictate").disabled, true);
  h.$("dictate").click();
  assert.equal(h.recs.length, 1);
});

for (const fence of ["visibilitychange", "freeze", "window:pagehide", "401", "412"]) {
  test(`${fence} invalidates the old stop listener before the engine handles the cancel`, async () => {
    const h = await paired();
    await after(h, [reply("r")]);
    h.utt().fire("start");
    const rec = h.rec(), u = h.utt(), abortCounts = [];
    const cancel = h.synth.cancel.bind(h.synth);
    h.cancelTiming = "sync";
    h.synth.cancel = () => {
      abortCounts.push(rec.aborts);
      rec.hear("stop it", false);
      cancel();
    };
    if (fence === "401" || fence === "412") await h.answer(POLL, Number(fence), { error: "lost activation" });
    else {
      if (fence === "visibilitychange") h.document.visibilityState = "hidden";
      await h.fire(fence);
    }
    assert.ok(abortCounts.length > 0);
    assert.ok(abortCounts.every((count) => count === 1));
    assert.equal(stop(h), null);
    assert.equal(h.$("stop-listener-warning").hidden, true);
    rec.hear("send it", true);
    rec.end();
    u.fire("end");
    await h.advance(LIMITS.STOP_RESTART_MS);
    assert.equal(h.recs.length, 1);
    assert.equal(h.all(PATH.TICKET).length, 0);
  });
}


for (const code of ["service-not-allowed", "audio-capture", "not-allowed"]) {
  test(`${code} ends only the allowed scope of stop recognition`, async () => {
    const h = await paired(), a = reply("a"), b = reply("b", "Another reply.");
    await after(h, [a]);
    h.utt().fire("start");
    const rec = h.rec();
    rec.error(code);
    rec.end();
    await h.advance(LIMITS.STOP_RESTART_MS);
    assert.equal(h.recs.length, 1);
    assert.ok(stop(h), "recognition errors must not cut the reply");
    h.utt().fire("end");
    await h.advance(LIMITS.GUARD_MS);
    await after(h, [a, b]);
    h.utt().fire("start");
    assert.equal(h.recs.length, code === "not-allowed" ? 1 : 2);
    assert.equal(h.$("stop-listener-warning").hidden, code !== "not-allowed");
  });
}

test("an unreleased listener ignores results and errors after a 401 purges its playback", async () => {
  const h = await paired(), secret = "private reply words";
  await after(h, [reply("r", secret)]);
  const u = h.utt();
  u.fire("start");
  const rec = h.rec();
  await h.answer(POLL, 401, { error: "lost activation" });
  const cancels = h.synth.cancels;
  rec.hear("stop it", false);
  rec.error("not-allowed");
  u.fire("end");
  await h.advance(LIMITS.STOP_RESTART_MS);
  assert.equal(h.synth.cancels, cancels);
  assert.equal(h.recs.length, 1);
  assert.equal(stop(h), null);
  assert.equal(h.$("replies").textContent.includes(secret), false);
  assert.equal(h.$("stop-listener-warning").hidden, true);
  assert.equal(h.all(PATH.TICKET).length, 0);
  assert.equal(h.all(PATH.SEND).length, 0);
});

for (const release of [true, false]) {
  test(`page playback ${release ? "waits for Dictate's end" : "keeps its tap when Dictate never releases"}`, async () => {
    const h = await paired();
    h.$("dictate").click();
    const dictate = h.rec();
    h.$("dictate").click();
    await after(h, [reply("r", "Words ".repeat(30))]);
    h.utt().fire("start");
    assert.equal(h.recs.length, 1);
    assert.equal(h.synth.speaking, true);
    assert.equal(dictate.aborts, 1);
    if (release) {
      dictate.end();
      assert.equal(h.recs.length, 2);
      assert.equal(h.synth.speaking, true);
    } else {
      await h.advance(LIMITS.STOP_RELEASE_MS + 1);
      assert.equal(h.recs.length, 1);
      assert.equal(h.synth.speaking, true);
      assert.equal(h.$("stop-listener-warning").hidden, true);
      stop(h).click();
      assert.equal(stop(h), null);
      await settle();
      assert.equal(h.synth.speaking, false);
      assert.equal(h.$("stop-listener-warning").hidden, true);
    }
  });
}

test("Drive and drafting controls distinguish speaking from a closing stop-only mic", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await after(h, [reply("r")]);
  await h.advance(0);
  h.utt().fire("start");
  for (const id of ["drive-blocker", "conv-why", "dictate-why"]) {
    assert.ok(h.$(id).textContent.includes(L.BLOCKER.NOT_QUIET), id);
  }
  assert.equal(h.$("conv-start").disabled, true);
  assert.equal(h.$("dictate").disabled, true);
  stop(h).click();
  for (const id of ["drive-blocker", "conv-why", "dictate-why"]) {
    assert.ok(h.$(id).textContent.includes(L.BLOCKER.MIC_CLOSING), id);
  }
});

test("Desk playback Stop remains the same single reachable control inside an ended modal", async () => {
  const h = await paired();
  const refresh = await tapRefresh(h);
  refresh.answer(200, snap());
  await settle();
  await converse(h);
  h.$("conv-end").click();
  h.utt().fire("end");
  await h.advance(LIMITS.GUARD_MS);
  const r = reply("tap1");
  await after(h, [r]);
  assert.equal(h.$("page").inert, true);
  assert.equal(h.$("conv-overlay").hidden, false);
  assert.equal(h.utt().text, "A reply.");
  const old = stop(h);
  assert.ok(old);
  assert.ok(h.$("conv-overlay").querySelectorAll("[data-playback]").includes(old));
  assert.equal(h.$("page").querySelectorAll("[data-playback]").length, 0);
  old.click();
  assert.equal(stop(h), null);
  await settle();
  await h.advance(L.estimateMs("A reply.") * L.SPEECH_DEADLINE_FACTOR);
  await after(h, [r, reply("next", "Another reply.")]);
  const next = stop(h);
  assert.ok(next);
  assert.notEqual(next, old);
  old.click();
  assert.equal(stop(h), next);
  assert.equal(h.synth.speaking, true);
  const slot = h.$("page-playback");
  h.$("conv-end").click();
  assert.equal(slot.parentElement, h.$("page"));
  assert.equal(stop(h), next);
});

for (const early of [true, false]) {
  test(`quiet() revokes the stop-only session and restarts nothing; ${early ? "an early end is still" : "an ordinary end is not"} classified, with a delayed release`, async () => {
    const h = await paired(), r = reply("r", "Words ".repeat(12));
    await after(h, [r]);
    const u = h.utt();
    u.fire("start");
    const rec = h.rec(), cancels = h.synth.cancels;
    assert.equal(h.recs.length, 1);
    h.listener.quiet();
    assert.equal(rec.aborts, 1);
    rec.hear("stop it", false);
    rec.hear("stop it");
    assert.equal(h.synth.cancels, cancels, "revoked results stop nothing");
    assert.equal(h.synth.speaking, true, "the reply keeps playing");
    if (early) u.fire("end");
    await h.advance(1000);
    rec.end(); // the release arrives within STOP_RELEASE_MS
    await h.advance(LIMITS.STOP_RESTART_MS + 1000);
    if (!early) u.fire("end");
    await h.advance(LIMITS.STOP_RESTART_MS);
    assert.equal(h.recs.length, 1, "no restart after quiet()");
    const line = h.$("stop-listener-warning");
    if (early) assert.match(line.textContent, /cut short/);
    else assert.equal(line.hidden, true);
    assert.doesNotMatch(line.textContent, /mic did not close/);
    assert.equal(h.$("draft").value, "");
    assert.equal(h.all(PATH.TICKET).length, 0);
    assert.equal(h.all(PATH.SEND).length, 0);
  });
}
