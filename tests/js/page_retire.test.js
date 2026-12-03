// A 412 retires the page (page_retire.js, through the real page in
// page_harness.js): nothing is sent after it and no late answer changes
// anything; with nothing unresolved the page reloads once, otherwise it
// keeps its screen and shows the warning with Reload. Run by
// tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { G } = require("./grant_ids.js");
const {
  L, PATH, POLL, REASON, settle, snap, target, rq, voiceRq, paired, converse, voiceSend, tapTicket, tapRefresh
} = require("./page_harness.js");
const R = require("../../llm_switchboard/desk/static/page_retire.js");

const STALE = { error: "stale page" };
const ACTIVATION = "/desk/api/activation";
const STARTUP = "/desk/api/startup";
const ACK = "/desk/api/startup/ack";

// A request outstanding on another session: it keeps the page on a 412
// without blocking Start on the selected one.
const elsewhere = () => Object.assign(rq("r9", "pending"), { session_id: "s9" });

// The page kept its screen: no reload, the warning and its Reload.
function warned(h) {
  assert.equal(h.reloads, 0, "the page reloaded with something unresolved");
  assert.equal(h.$("banner-retired").hidden, false);
  assert.equal(h.$("retired-text").textContent, R.WARNING);
  assert.equal(h.$("retired-reload").hidden, false);
}

// The paths of every call the page makes from now on.
function sentAfter(h) {
  const before = h.calls.length;
  return () => h.calls.slice(before).map((c) => c.path);
}

// A tap send through to its POST, left open.
async function tapSend(h) {
  tapTicket(h);
  await h.answer(PATH.TICKET, 200, { ticket: "tap-ticket" });
  h.$("review-btn").click();
  h.$("send-btn").click();
  await settle();
  assert.equal(h.pending(PATH.SEND).length, 1);
}

test("unresolved: any sender's own answer, or a request the last snapshot listed as outstanding", () => {
  assert.equal(R.unresolved([false, false, false], null), false);
  assert.equal(R.unresolved([false, true, false], null), true);
  assert.equal(R.unresolved([false, false, false], snap({ requests: [rq("r1", "answered", "ok")] })), false);
  assert.equal(R.unresolved([false, false, false], snap({ requests: [rq("r1", "pending")] })), true);
  assert.equal(R.unresolved([false, false, false], snap({ requests: [rq("r1", "handed_off")] })), true);
});

test("with nothing unresolved a 412 reloads the page once and never activates again in place", async () => {
  const h = await paired();
  const after = sentAfter(h);
  await h.answer(POLL, 412, STALE);
  assert.equal(h.reloads, 1);
  await h.answer(STARTUP, 412, STALE);
  await h.advance(60000);
  assert.equal(h.reloads, 1);
  assert.deepEqual(after(), [], "the retired page sent a call");
  assert.equal(h.all(ACTIVATION).length, 1);
  assert.equal(h.$("banner-retired").hidden, true);
  assert.deepEqual(h.store, { "desk.token": "tok" }, "a 412 touched the stored token");
});

test("after a 412 no call is sent, both polls stop, and late status lines and answers change nothing", async () => {
  const h = await paired(snap({ requests: [elsewhere()] }));
  await h.answer(STARTUP, 200, { sessions: [] });
  const poll = h.pending(POLL)[0];
  // A Start snapshot, then its grant request, left open.
  h.$("conv-start").click();
  await settle();
  await h.answer(PATH.STATE, 200, snap({ requests: [elsewhere()] }));
  const grant = h.pending(PATH.GRANT)[0];
  assert.ok(grant, "no grant request open");
  const after = sentAfter(h);
  const counts = h.counts();
  await h.headers(poll, 412).then((b) => b.arrive(STALE));
  warned(h);
  // Late answers: a grant, a 401 that would drop the token, a snapshot.
  grant.answer(200, { grant: G.g1, expires_in: 15 });
  await settle();
  assert.equal(h.counts().starts, counts.starts, "the retired page opened the mic");
  await h.advance(60000);
  assert.deepEqual(after(), [], "the retired page sent a call or kept polling");
  assert.equal(h.$("pairing").hidden, true);
  assert.equal(h.counts().said, counts.said, "the retired page spoke");
  assert.equal(h.$("desk").inert, true);
});

test("a late 401 after a 412 does not drop the token or pair again", async () => {
  const h = await paired(snap({ requests: [rq("r1", "pending")] }));
  await h.answer(POLL, 412, STALE);
  warned(h);
  await h.answer(STARTUP, 401, { error: "unauthorized" });
  assert.equal(h.$("pairing").hidden, true);
  assert.deepEqual(h.store, { "desk.token": "tok" });
  assert.equal(h.all("/desk/pair/start").length, 1);
});

test("a 412 silences the page itself: the mic and its speech stop, and the warning's Reload reloads", async () => {
  const h = await paired(snap({ requests: [elsewhere()] }));
  await converse(h, snap({ requests: [elsewhere()] }));
  const rec = h.rec();
  await h.answer(POLL, 412, STALE);
  assert.ok(rec.aborts > 0, "the mic stayed open");
  assert.equal(h.all(PATH.RELEASE).length, 0, "the retired page released its grant");
  warned(h);
  h.$("retired-reload").click();
  assert.equal(h.reloads, 1);
});

test("a voice send handed off and waiting for its reply, then an unrelated 412 with an empty last snapshot", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await h.answer(PATH.SEND, 200, { request_id: "v1", state: "handed_off" });
  await h.answer(POLL, 412, STALE);
  warned(h);
  assert.doesNotMatch(h.state(), /not sent/);
});

test("a voice send that timed out to an unknown delivery, then an unrelated 412 with an empty last snapshot", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await h.advance(L.LIMITS.SEND_DEADLINE_MS);
  assert.match(h.state(), new RegExp(L.REASON.UNKNOWN));
  await h.answer(POLL, 412, STALE);
  warned(h);
  assert.doesNotMatch(h.state(), /not sent/);
});

test("a tap send that timed out to unknown, then an unrelated 412", async () => {
  const h = await paired();
  await tapSend(h);
  await h.advance(20000);
  assert.match(h.$("send-result").textContent, /^Delivery unknown/);
  await h.answer(POLL, 412, STALE);
  warned(h);
  assert.match(h.$("send-result").textContent, /^Delivery unknown/);
});

test("a tap send's hand-off held as sentRequestId, then an unrelated 412 before any snapshot lists it", async () => {
  const h = await paired();
  await tapRefresh(h);
  await h.answer(POLL, 412, STALE);
  warned(h);
  assert.match(h.$("send-result").textContent, /^Handed off/);
});

test("\"Result unknown.\" on the startup view, then a 412", async () => {
  const h = await paired();
  await h.answer(STARTUP, 200, { sessions: [{ session_id: "s1", digest: "d1", capture: "warning" }] });
  h.$("startup-list").all((k) => k.getAttribute("data-testid") === "startup-ack")[0].click();
  await settle();
  await h.answer(ACK, 200, { sent: false });
  assert.match(h.$("startup-outcomes").textContent, /^Result unknown/);
  await h.answer(POLL, 412, STALE);
  warned(h);
});

test("a 412 answering the tap send itself is not sent, and with nothing else reloads once", async () => {
  const h = await paired();
  await tapSend(h);
  await h.headers(PATH.SEND, 412).then((b) => b.arrive(STALE));
  assert.equal(h.$("send-result").textContent, "Not sent: stale page.");
  assert.equal(h.reloads, 1);
});

test("a 412 answering the voice send itself proves it was not sent: with nothing else, one reload", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await h.headers(PATH.SEND, 412).then((b) => b.arrive(STALE));
  assert.equal(h.reloads, 1);
});

test("a tap send in flight keeps the page when a 412 answers another call", async () => {
  const h = await paired();
  await tapSend(h);
  await h.answer(POLL, 412, STALE);
  warned(h);
  // Its answer, come after the page retired, is dropped.
  await h.answer(PATH.SEND, 200, { request_id: "t1", state: "handed_off" });
  assert.match(h.$("send-btn").textContent, /Sending/);
});

test("the last snapshot's outstanding request alone keeps the page", async () => {
  const h = await paired(snap({ requests: [rq("r1", "handed_off")] }));
  await h.answer(POLL, 412, STALE);
  warned(h);
});

// Each sender keeps what it handed off, or could not learn, until that
// operation's own outcome arrives: whatever the selection, the
// conversation's phase, the tab's visibility or a display timer says.

async function hide(h) {
  h.document.visibilityState = "hidden";
  await h.fire("visibilitychange");
}

test("a voice send handed off, then the tab hidden, then an unrelated 412 before any snapshot lists it", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await h.answer(PATH.SEND, 200, { request_id: "v1", state: "handed_off" });
  await hide(h);
  assert.match(h.state(), new RegExp(REASON.HIDDEN));
  await h.answer(POLL, 412, STALE);
  warned(h);
});

test("a voice send hidden while its POST was out and handed off after, then an unrelated 412", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await hide(h);
  await h.answer(PATH.SEND, 200, { request_id: "v1", state: "handed_off" });
  await h.answer(POLL, 412, STALE);
  warned(h);
});

test("a voice hand-off a snapshot shows answered after the tab was hidden no longer keeps the page", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await h.answer(PATH.SEND, 200, { request_id: "v1", state: "handed_off" });
  await hide(h);
  await h.answer(POLL, 200, snap({ requests: [voiceRq("v1", "answered", "Done.")] }));
  await h.answer(POLL, 412, STALE);
  assert.equal(h.reloads, 1);
});

// Two targets, s1 selected, and a tap send to it left open.
async function tapSendThenSwitch() {
  const two = snap({ targets: [target("s1"), target("s2")] });
  const h = await paired(two);
  h.target("s1").click();
  await tapSend(h);
  h.target("s2").click();
  await h.answer(PATH.SEND, 200, { request_id: "t1", state: "handed_off" });
  return { h, two };
}

test("a tap send handed off after the selection moved to another target, then an unrelated 412", async () => {
  const { h } = await tapSendThenSwitch();
  await h.answer(POLL, 412, STALE);
  warned(h);
});

test("a tap hand-off answered after a target switch no longer keeps the page once a snapshot shows it answered", async () => {
  const { h, two } = await tapSendThenSwitch();
  await h.answer(POLL, 200, Object.assign({}, two, { version: two.version + 1, requests: [rq("t1", "answered", "ok")] }));
  await h.answer(POLL, 412, STALE);
  assert.equal(h.reloads, 1);
});

// "Result unknown." on the startup view, and no listing since. The page's
// Date.now (the outcome's minute) follows the harness clock.
async function unknownEnter() {
  const h = await paired();
  const PageDate = vm.runInContext("Date", h.win);
  const base = PageDate.now() - h.t;
  PageDate.now = () => base + h.t;
  await h.answer(STARTUP, 200, { sessions: [{ session_id: "s1", digest: "d1", capture: "warning" }] });
  h.$("startup-list").all((k) => k.getAttribute("data-testid") === "startup-ack")[0].click();
  await settle();
  await h.answer(ACK, 200, { sent: false });
  return h;
}

test("\"Result unknown.\" still on screen after a polling outage longer than its minute, then a 412", async () => {
  const h = await unknownEnter();
  await h.advance(61000);
  assert.match(h.$("startup-outcomes").textContent, /^Result unknown/);
  await h.answer(POLL, 412, STALE);
  warned(h);
});

test("an unknown Enter no longer keeps the page once a listing shows its session gone", async () => {
  const h = await unknownEnter();
  await h.answer(STARTUP, 200, { sessions: [] });
  await h.advance(61000);
  await h.answer(POLL, 412, STALE);
  assert.equal(h.reloads, 1);
});

// A call's own 412 proves that call was not accepted, from its status line
// alone; only a read gets nothing back once it retired the page.

test("a tap send's own 412 with its body lost shows not sent, while another request keeps the page", async () => {
  const h = await paired(snap({ requests: [elsewhere()] }));
  await tapSend(h);
  await h.headers(PATH.SEND, 412).then((b) => b.lose());
  warned(h);
  assert.equal(h.$("send-result").textContent, "Not sent: stale page.");
});

test("a voice send's own 412 with its body lost settles it as not sent", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await h.headers(PATH.SEND, 412).then((b) => b.lose());
  assert.equal(h.reloads, 1);
  assert.match(h.state(), new RegExp(REASON.NOT_SENT));
  assert.doesNotMatch(h.state(), new RegExp(REASON.UNKNOWN));
});

test("an acknowledgement's own 412 with its body lost settles it as not sent, while another request keeps the page", async () => {
  const h = await paired(snap({ requests: [elsewhere()] }));
  await h.answer(STARTUP, 200, { sessions: [{ session_id: "s1", digest: "d1", capture: "warning" }] });
  h.$("startup-list").all((k) => k.getAttribute("data-testid") === "startup-ack")[0].click();
  await settle();
  await h.headers(ACK, 412).then((b) => b.lose());
  warned(h);
  assert.match(h.$("startup-outcomes").textContent, /^Not sent to label s1: HTTP 412\. Nothing was typed/);
  assert.doesNotMatch(h.$("startup-list").textContent, /Sending Enter/);
});

test("a 412 answering the state poll leaves the connection line at Stopped", async () => {
  const h = await paired(snap({ requests: [elsewhere()] }));
  await h.headers(POLL, 412).then((b) => b.arrive(STALE));
  warned(h);
  await h.advance(60000);
  assert.equal(h.$("conn").textContent, "Stopped");
});

test("a 412 during a voice hand-off closes the conversation overlay, so the warning and its Reload are what shows", async () => {
  const h = await paired();
  await converse(h);
  await voiceSend(h, "check the logs");
  await h.answer(PATH.SEND, 200, { request_id: "v1", state: "handed_off" });
  assert.equal(h.$("conv-overlay").hidden, false);
  assert.equal(h.$("page").inert, true);
  await h.answer(POLL, 412, STALE);
  warned(h);
  // Closed, not covering the warning, and no later render brings it back.
  await h.advance(60000);
  assert.equal(h.$("conv-overlay").hidden, true, "the overlay still covers the warning");
  assert.equal(h.$("page").inert, false);
  h.$("retired-reload").click();
  assert.equal(h.reloads, 1);
});
