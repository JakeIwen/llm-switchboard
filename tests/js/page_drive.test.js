"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { page, paired, repaired, snap, target, rq, voiceRq, PATH, POLL, L, settle, slowCancel, voiceSend, tapTicket, tapRefresh } = require("./page_harness.js");
const { G } = require("./grant_ids.js");
const { ACTION } = require("../../llm_switchboard/desk/static/drive_logic.js");
const STARTUP = "/desk/api/startup", ACK = STARTUP + "/ack", CLEAR = "/desk/api/clear";
const toggle = (h) => h.$("drive-toggle");
const driving = (h) => h.document.body.getAttribute("data-view") === "drive";
const tiles = (h) => h.$("drive-grid").querySelectorAll("[data-binding]");
const tile = (h, id = "s1") => tiles(h).find((t) => t.getAttribute("data-session") === id);
const command = (h, name) => h.$("drive-commands").querySelectorAll("[data-command]").find((b) => b.getAttribute("data-command") === name);
const lock = (id) => ({ lock_id: "k-" + id, request_id: "r-" + id, since: 1 });

async function start(h, s) {
  tile(h).click();
  await settle();
  await h.answer(PATH.STATE, 200, s || snap());
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.state(), "Listening.");
}

for (const opts of [{ hash: "#drive" }, { stored: { "desk.view": "drive" } }]) {
  test(`Drive waits for activation and restores ${opts.hash ? "the hash" : "the preference"}`, async () => {
    const booting = page({ ...opts, manualActivation: true });
    await settle();
    await booting.advance(2000);
    assert.equal(driving(booting), false);
    assert.equal(toggle(booting).hidden, true);
    const h = await paired(undefined, opts);
    assert.equal(driving(h), true);
    assert.equal(toggle(h).textContent, "Desk");
    toggle(h).click();
    assert.equal(driving(h), false);
    assert.equal(h.store["desk.view"], "desk");
    toggle(h).click();
    assert.equal(driving(h), true);
    assert.equal(h.store["desk.view"], "drive");
  });
}

test("a gesture that began on one Drive tile cannot start its replacement", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  h.touch(tile(h).firstChild, "pointerdown");
  const replacement = snap({ targets: [target("s2")] });
  await h.answer(POLL, 200, replacement);
  h.touch(tile(h, "s2"), "pointerup");
  h.touch(tile(h, "s2"), "click");
  assert.equal(h.pending(PATH.STATE).length, 0);
  h.touch(tile(h, "s2"), "pointerdown");
  h.touch(tile(h, "s2"), "pointercancel");
  h.touch(tile(h, "s2"), "click");
  assert.equal(h.pending(PATH.STATE).length, 0, "the cancelled touch's click cannot start the tile");
  h.touch(tile(h, "s2").firstChild, "pointerdown");
  h.touch(tile(h, "s2"), "pointerup");
  h.touch(tile(h, "s2"), "click");
  await h.answer(PATH.STATE, 200, replacement);
  assert.equal(h.pending(PATH.GRANT)[0].body.session_id, "s2");
});

test("Drive selection followed by Start uses the existing route, destination and modal", async () => {
  const s = snap({ targets: [target("s1"), target("s2")] });
  const h = await paired(s, { hash: "#drive" });
  const stale = tile(h, "s2");
  await h.answer(POLL, 200, snap({ targets: [target("s1"), target("s2", { generation: 4 })] }));
  stale.click();
  assert.equal(h.pending(PATH.STATE).length, 0);
  tile(h, "s2").click();
  await settle();
  await h.answer(PATH.STATE, 200, snap({ targets: [target("s1"), target("s2", { generation: 4 })] }));
  const grant = h.pending(PATH.GRANT)[0];
  assert.deepEqual(grant.body, { session_id: "s2", generation: 4, epoch: "e1" });
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  assert.equal(h.$("page").inert, true);
  assert.equal(h.$("drive-phase").textContent, "LISTENING");
  h.win.location.hash = "";
  await h.fire("window:hashchange");
  assert.equal(driving(h), true);
});

test("Drive cannot strand Desk drafts or Settings; current playback survives a view change", async () => {
  const h = await paired(snap({ requests: [rq("history", "answered", "silence")] }));
  tapTicket(h);
  assert.match(h.$("drive-why").textContent, /empty the draft/);
  h.$("draft").value = "";
  h.$("draft").dispatch("input");
  h.$("settings-toggle").click();
  assert.match(h.$("drive-why").textContent, /close Settings/);
  h.$("settings-toggle").click();
  var first = rq("desk", "answered", "read on Desk");
  await h.answer(POLL, 200, snap({ requests: [first] }));
  assert.equal(h.utt().text, "read on Desk");
  const stop = h.$("page-playback").firstChild;
  toggle(h).click();
  assert.equal(driving(h), true);
  assert.equal(h.$("page-playback").firstChild, stop);
  h.utt().fire("end");
  await h.advance(L.LIMITS.GUARD_MS);
  assert.match(tile(h).textContent, /Tap to talk/);
  assert.equal(tile(h).querySelectorAll("[data-status]")[0].getAttribute("data-status"), ACTION.START);
  const next = rq("drive", "answered", "new reply");
  await h.answer(POLL, 200, snap({ requests: [next, first] }));
  assert.equal(h.said.length, 1);
  const play = tile(h);
  assert.match(play.textContent, /Reply waiting/);
  h.document.visibilityState = "hidden";
  play.click();
  assert.equal(h.said.length, 1);
  h.document.visibilityState = "visible";
  play.click();
  assert.equal(h.utt().text, "label s1: new reply");
  assert.equal(tile(h).querySelectorAll("[data-status]")[0].textContent, L.PHRASES[L.EV.STOP_REPLY]);
  tile(h).click();
  await settle();
  assert.doesNotMatch(tile(h).textContent, /Reply waiting|Tap to talk/);
  play.click();
  assert.equal(h.said.length, 2);
  assert.equal(h.pending(PATH.STATE).length, 0, "stale Play must not start a conversation");
});

test("Drive waits for every Clear and its on-screen unknown result", async () => {
  const both = [target("s1", { lock: lock("one") }), target("s2", { lock: lock("two") })];
  const h = await paired(snap({ targets: both }));
  for (const id of ["s2", "s1"]) {
    h.target(id).click();
    h.$("clear-btn").click();
    assert.match(h.$("drive-why").textContent, /finish or cancel the confirmation/);
    h.$("clear-yes").click();
    assert.match(h.$("drive-why").textContent, /Clear is in progress/);
  }
  const [first, second] = h.pending(CLEAR);
  second.fail();
  await settle();
  assert.match(h.$("drive-why").textContent, /Clear is in progress/);
  first.answer(200, { ok: true });
  await settle();
  assert.match(h.$("drive-why").textContent, /Clear result is unknown/);
  h.target("s2").click();
  toggle(h).click();
  assert.equal(driving(h), true);
});

for (const status of [null, 200, 503]) {
  test(`a Clear with ${status ? `a stalled ${status} body` : "no headers"} expires to unknown without retry`, async () => {
    const h = await paired(snap({ targets: [target("s1", { lock: lock("one") }), target("s2")] }));
    h.target("s1").click();
    h.$("clear-btn").click();
    h.$("clear-yes").click();
    if (status) await h.headers(CLEAR, status);
    await h.advance(19999);
    assert.match(h.$("drive-why").textContent, /Clear is in progress/);
    await h.advance(1);
    assert.match(h.$("send-result").textContent, /Clear result unknown/);
    assert.match(h.$("drive-why").textContent, /Clear result is unknown/);
    h.target("s2").click();
    toggle(h).click();
    assert.equal(driving(h), true);
    assert.equal(h.all(CLEAR).length, 1);
  });
}

test("Drive waits for acknowledgement, even after its startup listing vanishes", async () => {
  const h = await paired(undefined, { fakeClock: true });
  await h.answer(STARTUP, 200, { sessions: [{ session_id: "s1", digest: "d", capture: "text" }] });
  h.$("startup-list").querySelectorAll("[data-testid]").find((b) => b.getAttribute("data-testid") === "startup-ack").click();
  assert.match(h.$("drive-why").textContent, /acknowledgement is in progress/);
  await h.advance(5000);
  await h.answer(STARTUP, 200, { sessions: [] });
  assert.match(h.$("drive-why").textContent, /acknowledgement is in progress/);
  h.pending(ACK)[0].fail();
  await settle();
  assert.match(h.$("startup-outcomes").textContent, /Enter may have been delivered/);
  assert.match(h.$("drive-why").textContent, /acknowledgement result is unknown/);
  await h.advance(60000);
  for (const call of h.pending(STARTUP)) call.answer(200, { sessions: [] });
  await settle();
  assert.equal(toggle(h).disabled, false);
});

test("Drive notices are dismissible without clearing the retirement ledger", async () => {
  const h = await paired();
  await tapRefresh(h);
  toggle(h).click();
  const notices = h.$("drive-notices");
  assert.match(notices.textContent, /A tapped send to label s1 was handed off and no reply was seen/);
  notices.querySelectorAll("[data-notice]")[0].click();
  assert.equal(notices.textContent, "");
  await h.answer(STARTUP, 412, { error: "stale page" });
  assert.equal(h.reloads, 0);
  assert.equal(h.$("drive").inert, true);
  assert.equal(h.$("banner-retired").hidden, false);
  assert.match(tile(h).textContent, /Tap to talk/);
  h.$("retired-reload").click();
  assert.equal(h.reloads, 1);
});

test("current 401 purges Drive and late playback ends still move the quiet guard", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await h.answer(POLL, 200, snap({ requests: [rq("r", "answered", "do not keep")] }));
  tile(h).click();
  const oldUtterance = h.utt();
  slowCancel(h);
  const old = await repaired(h);
  assert.equal(driving(h), false, "cancelled speech still guards view entry");
  assert.equal(h.$("drive-grid").textContent, "");
  assert.equal(h.$("drive-notices").textContent, "");
  await h.advance(25000);
  assert.equal(driving(h), true);
  toggle(h).click();
  oldUtterance.fire("end");
  await settle();
  assert.equal(toggle(h).disabled, true, "late synthesis end still moves the guard");
  assert.equal(driving(h), false, "late synthesis end cannot restore Drive");
  await h.advance(L.LIMITS.GUARD_MS);
  toggle(h).click();
  assert.equal(driving(h), true);
  old.answer(401, { error: "unauthorized" });
  await settle();
  assert.equal(driving(h), true, "an earlier pairing cannot purge this pairing");
  assert.equal(h.said.length, 1);
  assert.doesNotMatch(tile(h).textContent, /Reply waiting/);
});

test("the overlay's actual Send control binds the draft shown at render", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await start(h);
  assert.equal(command(h, L.COMMAND.SEND).disabled, true);
  const mic = h.recs.at(-1);
  assert.ok(mic, "Start opened a recognizer");
  mic.hear("one");
  const first = command(h, L.COMMAND.SEND);
  assert.equal(first.disabled, false);
  h.touch(first, "pointerdown");
  mic.hear("two");
  h.touch(command(h, L.COMMAND.SEND), "pointerup");
  h.touch(command(h, L.COMMAND.SEND), "click");
  assert.equal(h.pending(PATH.TICKET).length, 0);
  assert.match(h.$("conv-draft").textContent, /one two/);
  command(h, L.COMMAND.SEND).click();
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  assert.equal(h.pending(PATH.SEND)[0].body.text, "one two");
  assert.equal(h.pending(PATH.SEND)[0].body.confirm, "voice");
});

test("Drive ends after four seconds from cue completion and only releases the conversation wake lock", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await start(h);
  const [driveWake, conversationWake] = h.sentinels;
  h.$("conv-end").click();
  assert.equal(h.$("drive-phase").textContent, "ENDED");
  h.utt().fire("end");
  await settle();
  assert.equal(conversationWake.released, 1);
  assert.equal(driveWake.released, 0);
  await h.advance(3999);
  assert.equal(h.$("conv-overlay").hidden, false);
  await h.advance(1);
  assert.equal(h.$("conv-overlay").hidden, true);
  assert.match(h.$("drive-end").textContent, /label s1: Conversation ended: End was tapped\./);
  toggle(h).click();
  assert.equal(driveWake.released, 1);
});

test("a Drive wake sentinel granted after the view is left is released immediately", async () => {
  let grant;
  const h = await paired(undefined, { hash: "#drive", wakeRequest: (s) => new Promise((resolve) => { grant = () => resolve(s); }) });
  toggle(h).click();
  grant();
  await settle();
  assert.equal(h.sentinels[0].released, 1);
  assert.equal(h.recs.length, 0);
});

test("a handed-off voice turn keeps the ended overlay until Close", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await start(h);
  await voiceSend(h, "x");
  await h.answer(PATH.SEND, 200, { request_id: "r", state: "handed_off" });
  h.$("conv-end").click();
  h.utt().fire("end");
  await h.advance(5000);
  assert.equal(h.$("conv-overlay").hidden, false);
  assert.equal(h.$("conv-end").textContent, "Close");
  h.$("conv-end").click();
  assert.equal(h.$("conv-overlay").hidden, true);
  assert.equal(h.$("drive-end").textContent, "");
});

test("a reply under Sent stays claimed when the conversation speaks it", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await start(h);
  await voiceSend(h, "x");
  await h.answer(PATH.SEND, 200, { request_id: "r", state: "handed_off" });
  const answer = voiceRq("r", "answered", "conversation reply");
  await h.answer(POLL, 200, snap({ requests: [answer] }));
  assert.equal(h.utt().text, L.CUE.SENT);
  h.utt().fire("end");
  await settle();
  assert.equal(h.utt().text, "conversation reply");
  h.$("conv-end").click();
  h.utt().fire("end");
  await h.advance(4000);
  assert.equal(h.$("conv-overlay").hidden, true);
  assert.doesNotMatch(tile(h).textContent, /Reply waiting/);
});


test("a reply submitted through a refresh stays claimed at its first poll", async () => {
  const h = await paired();
  const refresh = await tapRefresh(h);
  const tapRequest = rq("tap1", "answered", "tap summary");
  toggle(h).click();
  tile(h).click();
  await settle();
  h.pending(PATH.STATE).at(-1).answer(200, snap({ requests: [tapRequest] }));
  await settle();
  await h.answer(PATH.GRANT, 200, { grant: G.g1, expires_in: 15 });
  await voiceSend(h, "first turn");
  await h.answer(PATH.SEND, 200, { request_id: "voice1", state: "handed_off" });
  const first = voiceRq("voice1", "answered", "first reply");
  refresh.answer(200, snap({ requests: [first, tapRequest] }));
  await settle();
  h.utt().fire("end");
  await settle();
  assert.equal(h.utt().text, "first reply");
  await h.answer(POLL, 200, snap({ requests: [first] }));
  h.utt().fire("end");
  await h.advance(L.LIMITS.GUARD_MS);
  await voiceSend(h, "next turn");
  await h.answer(PATH.SEND, 200, { request_id: "voice2", state: "handed_off" });
  const next = voiceRq("voice2", "answered", "next reply");
  await h.answer(POLL, 200, snap({ requests: [next, first] }));
  h.utt().fire("end");
  await settle();
  assert.equal(h.utt().text, "next reply");
  h.$("conv-end").click();
  await h.advance(15000);
  assert.doesNotMatch(tile(h).textContent, /Reply waiting/);
  toggle(h).click();
  toggle(h).click();
  assert.doesNotMatch(tile(h).textContent, /Reply waiting/);
});

test("a late tapped-send answer can keep retirement conservative without restoring the old notice", async () => {
  const h = await paired(snap({ targets: [target("s1", { label: "private old label" })] }));
  tapTicket(h);
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  h.$("review-btn").click();
  h.$("send-btn").click();
  const old = h.pending(PATH.SEND)[0];
  assert.ok(old);
  assert.ok(toggle(h).disabled);
  await repaired(h);
  old.answer(200, { request_id: "old", state: "handed_off" });
  await settle();
  toggle(h).click();
  assert.equal(driving(h), true);
  assert.equal(h.$("drive-notices").textContent, "");
  assert.doesNotMatch(h.$("drive-grid").textContent, /private old label/);
  await h.answer(STARTUP, 412, { error: "stale page" });
  assert.equal(h.reloads, 0);
  assert.equal(h.$("banner-retired").hidden, false);
});

test("unknown tap delivery offers a dismissible notice and no further send", async () => {
  const h = await paired(snap({ targets: [target("s1"), target("s2")] }));
  h.target("s1").click();
  tapTicket(h);
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  h.$("review-btn").click();
  h.$("send-btn").click();
  h.pending(PATH.SEND)[0].fail();
  await settle();
  h.target("s2").click();
  toggle(h).click();
  assert.match(h.$("drive-notices").textContent, /Delivery of a tapped send to label s1 is unknown/);
  h.$("drive-notices").querySelectorAll("[data-notice]")[0].click();
  assert.equal(h.$("drive-notices").textContent, "");
  assert.equal(h.all(PATH.SEND).length, 1);
});

test("a previous overlay's timer cannot close a later conversation", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await start(h);
  h.$("conv-end").click();
  h.utt().fire("end");
  await settle();
  await h.advance(L.LIMITS.GUARD_MS);
  h.$("conv-end").click();
  await start(h);
  assert.equal(h.$("drive-end").textContent, "");
  await h.advance(4000);
  assert.equal(h.$("conv-overlay").hidden, false);
});

test("Drive returns its wake lock while hidden and requests its own sentinel on return", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  h.document.visibilityState = "hidden";
  await h.fire("visibilitychange");
  assert.equal(h.sentinels[0].released, 1);
  h.document.visibilityState = "visible";
  await h.fire("visibilitychange");
  assert.equal(h.sentinels.length, 2);
  assert.equal(h.sentinels[1].released, 0);
  assert.equal(h.recs.length, 0);
});

test("restored Drive explains its empty grid before the hub answers", async () => {
  const h = page({ hash: "#drive" });
  await settle();
  await h.advance(2000);
  assert.equal(driving(h), true);
  assert.equal(h.$("drive-blocker").textContent, L.BLOCKER.NO_STATE);
  await h.answer(PATH.STATE, 200, snap());
  assert.equal(h.$("drive-blocker").hidden, true);
});

test("Drive shows a lost wake lock until it can reacquire one", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await h.sentinels[0].release();
  await settle();
  assert.match(h.$("drive-wake").textContent, /wake lock unavailable/);
  await h.answer(POLL, 200, snap());
  assert.equal(h.sentinels.length, 1);
  for (const status of ["hidden", "visible"]) {
    h.document.visibilityState = status;
    await h.fire("visibilitychange");
  }
  assert.equal(h.sentinels.length, 2);
  assert.equal(h.$("drive-wake").hidden, true);
});

test("opening and cancelling a Mac candidate confirmation updates the Drive switch", async () => {
  const h = await paired(snap({ candidates: [{ host: "mac", session_id: "m1", label: "Mac session" }] }));
  const candidateButton = () => h.$("candidate-list").all((node) => node.getAttribute("data-testid") === "enroll-now")[0];
  const cancel = () => h.$("candidate-list").all((node) => node.getAttribute("data-testid") === "enroll-now-no")[0];
  assert.equal(toggle(h).disabled, false);
  candidateButton().click();
  assert.equal(toggle(h).disabled, true);
  assert.match(h.$("drive-why").textContent, /finish or cancel the confirmation/);
  cancel().click();
  assert.equal(toggle(h).disabled, false);
  assert.equal(h.$("drive-why").hidden, true);
});

test("Drive conversation controls display the phrases the reducer recognizes", async () => {
  const h = await paired(undefined, { hash: "#drive" });
  await start(h);
  for (const cmd of [L.COMMAND.SEND, L.COMMAND.READBACK, L.COMMAND.SCRATCH]) {
    const text = command(h, cmd).textContent;
    assert.equal(text, L.PHRASES[cmd]);
    assert.equal(L.command(text), cmd);
  }
  const end = h.$("conv-end").textContent;
  assert.equal(end, L.PHRASES[L.COMMAND.STOP]);
  assert.equal(L.command(end), L.COMMAND.STOP);
});
