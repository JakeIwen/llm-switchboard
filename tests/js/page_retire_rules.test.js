// The two rules behind a 412's decision (page_retire.js), driven through
// the real page (page_harness.js), sender by sender: the tap send, the
// conversation's voice send and the startup acknowledgement.
// Rule A: an operation handed off, or whose outcome could not be learned,
// keeps the page (the warning with Reload, never a reload by itself) until
// this page learns that operation's own definitive outcome. A snapshot that
// lists it as unknown or not at all, a new hub epoch, a 401 and a new
// pairing, a target switch, a hidden tab and a timer are not that.
// Rule B: a definitive answer is a fact: a call's own 412 settles it as not
// sent from its status line, whenever its body comes, and the refusals that
// prove "not sent" are one list (desk_logic.js NOT_SENT) for every sender.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const {
  L, PATH, POLL, REASON, settle, snap, target, rq, voiceRq, paired, converse, voiceSend, tapTicket, last
} = require("./page_harness.js");
const R = require("../../llm_switchboard/desk/static/page_retire.js");

const STALE = { error: "stale page" };
const STARTUP = "/desk/api/startup";
const ACK = "/desk/api/startup/ack";
const TWO = () => ({ targets: [target("s1"), target("s2")] });

function warned(h) {
  assert.equal(h.reloads, 0, "the page reloaded with something unresolved");
  assert.equal(h.$("banner-retired").hidden, false);
  assert.equal(h.$("retired-text").textContent, R.WARNING);
}

// A 412 on this pairing's newest state poll: a call other than any sender's.
// After a long outage the poll may be between retries: the next one is waited for.
async function unrelated412(h) {
  while (!last(h, POLL)) await h.advance(1000);
  last(h, POLL).answer(412, STALE);
  await settle();
}

// Snapshots on this pairing's newest poll, each poll started after the one before.
async function polls(h, ...snaps) {
  for (const s of snaps) {
    last(h, POLL).answer(200, s);
    await settle();
  }
}

// A 401 answering `call` drops the token; the page pairs again and takes the
// new pairing's first snapshot.
async function repair(h, call, first) {
  call.answer(401, { error: "unauthorized" });
  await settle();
  await h.advance(2000);
  assert.ok(h.$("pairing").hidden, "the page did not pair again");
  last(h, PATH.STATE).answer(200, first || snap(TWO()));
  await settle();
}

async function hide(h) {
  h.document.visibilityState = "hidden";
  await h.fire("visibilitychange");
}

// ---- the tap send ---------------------------------------------------------

// Two targets, s1 selected, a tap send to it left open.
async function tapOpen() {
  const h = await paired(snap(TWO()));
  h.target("s1").click();
  tapTicket(h);
  await h.answer(PATH.TICKET, 200, { ticket: "tap-ticket" });
  h.$("review-btn").click();
  h.$("send-btn").click();
  await settle();
  assert.equal(h.pending(PATH.SEND).length, 1);
  return h;
}

async function tapHandedOff() {
  const h = await tapOpen();
  await h.answer(PATH.SEND, 200, { request_id: "t1", state: "handed_off" });
  return h;
}

const TAP_KEEPS = {
  "a snapshot lists it as unknown": async () => {
    const h = await tapHandedOff();
    await polls(h, snap(Object.assign(TWO(), { requests: [rq("t1", "unknown")] })));
    return h;
  },
  "snapshots started after its hand-off no longer list it": async () => {
    const h = await tapHandedOff();
    await polls(h, snap(TWO()), snap(TWO()), snap(TWO()));
    return h;
  },
  "a new hub epoch that cannot know it": async () => {
    const h = await tapHandedOff();
    await polls(h, snap(Object.assign(TWO(), { epoch: "e2" })), snap(Object.assign(TWO(), { epoch: "e2" })));
    return h;
  },
  "a 401 and a new pairing while it was in flight, handed off after": async () => {
    const h = await tapOpen();
    await repair(h, last(h, POLL));
    await h.answer(PATH.SEND, 200, { request_id: "t1", state: "handed_off" });
    await polls(h, snap(TWO()), snap(TWO()));
    return h;
  },
  "a 401 and a new pairing while it was in flight, still unanswered": async () => {
    const h = await tapOpen();
    await repair(h, last(h, POLL));
    return h;
  },
  "a 401 and a new pairing after its hand-off": async () => {
    const h = await tapHandedOff();
    await repair(h, last(h, POLL));
    await polls(h, snap(TWO()));
    return h;
  },
  "a switch to another target": async () => {
    const h = await tapHandedOff();
    h.target("s2").click();
    await settle();
    return h;
  },
  "a hidden tab": async () => {
    const h = await tapHandedOff();
    await hide(h);
    return h;
  },
  "every display timer passing": async () => {
    const h = await tapHandedOff();
    await h.advance(10 * 60 * 1000);
    return h;
  },
  "an unknown delivery, then snapshots listing nothing": async () => {
    const h = await tapOpen();
    await h.answer(PATH.SEND, 200, { request_id: "t1", state: "unknown" });
    await polls(h, snap(TWO()), snap(TWO()));
    return h;
  }
};

for (const [name, drive] of Object.entries(TAP_KEEPS)) {
  test("tap send: " + name + " leaves it unresolved, so an unrelated 412 warns", async () => {
    const h = await drive();
    await unrelated412(h);
    warned(h);
  });
}

test("tap send: a snapshot listing its hand-off answered settles it, and an unrelated 412 reloads", async () => {
  const h = await tapHandedOff();
  await hide(h);
  await polls(h, snap(Object.assign(TWO(), { requests: [rq("t1", "answered", "ok")] })), snap(TWO()));
  await unrelated412(h);
  assert.equal(h.reloads, 1);
});

// ---- the voice send -------------------------------------------------------

async function voiceOpen() {
  const h = await paired(snap(TWO()));
  h.target("s1").click();
  await converse(h, snap(TWO()));
  await voiceSend(h, "check the logs");
  return h;
}

async function voiceHandedOff() {
  const h = await voiceOpen();
  await h.answer(PATH.SEND, 200, { request_id: "v1", state: "handed_off" });
  return h;
}

const VOICE_KEEPS = {
  "a hidden tab, then a snapshot listing it as unknown": async () => {
    const h = await voiceHandedOff();
    await hide(h);
    await polls(h, snap(Object.assign(TWO(), { requests: [voiceRq("v1", "unknown")] })), snap(TWO()));
    return h;
  },
  "a snapshot listing it as unknown while waiting": async () => {
    const h = await voiceHandedOff();
    await polls(h, snap(Object.assign(TWO(), { requests: [voiceRq("v1", "unknown")] })), snap(TWO()));
    return h;
  },
  "a hidden tab, then snapshots no longer listing it": async () => {
    const h = await voiceHandedOff();
    await hide(h);
    await polls(h, snap(TWO()), snap(TWO()));
    return h;
  },
  "a new hub epoch that cannot know it": async () => {
    const h = await voiceHandedOff();
    await polls(h, snap(Object.assign(TWO(), { epoch: "e2" })), snap(Object.assign(TWO(), { epoch: "e2" })));
    return h;
  },
  "a 401 and a new pairing while it was in flight, handed off after": async () => {
    const h = await voiceOpen();
    await repair(h, last(h, POLL));
    await h.answer(PATH.SEND, 200, { request_id: "v1", state: "handed_off" });
    await polls(h, snap(TWO()));
    return h;
  },
  "a 401 and a new pairing while it was in flight, still unanswered": async () => {
    const h = await voiceOpen();
    await repair(h, last(h, POLL));
    return h;
  },
  "a switch to another target": async () => {
    const h = await voiceHandedOff();
    h.target("s2").click();
    await settle();
    return h;
  },
  "its reply wait passing": async () => {
    const h = await voiceHandedOff();
    await h.advance(L.LIMITS.REPLY_WAIT_MS + 1000);
    return h;
  }
};

for (const [name, drive] of Object.entries(VOICE_KEEPS)) {
  test("voice send: " + name + " leaves it unresolved, so an unrelated 412 warns", async () => {
    const h = await drive();
    await unrelated412(h);
    warned(h);
  });
}

test("voice send: a snapshot listing its hand-off answered settles it, and an unrelated 412 reloads", async () => {
  const h = await voiceHandedOff();
  await hide(h);
  await polls(h, snap(Object.assign(TWO(), { requests: [voiceRq("v1", "answered", "Done.")] })), snap(TWO()));
  await unrelated412(h);
  assert.equal(h.reloads, 1);
});

// ---- the startup acknowledgement ------------------------------------------

const BLOCKED = { sessions: [{ session_id: "s1", digest: "d1", capture: "warning" }] };

// The page's Date.now (an outcome's minute on screen) follows the harness clock.
async function ackOpen() {
  const h = await paired(snap(TWO()));
  const PageDate = vm.runInContext("Date", h.win);
  const base = PageDate.now() - h.t;
  PageDate.now = () => base + h.t;
  await h.answer(STARTUP, 200, BLOCKED);
  h.$("startup-list").all((k) => k.getAttribute("data-testid") === "startup-ack")[0].click();
  await settle();
  assert.equal(h.pending(ACK).length, 1);
  return h;
}

async function ackUnknown() {
  const h = await ackOpen();
  await h.answer(ACK, 200, { sent: false });
  assert.match(h.$("startup-outcomes").textContent, /^Result unknown/);
  return h;
}

const ACK_KEEPS = {
  "a listing that shows its session gone": async () => {
    const h = await ackUnknown();
    await h.answer(STARTUP, 200, { sessions: [] });
    await h.advance(61000);
    return h;
  },
  "a listing that shows its session with another view": async () => {
    const h = await ackUnknown();
    await h.answer(STARTUP, 200, { sessions: [{ session_id: "s1", digest: "d2", capture: "warning" }] });
    await h.advance(61000);
    return h;
  },
  "a 401 and a new pairing while it was in flight, failing after": async () => {
    const h = await ackOpen();
    await repair(h, last(h, POLL));
    h.pending(ACK)[0].fail();
    await settle();
    return h;
  },
  "a 401 and a new pairing while it was in flight, still unanswered": async () => {
    const h = await ackOpen();
    await repair(h, last(h, POLL));
    return h;
  },
  "a 401 and a new pairing after its unknown result": async () => {
    const h = await ackUnknown();
    await repair(h, last(h, POLL));
    return h;
  },
  "its outcome's minute passing": async () => {
    const h = await ackUnknown();
    await h.advance(61000);
    return h;
  }
};

for (const [name, drive] of Object.entries(ACK_KEEPS)) {
  test("acknowledgement: " + name + " leaves it unresolved, so an unrelated 412 warns", async () => {
    const h = await drive();
    await unrelated412(h);
    warned(h);
  });
}

test("acknowledgement: its own answer after a 401 and a new pairing settles it, and an unrelated 412 reloads", async () => {
  const h = await ackOpen();
  await repair(h, last(h, POLL));
  await h.answer(ACK, 200, { sent: true });
  assert.equal(h.$("startup-outcomes").textContent, "", "an earlier pairing's outcome was drawn");
  await unrelated412(h);
  assert.equal(h.reloads, 1);
});

// ---- Rule B: a call's own 412 is settled at its status line ----------------

test("tap send: its own 412 settles it as not sent at the status line, and a body held past the deadline changes nothing", async () => {
  const h = await tapOpen();
  const body = await h.headers(PATH.SEND, 412);
  assert.equal(h.$("send-result").textContent, "Not sent: stale page.");
  assert.equal(h.reloads, 1);
  await h.advance(60000);
  await body.arrive(STALE);
  assert.equal(h.$("send-result").textContent, "Not sent: stale page.");
  assert.equal(h.reloads, 1);
});

test("voice send: its own 412 settles it as not sent at the status line, and a body held past the deadline changes nothing", async () => {
  const h = await voiceOpen();
  const body = await h.headers(PATH.SEND, 412);
  assert.match(h.state(), new RegExp(REASON.NOT_SENT));
  assert.match(h.state(), /not sent: stale page/);
  assert.equal(h.reloads, 1);
  await h.advance(L.LIMITS.SEND_DEADLINE_MS + 1000);
  await body.arrive(STALE);
  assert.match(h.state(), new RegExp(REASON.NOT_SENT));
  assert.doesNotMatch(h.state(), new RegExp(REASON.UNKNOWN));
});

test("acknowledgement: its own 412 settles it as not typed at the status line, and a body held past the deadline changes nothing", async () => {
  const h = await ackOpen();
  const body = await h.headers(ACK, 412);
  assert.match(h.$("startup-outcomes").textContent, /^Not sent to label s1: stale page\. Nothing was typed this time\.$/);
  assert.equal(h.reloads, 1);
  await h.advance(60000);
  await body.arrive(STALE);
  assert.doesNotMatch(h.$("startup-outcomes").textContent, /Result unknown/);
});

// ---- Rule B: one list of refusals that prove "not sent" -------------------

test("tap send: 503 token store unreadable is not sent, and leaves nothing unresolved", async () => {
  const h = await tapOpen();
  await h.answer(PATH.SEND, 503, { error: "token store unreadable" });
  assert.equal(h.$("send-result").textContent, "Not sent: token store unreadable.");
  await unrelated412(h);
  assert.equal(h.reloads, 1);
});

test("tap send: a 503 with no body stays unknown and keeps the page", async () => {
  const h = await tapOpen();
  await h.answer(PATH.SEND, 503);
  assert.match(h.$("send-result").textContent, /^Delivery unknown/);
  await unrelated412(h);
  warned(h);
});

test("voice send: 503 token store unreadable is not sent, and leaves nothing unresolved", async () => {
  const h = await voiceOpen();
  await h.answer(PATH.SEND, 503, { error: "token store unreadable" });
  assert.match(h.state(), new RegExp(REASON.NOT_SENT));
  await unrelated412(h);
  assert.equal(h.reloads, 1);
});

test("acknowledgement: 503 token store unreadable typed nothing, and leaves nothing unresolved", async () => {
  const h = await ackOpen();
  await h.answer(ACK, 503, { error: "token store unreadable" });
  assert.match(h.$("startup-outcomes").textContent, /^Not sent to label s1: token store unreadable\./);
  await unrelated412(h);
  assert.equal(h.reloads, 1);
});

test("acknowledgement: a 503 with no body stays unknown and keeps the page", async () => {
  const h = await ackOpen();
  await h.answer(ACK, 503);
  assert.match(h.$("startup-outcomes").textContent, /^Result unknown/);
  await unrelated412(h);
  warned(h);
});

// ---- The hub's catch-all 500 proves nothing about delivery ----------------

test("acknowledgement: a 500 internal error is unknown, stays unresolved, and a following 412 warns", async () => {
  const h = await ackOpen();
  await h.answer(ACK, 500, { error: "internal error" });
  assert.match(h.$("startup-outcomes").textContent, /^Result unknown/);
  assert.doesNotMatch(h.$("startup-outcomes").textContent, /Nothing was typed/);
  await unrelated412(h);
  warned(h);
});

test("tap send: a 500 internal error is unknown and keeps the page", async () => {
  const h = await tapOpen();
  await h.answer(PATH.SEND, 500, { error: "internal error" });
  assert.match(h.$("send-result").textContent, /^Delivery unknown/);
  await unrelated412(h);
  warned(h);
});

test("voice send: a 500 internal error is unknown and keeps the page", async () => {
  const h = await voiceOpen();
  await h.answer(PATH.SEND, 500, { error: "internal error" });
  assert.match(h.state(), new RegExp(REASON.UNKNOWN));
  await unrelated412(h);
  warned(h);
});
