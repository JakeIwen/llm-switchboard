// The Pi sessions Settings offers to enroll (enroll_view.js, GET
// /desk/api/sessions), through the real page in page_harness.js. Run by
// tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const { POLL, settle, page, snap, paired } = require("./page_harness.js");

const SESSIONS = "/desk/api/sessions";
const ENROLL = "/desk/api/enroll";
const STARTUP = "/desk/api/startup";
const ENROLLED_NOTE = "Enrolled. It takes effect at the session's next launch with the desk flags; " +
  "a session that is already running is not restarted.";

const row = (id, label, cwd) => ({ session_id: id, label, cwd });
const list = (sessions, error) => ({ sessions, error: error || null });

async function openSettings(h) {
  h.$("settings-toggle").click();
  await settle();
}

const rows = (h) => h.$("session-list").all((k) => k.getAttribute("data-testid") === "session-row");
const rowButton = (r) => r.all((k) => k.getAttribute("data-testid") === "session-enroll")[0];

// Paired, Settings open, the list answered.
async function listed(sessions) {
  const h = await paired();
  await openSettings(h);
  await h.answer(SESSIONS, 200, list(sessions));
  return h;
}

test("Settings opened before pairing fetches nothing and hides the list and Refresh", async () => {
  const h = page();
  await settle();
  assert.equal(h.$("pairing").hidden, false);
  await openSettings(h);
  assert.equal(h.$("settings").hidden, false);
  assert.equal(h.$("session-list-area").hidden, true);
  assert.equal(h.all(SESSIONS).length, 0);
  h.$("session-refresh").click();
  await settle();
  assert.equal(h.all(SESSIONS).length, 0);
});

test("Settings opened while paired and activated fetches once with the bearer and shows each label and folder", async () => {
  const h = await paired();
  await openSettings(h);
  assert.equal(h.all(SESSIONS).length, 1);
  assert.match(h.all(SESSIONS)[0].auth, /^Bearer tok\./);
  assert.equal(h.$("session-list-area").hidden, false);
  await h.answer(SESSIONS, 200, list([row("a1", "Fix the ramp", "/home/pi/ramp"), row("b2", "Other", "/home/pi/x")]));
  assert.equal(rows(h).length, 2);
  assert.equal(rows(h)[0].textContent.startsWith("Fix the ramp"), true);
  assert.match(rows(h)[0].textContent, /\/home\/pi\/ramp/);
  assert.equal(rowButton(rows(h)[0]).textContent, "Enroll");
  assert.equal(h.$("session-list-empty").hidden, true);
});

test("the state loop never asks for the list, and closing Settings does not fetch", async () => {
  const h = await listed([row("a1", "A", "/x")]);
  await h.answer(POLL, 200, snap());
  await h.advance(30000);
  await openSettings(h); // closes
  assert.equal(h.all(SESSIONS).length, 1);
});

test("Settings left open on the pairing screen fetches when the page becomes activated", async () => {
  const h = page();
  await settle();
  await openSettings(h);
  assert.equal(h.all(SESSIONS).length, 0);
  await h.advance(2000);
  assert.equal(h.all(SESSIONS).length, 1);
  assert.equal(h.$("session-list-area").hidden, false);
});

test("Refresh fetches again and shows the new answer", async () => {
  const h = await listed([row("a1", "First", "/x")]);
  h.$("session-refresh").click();
  await settle();
  assert.equal(h.all(SESSIONS).length, 2);
  await h.answer(SESSIONS, 200, list([row("c3", "Second", "/y")]));
  assert.equal(rows(h).length, 1);
  assert.match(rows(h)[0].textContent, /Second/);
});

test("an answer arriving after a reset is dropped, and the reset clears the list and its note", async () => {
  const h = await listed([row("a1", "A", "/x")]);
  h.$("session-refresh").click();
  await settle();
  const late = h.pending(SESSIONS)[0];
  assert.ok(late);
  // A 401 on the startup poll: the token is dropped and the page pairs again.
  await h.answer(STARTUP, 401, { error: "unauthorized" });
  assert.equal(h.$("session-list-area").hidden, true);
  assert.equal(rows(h).length, 0);
  late.answer(200, list([row("z9", "Stale", "/z")]));
  await settle();
  assert.equal(rows(h).length, 0, "a list from before the reset was shown");
  assert.equal(h.$("session-list-area").hidden, true);
});

test("a reset clears the note after an Enroll and an enroll answer arriving after it is dropped", async () => {
  const h = await listed([row("a1", "A", "/x")]);
  rowButton(rows(h)[0]).click();
  await settle();
  await h.answer(STARTUP, 401, { error: "unauthorized" });
  await h.answer(ENROLL, 200, { ok: true });
  assert.equal(h.$("session-list-note").textContent, "");
  assert.equal(rows(h).length, 0);
});

test("Enroll from the list posts the session id to the existing route and says when it takes effect", async () => {
  const h = await listed([row("a1", "A", "/x"), row("b2", "B", "/y")]);
  rowButton(rows(h)[0]).click();
  await settle();
  const posts = h.all(ENROLL);
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0].body, { session_id: "a1" });
  assert.equal(h.all("/desk/api/enroll-host").length, 0);
  await h.answer(ENROLL, 200, { ok: true });
  assert.equal(h.$("session-list-note").textContent, ENROLLED_NOTE);
  assert.equal(rows(h).length, 1);
  assert.match(rows(h)[0].textContent, /^B/);
});

test("a refused Enroll says why and keeps the row", async () => {
  const h = await listed([row("a1", "A", "/x")]);
  rowButton(rows(h)[0]).click();
  await settle();
  await h.answer(ENROLL, 409, { error: "locked" });
  assert.equal(h.$("session-list-note").textContent, "Failed: locked.");
  assert.equal(rows(h).length, 1);
  assert.equal(rowButton(rows(h)[0]).disabled, false);
});

test("an error from the route is shown in place of the list", async () => {
  const h = await paired();
  await openSettings(h);
  await h.answer(SESSIONS, 200, list([], "kept sessions could not be read"));
  assert.equal(h.$("session-list-error").textContent, "kept sessions could not be read");
  assert.equal(rows(h).length, 0);
  assert.equal(h.$("session-list-empty").hidden, true);
});

test("a failed fetch shows the status, and no answer shows the hub is unreachable", async () => {
  const h = await paired();
  await openSettings(h);
  await h.answer(SESSIONS, 503, { error: "token store unreadable" });
  assert.equal(h.$("session-list-error").textContent, "Failed: token store unreadable.");
  h.$("session-refresh").click();
  await settle();
  await h.pending(SESSIONS)[0].fail();
  await settle();
  assert.equal(h.$("session-list-error").textContent, "Could not reach the hub.");
});

test("an empty list says there is no session to add", async () => {
  const h = await listed([]);
  assert.equal(h.$("session-list-empty").hidden, false);
  assert.equal(h.$("session-list-empty").textContent, "No session to add.");
  assert.equal(h.$("session-list-error").textContent, "");
});

test("a label with markup characters is shown as text, never parsed", async () => {
  const hostile = '<img src=x onerror="alert(1)"> & <b>bold</b>';
  const h = await listed([row("a1", hostile, '</li><script>x()</script>')]);
  const r = rows(h)[0];
  assert.ok(r.textContent.includes(hostile));
  assert.ok(r.textContent.includes("<script>x()</script>"));
  assert.equal(r.all((k) => ["IMG", "SCRIPT", "B"].includes(k.tagName)).length, 0);
});

test("a Refresh answered after a successful Enroll does not put the enrolled row back", async () => {
  const h = await listed([row("a1", "One", "/x"), row("b2", "Two", "/y")]);
  h.$("session-refresh").click();
  await settle();
  rowButton(rows(h)[0]).click();
  await settle();
  await h.answer(ENROLL, 200, { ok: true });
  assert.equal(rows(h).length, 1);
  // The list was captured before the Enroll, so it still holds a1.
  await h.answer(SESSIONS, 200, list([row("a1", "One", "/x"), row("b2", "Two", "/y")]));
  assert.equal(rows(h).length, 1);
  assert.equal(rows(h)[0].getAttribute("data-session"), "b2");
  h.$("session-refresh").click();
  await settle();
  await h.answer(SESSIONS, 200, list([row("b2", "Two", "/y")]));
  assert.equal(rows(h).length, 1);
});

test("a typed Pi Enroll completing while the list GET is pending keeps its row off the list", async () => {
  const h = await listed([row("a1", "One", "/x"), row("b2", "Two", "/y")]);
  h.$("session-refresh").click();
  await settle();
  h.$("enroll-input").value = "a1";
  h.$("enroll-form").dispatch("submit");
  await settle();
  await h.answer(ENROLL, 200, { ok: true });
  assert.deepEqual(rows(h).map((r) => r.getAttribute("data-session")), ["b2"]);
  await h.answer(SESSIONS, 200, list([row("a1", "One", "/x"), row("b2", "Two", "/y")]));
  assert.deepEqual(rows(h).map((r) => r.getAttribute("data-session")), ["b2"]);
});

test("a refused typed Pi Enroll leaves the list as it was", async () => {
  const h = await listed([row("a1", "One", "/x")]);
  h.$("enroll-input").value = "a1";
  h.$("enroll-form").dispatch("submit");
  await settle();
  await h.answer(ENROLL, 409, { error: "unknown session" });
  assert.equal(rows(h).length, 1);
});
