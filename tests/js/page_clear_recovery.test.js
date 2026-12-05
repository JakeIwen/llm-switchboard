"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { G } = require("./grant_ids.js");
const { PATH, POLL, paired, rq, settle, snap, tapRefresh, target } = require("./page_harness.js");

const SESSIONS = "/desk/api/sessions", ENROLL = "/desk/api/enroll", UNENROLL = "/desk/api/unenroll";
const a = "00000000-0000-4000-8000-000000000001";
const b = "00000000-0000-4000-8000-000000000002";
const c = "00000000-0000-4000-8000-000000000003";
const kept = (over) => target(a, { label: "Kept A", registration: "none", generation: null, ...over });
const temporary = (over) => target(b, { label: "Temporary B", launch_id: a, generation: 4, ...over });
const view = (targets, over) => snap({ targets, pi_enrollment_cap: 64, ...over });
const offer = (session_id) => ({ sessions: [], recoveries: [{ launch_id: a, session_id }], error: null });
const button = (node, id) => node.all((n) => n.getAttribute("data-testid") === id)[0];
const row = (node, id) => node.all((n) => n.getAttribute("data-session") === id)[0];

async function settings(h, answer = offer(b)) {
  h.$("settings-toggle").click();
  await settle();
  await h.answer(SESSIONS, 200, answer);
}

async function type(h, text) {
  h.$("draft").value = text;
  h.$("draft").dispatch("input");
  await settle();
}

test("a recovery proposal is an authenticated Settings choice, not a send or a selection", async () => {
  const h = await paired(view([kept()]));
  await settings(h);
  assert.match(h.all(SESSIONS)[0].auth, /^Bearer tok\./);
  const list = h.$("recovery-list");
  assert.match(list.textContent, new RegExp(b + " — temporary; restart returns to Kept A"));
  assert.equal(h.all(ENROLL).length, 0);
  button(list, "recovery-enroll").click();
  await settle();
  assert.deepEqual(h.pending(ENROLL)[0].body, { session_id: b });
  assert.match(h.pending(ENROLL)[0].auth, /^Bearer tok\./);
  assert.equal(h.all(PATH.TICKET).length, 0);
  await h.answer(ENROLL, 200, { enrolled: true });
  assert.match(h.$("session-list-note").textContent, /once it registers/);
  assert.equal(h.$("recoveries").hidden, true);
  await h.answer(POLL, 200, view([kept(), temporary()]));
  assert.equal(h.target(a).getAttribute("aria-current"), "true");
  assert.equal(h.target(b).getAttribute("aria-current"), null);
  assert.match(h.target(a).textContent, /Kept session/);
  assert.match(h.target(b).textContent, /Temporary conversation/);
  h.target(b).click();
  assert.match(h.$("detail-hint").textContent, new RegExp("managed restart returns to Kept A.*" + a));
  assert.equal(h.$("draft").value, "");
  await type(h, "fresh words for B");
  assert.deepEqual(h.pending(PATH.TICKET)[0].body, { host: "pi", session_id: b, generation: 4, epoch: "e1" });
  await h.answer(PATH.TICKET, 200, { ticket: "b-ticket" });
  h.$("review-btn").click();
  assert.equal(h.$("review-text").textContent, "fresh words for B");
  assert.equal(h.all(PATH.SEND).length, 0);
  h.$("send-btn").click();
  await settle();
  assert.deepEqual(h.pending(PATH.SEND)[0].body, { ticket: "b-ticket", text: "fresh words for B" });
});

test("a superseded suggestion, including a held review button, cannot enroll the earlier conversation", async () => {
  const h = await paired(view([kept()]));
  await settings(h);
  const old = button(h.$("recovery-list"), "recovery-enroll");
  h.$("session-refresh").click();
  await settle();
  old.click();
  await h.answer(SESSIONS, 200, offer(c));
  old.click();
  await settle();
  assert.equal(h.all(ENROLL).length, 0);
  assert.equal(row(h.$("recovery-list"), b), undefined);
  assert.ok(row(h.$("recovery-list"), c));
});

test("a settings list started before a successful typed enroll does not resurrect that recovery", async () => {
  const h = await paired(view([kept()]));
  h.$("settings-toggle").click();
  await settle();
  h.$("enroll-input").value = b;
  h.$("enroll-form").dispatch("submit");
  await settle();
  await h.answer(ENROLL, 200, { enrolled: true });
  await h.answer(SESSIONS, 200, offer(b));
  assert.equal(h.$("recoveries").hidden, true);
  assert.equal(h.all(ENROLL).length, 1);
});

for (const [list, action] of [["enroll-list", "unenroll-btn"], ["pi-cleanup-list", "pi-cleanup-unenroll"]]) {
  test(`unenrolling the kept root from ${list} always names both IDs and checks the current dependency`, async () => {
    const h = await paired(view([kept(), temporary(), target(c, { launch_id: a })]));
    await settings(h, { sessions: [] });
    const open = () => button(row(h.$(list), a), action).click();
    open();
    const confirm = h.$("unenroll-confirm");
    assert.match(confirm.textContent, new RegExp(a + ".*stop routing to.*" + b + ".*" + c));
    assert.match(confirm.textContent, /still kept, its next launch will be without desk flags/);
    assert.equal(h.all(UNENROLL).length, 0);
    button(confirm, "pi-unenroll-no").click();
    assert.equal(confirm.textContent, "");
    assert.equal(h.all(UNENROLL).length, 0);
    open();
    const formerYes = button(confirm, "pi-unenroll-yes");
    await h.answer(POLL, 200, view([kept(), temporary()]));
    assert.equal(confirm.textContent, "");
    assert.match(h.$("settings-note").textContent, /confirmation closed.*dependencies changed/);
    open();
    formerYes.click();
    await settle();
    assert.equal(h.all(UNENROLL).length, 0);
    button(confirm, "pi-unenroll-yes").click();
    await settle();
    assert.deepEqual(h.pending(UNENROLL)[0].body, { session_id: a, dependents: [b] });
    assert.match(h.pending(UNENROLL)[0].auth, /^Bearer tok\./);
  });
}

test("a stale ordinary unenroll button cannot bypass a newly registered dependency", async () => {
  const h = await paired(view([kept(), target(c, { host: "mac", enrolled: false, enrolled_on_two_hosts: true })]));
  await settings(h, { sessions: [] });
  assert.match(h.$("pi-enrollment-count").textContent, /1 of 64.*conflicting entries not counted/);
  const old = button(row(h.$("enroll-list"), a), "unenroll-btn");
  await h.answer(POLL, 200, view([kept(), target(c, { launch_id: a }), temporary()]));
  old.click();
  await settle();
  assert.equal(h.all(UNENROLL).length, 0);
  button(row(h.$("enroll-list"), a), "unenroll-btn").click();
  button(h.$("unenroll-confirm"), "pi-unenroll-yes").click();
  await settle();
  assert.deepEqual(h.pending(UNENROLL)[0].body, { session_id: a, dependents: [b, c] });
});

test("both roots of an ambiguous successor require confirmation, but the successor stays unroutable", async () => {
  const h = await paired(view([kept(), kept({ session_id: c, label: "Kept C" }),
    target(b, { registration: "ambiguous", generation: null, launch_ids: [a, c] })]));
  await settings(h, { sessions: [] });
  h.target(b).click();
  assert.equal(h.$("review-btn").disabled, true);
  assert.equal(h.$("conv-start").disabled, true);
  for (const id of [a, c]) {
    button(row(h.$("enroll-list"), id), "unenroll-btn").click();
    const confirm = h.$("unenroll-confirm");
    assert.match(confirm.textContent, new RegExp(id + ".*stop routing to.*" + b));
    button(confirm, "pi-unenroll-yes").click();
    await settle();
    assert.deepEqual(h.pending(UNENROLL)[0].body, { session_id: id, dependents: [b] });
    await h.answer(UNENROLL, 200, { enrolled: false });
  }
});

test("an ambiguous successor with one launch root requires confirmation", async () => {
  const h = await paired(view([kept(), temporary({ registration: "ambiguous", generation: null })]));
  await settings(h, { sessions: [] });
  button(row(h.$("enroll-list"), a), "unenroll-btn").click();
  assert.match(h.$("unenroll-confirm").textContent, new RegExp("stop routing to.*" + b));
  button(h.$("unenroll-confirm"), "pi-unenroll-yes").click();
  await settle();
  assert.deepEqual(h.pending(UNENROLL)[0].body, { session_id: a, dependents: [b] });
});

test("after restart the disconnected enrollments remain listed individually, without inferred successors", async () => {
  const h = await paired(view([kept(), target(b, { registration: "none", generation: null })], { epoch: "new hub" }));
  await settings(h, { sessions: [] });
  assert.match(h.$("pi-enrollment-count").textContent, /2 of 64/);
  assert.equal(h.$("pi-cleanup-list").all((n) => n.getAttribute("data-session") !== null).length, 2);
  assert.doesNotMatch(h.$("pi-cleanup-list").textContent, /required by|temporary/i);
  button(row(h.$("pi-cleanup-list"), b), "pi-cleanup-unenroll").click();
  await settle();
  assert.deepEqual(h.pending(UNENROLL)[0].body, { session_id: b });
});

test("a registered successor protects its offline root in Settings, and a predecessor lock is not B's to clear", async () => {
  const lock = { lock_id: "for-a", request_id: "old-send", since: 1 };
  const h = await paired(view([kept({ lock }), temporary({ blocked_by_session_id: a })]));
  await settings(h, { sessions: [] });
  assert.match(row(h.$("pi-cleanup-list"), a).textContent, new RegExp("required by Temporary B.*" + b));
  h.target(b).click();
  assert.match(h.$("detail-hint").textContent, new RegExp("Blocked by work for Kept A.*" + a));
  assert.match(h.$("detail-hint").textContent, /stop the process normally/);
  assert.equal(h.$("clear-area").hidden, true);
  assert.equal(h.$("review-btn").disabled, true);
  assert.equal(h.$("conv-start").disabled, true);
  await h.answer(POLL, 200, view([kept(), temporary({ blocked_by_session_id: a })]));
  assert.doesNotMatch(h.$("detail-hint").textContent, /cleared/);
});

test("a disappeared selection stops dictation and drops the draft/review/ticket through a sole replacement", async () => {
  const h = await paired(view([kept({ registration: "registered", generation: 3 })]));
  h.$("dictate").click();
  await settle();
  const mic = h.rec();
  assert.ok(mic);
  mic.hear("draft belonging to A");
  await settle();
  const oldTicket = h.pending(PATH.TICKET)[0];
  assert.ok(oldTicket);
  await h.answer(POLL, 200, view([temporary()]));
  assert.equal(mic.aborts, 1);
  assert.equal(h.$("draft").value, "");
  assert.equal(h.target(b).getAttribute("aria-current"), null);
  h.target(b).click();
  await type(h, "new words");
  h.$("review-btn").click();
  oldTicket.answer(200, { ticket: "old-ticket" });
  await settle();
  assert.equal(h.$("review-text").textContent, "new words");
  assert.equal(h.$("send-btn").disabled, true);
  await h.answer(PATH.TICKET, 200, { ticket: "new-ticket" });
  h.$("send-btn").click();
  await settle();
  assert.deepEqual(h.pending(PATH.SEND)[0].body, { ticket: "new-ticket", text: "new words" });
});

test("a late grant for A cannot open a microphone on B or start a turn there", async () => {
  const root = view([kept({ registration: "registered", generation: 3 })]);
  const h = await paired(root);
  h.honorAbort = false;
  h.$("conv-start").click();
  await settle();
  await h.answer(PATH.STATE, 200, root);
  const old = h.pending(PATH.GRANT)[0];
  assert.ok(old);
  await h.answer(POLL, 200, view([temporary()]));
  h.target(b).click();
  old.answer(200, { grant: G.g1, expires_in: 15 });
  await settle();
  assert.equal(h.counts().starts, 0);
  assert.equal(h.all(PATH.VOICE_SEND).length, 0);
  assert.deepEqual(h.all(PATH.RELEASE).map((call) => call.body.grant), [G.g1]);
});

for (const kind of ["tap refresh", "voice start"]) {
  test(`an old ${kind} snapshot stays with its original selection`, async () => {
    const before = view([kept({ registration: "registered", generation: 3 })]);
    const h = await paired(before);
    h.honorAbort = false;
    if (kind === "tap refresh") await tapRefresh(h);
    else h.$("conv-start").click();
    await settle();
    const old = h.pending(PATH.STATE)[0];
    assert.ok(old);
    const after = view([kept(), temporary()]);
    await h.answer(POLL, 200, after);
    h.target(b).click();
    h.$("conv-start").click();
    await settle();
    const current = h.pending(PATH.STATE).find((call) => call !== old);
    assert.ok(current);
    current.answer(200, after);
    await settle();
    await h.answer(PATH.GRANT, 200, { grant: G.g2, expires_in: 15 });
    assert.equal(h.state(), "Listening.");
    old.answer(200, before);
    await settle();
    assert.equal(h.state(), "Listening.");
    assert.deepEqual(h.all(PATH.RELEASE).map((call) => call.body.grant), []);
  });
}

test("a late clear response for A cannot show a result or erase B's draft", async () => {
  const lock = { lock_id: "locked-a", request_id: "old-send", since: 1 };
  const h = await paired(view([kept({ lock }), temporary()]));
  h.target(a).click();
  h.$("clear-btn").click();
  h.$("clear-yes").click();
  await settle();
  assert.deepEqual(h.pending("/desk/api/clear")[0].body, { session_id: a, lock_id: "locked-a" });
  h.target(b).click();
  await type(h, "draft for B");
  await h.answer("/desk/api/clear", 409, { error: "still busy" });
  assert.equal(h.$("send-result").hidden, true);
  assert.equal(h.$("draft").value, "draft for B");
});

test("an old send's late result stays off B but still prevents unsafe reload", async () => {
  const h = await paired(view([kept({ registration: "registered", generation: 3 })]));
  await type(h, "only to A");
  await h.answer(PATH.TICKET, 200, { ticket: "a-ticket" });
  h.$("review-btn").click();
  h.$("send-btn").click();
  await settle();
  const old = h.pending(PATH.SEND)[0];
  await h.answer(POLL, 200, view([kept(), temporary()]));
  h.target(b).click();
  await type(h, "draft for B");
  old.answer(200, { request_id: "old-send", state: "handed_off" });
  await settle();
  assert.equal(h.$("send-result").hidden, true);
  assert.equal(h.$("draft").value, "draft for B");
  const unanswered = { ...rq("old-send", "handed_off"), session_id: a };
  await h.answer(POLL, 200, view([kept(), temporary()], { requests: [unanswered] }));
  await h.answer(PATH.TICKET, 412, { error: "stale page" });
  assert.equal(h.$("banner-retired").hidden, false);
  assert.equal(h.all(PATH.SEND).length, 1);
});
