// Pair once: the page's Web Lock, the token kept in localStorage, and each
// load's activation, through the real page in the page harness
// (page_harness.js). Run by tests/test_desk_conversation_js.py with
// `node --test`.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const nodeCrypto = require("node:crypto");
const { G } = require("./grant_ids.js");
const { L, PATH, POLL, settle, page, snap, paired } = require("./page_harness.js");

const KEY = "desk.token";
const ACTIVATION = "/desk/api/activation";
const ACTIVATE = "/desk/api/activate";
const OTHER_TAB = "The desk is open in another tab on this tablet. Close that tab and this one starts by itself.";
const MEMORY_ONLY = "This browser can't keep the pairing; reloading means pairing again.";
const STORE_UNREADABLE = "The desk can't read its saved pairings. On the Pi run: llm-switchboard desk status";
const STORE_ERROR = "The desk could not save the pairing; retrying.";

async function load(opts) {
  const h = page(opts);
  await settle();
  return h;
}

// Every call the page sent that needs the hub's credential.
const protectedCalls = (h) => h.calls.filter((c) => c.path.startsWith("/desk/api/"));
const auths = (h, p) => h.all(p).map((c) => c.auth);

// Through the claim, with the two activation calls left for the test.
async function claimedManually(opts) {
  const h = await load(Object.assign({ manualActivation: true }, opts));
  await h.advance(2000);
  assert.equal(h.all("/desk/pair/claim").length, 1);
  return h;
}

test("everything waits for the lock: another tab holding it leaves only the waiting message", async () => {
  const h = await load({ lockBusy: true });
  assert.deepEqual(h.lockRequests, ["desk-page"]);
  await h.advance(5000);
  assert.equal(h.calls.length, 0, "the page called the hub without the lock");
  assert.equal(h.$("boot").hidden, false);
  assert.equal(h.$("boot-status").textContent, OTHER_TAB);
  assert.equal(h.$("pairing").hidden, true);
  assert.equal(h.$("desk").hidden, true);
  assert.equal(h.$("boot-reload").hidden, true);
});

test("a free lock never shows the waiting message", async () => {
  const h = await load();
  assert.equal(h.$("boot-status").textContent, "");
  assert.equal(h.$("pairing").hidden, false);
});

test("the page starts by itself when the lock arrives, as a fresh load would", async () => {
  const h = await load({ lockBusy: true, stored: { [KEY]: "kept" } });
  await h.advance(1000);
  assert.equal(h.calls.length, 0);
  await h.releaseLock();
  assert.equal(h.$("boot").hidden, true);
  assert.deepEqual(auths(h, ACTIVATION), ["Bearer kept"]);
  assert.equal(h.pending(PATH.STATE).length, 1);
});

for (const [name, opts] of [["no navigator.locks", { noLocks: true }], ["a rejected lock request", { lockRejects: true }]]) {
  test(name + " pairs in memory only, says so on the pairing screen, and never touches storage", async () => {
    const h = await load(Object.assign({ stored: { [KEY]: "kept" } }, opts));
    assert.equal(h.all("/desk/pair/start").length, 1, "a memory-only page used the stored token");
    assert.equal(h.$("pair-memory").hidden, false);
    assert.equal(h.$("pair-memory").textContent, MEMORY_ONLY);
    await h.advance(2000);
    assert.equal(h.$("desk").hidden, false);
    assert.deepEqual(h.store, { [KEY]: "kept" });
  });
}

test("a stored token is read on load: no pairing, and the page activates with it", async () => {
  const h = await load({ stored: { [KEY]: "kept" } });
  assert.equal(h.all("/desk/pair/start").length, 0);
  assert.equal(h.$("pairing").hidden, true);
  assert.equal(h.$("desk").hidden, false);
  assert.deepEqual(h.all(ACTIVATE).map((c) => c.body), [{ build: "build-1", prior: "e.0" }]);
  assert.equal(h.pending(PATH.STATE)[0].auth, "Bearer kept.act1");
  assert.equal(h.pending("/desk/api/startup")[0].auth, "Bearer kept.act1");
});

test("a claim stores its token, and pairing is no longer said to end with a reload", async () => {
  const h = await paired();
  assert.deepEqual(h.store, { [KEY]: "tok" });
  assert.equal(h.$("pair-memory").hidden, true);
  assert.equal(h.$("banner-memory").hidden, true);
  assert.doesNotMatch(h.$("pairing").textContent, /Reloading this page/);
});

test("no protected call is made before activate answers", async () => {
  const h = await claimedManually();
  assert.deepEqual(protectedCalls(h).map((c) => c.path), [ACTIVATION]);
  assert.deepEqual(h.all(ACTIVATION)[0].body, {});
  assert.equal(h.all(ACTIVATION)[0].auth, "Bearer tok");
  await h.answer(ACTIVATION, 200, { prior: "r1.4" });
  assert.deepEqual(protectedCalls(h).map((c) => c.path), [ACTIVATION, ACTIVATE]);
  assert.equal(h.all(ACTIVATE)[0].auth, "Bearer tok");
  assert.deepEqual(h.all(ACTIVATE)[0].body, { build: "build-1", prior: "r1.4" });
  await h.advance(5000);
  assert.equal(protectedCalls(h).length, 2);
  assert.equal(h.$("desk").hidden, true);
  await h.answer(ACTIVATE, 200, { activation: "a9" });
  assert.equal(h.$("desk").hidden, false);
  assert.equal(h.pending(PATH.STATE)[0].auth, "Bearer tok.a9");
});

test("a 401 on activation drops the stored token and pairs again", async () => {
  const h = await load({ stored: { [KEY]: "old" }, manualActivation: true });
  await h.answer(ACTIVATION, 401, { error: "unauthorized" });
  assert.deepEqual(h.store, {});
  assert.equal(h.$("pairing").hidden, false);
  assert.equal(h.all("/desk/pair/start").length, 1);
});

test("a 401 removes the stored token only while it is still the one refused", async () => {
  const kept = await paired();
  await kept.answer("/desk/api/startup", 401, { error: "unauthorized" });
  assert.deepEqual(kept.store, {});
  const newer = await paired();
  newer.store[KEY] = "another page's";
  await newer.answer("/desk/api/startup", 401, { error: "unauthorized" });
  assert.deepEqual(newer.store, { [KEY]: "another page's" });
});

test("storage that throws on read: memory only, with the notice", async () => {
  for (const what of ["get", "access"]) {
    const h = page({ stored: { [KEY]: "kept" } });
    h.storageThrows[what] = true;
    await settle();
    assert.equal(h.all(ACTIVATION).length, 0, what);
    assert.equal(h.$("pair-memory").hidden, false, what);
    await h.advance(2000);
    assert.equal(h.$("desk").hidden, false, what);
  }
});

test("storage that throws on the write after a claim: the token kept in memory, no second claim, the notice", async () => {
  const h = page();
  h.storageThrows.set = true;
  await settle();
  await h.advance(2000);
  assert.equal(h.$("desk").hidden, false);
  assert.equal(h.$("banner-memory").hidden, false);
  assert.equal(h.$("banner-memory").textContent, MEMORY_ONLY);
  assert.equal(h.pending(PATH.STATE)[0].auth, "Bearer tok.act1");
  await h.advance(10000);
  assert.equal(h.all("/desk/pair/claim").length, 1);
  assert.equal(h.all("/desk/pair/start").length, 1);
});

for (const [name, opts] of [["", {}], [" in memory-only mode", { noLocks: true }]]) {
  test("after a 401 the same document pairs again and activates the new token" + name, async () => {
    const h = await paired(undefined, opts);
    h.claimToken = "tok2";
    await h.answer("/desk/api/startup", 401, { error: "unauthorized" });
    assert.equal(h.$("pairing").hidden, false);
    await h.advance(2000);
    assert.deepEqual(auths(h, ACTIVATION), ["Bearer tok", "Bearer tok2"]);
    assert.equal(h.$("desk").hidden, false);
    assert.equal(h.pending(PATH.STATE)[0].auth, "Bearer tok2.act2");
    // The earlier token's poll, still open, answers for nothing.
    assert.equal(h.pending(PATH.STATE).length, 1);
  });
}

test("a 403 on activate shows Reload, not New code, and never retries", async () => {
  const h = await claimedManually();
  await h.answer(ACTIVATION, 200, { prior: "r1.0" });
  await h.answer(ACTIVATE, 403, { error: "page out of date; reload it" });
  assert.equal(h.$("boot-status").textContent, "This page is out of date.");
  assert.equal(h.$("boot-reload").hidden, false);
  assert.equal(h.$("pair-new").hidden, true);
  assert.equal(h.$("pairing").hidden, true);
  await h.advance(60000);
  assert.equal(h.all(ACTIVATION).length, 1);
  assert.equal(h.all("/desk/pair/start").length, 1);
  assert.deepEqual(h.store, { [KEY]: "tok" });
  h.$("boot-reload").click();
  assert.equal(h.reloads, 1);
});

test("a raced activate is read and repeated", async () => {
  const h = await claimedManually();
  for (let i = 0; i < 2; i++) {
    await h.answer(ACTIVATION, 200, { prior: "r1." + i });
    await h.answer(ACTIVATE, 409, { error: "activation raced" });
  }
  await h.answer(ACTIVATION, 200, { prior: "r1.2" });
  await h.answer(ACTIVATE, 200, { activation: "a3" });
  assert.equal(h.$("desk").hidden, false);
  assert.equal(h.pending(PATH.STATE)[0].auth, "Bearer tok.a3");
});

test("an activate that keeps racing shows the hub's message with Reload", async () => {
  const h = await claimedManually();
  for (let i = 0; i < 4; i++) {
    await h.answer(ACTIVATION, 200, { prior: "r1." + i });
    await h.answer(ACTIVATE, 409, { error: "activation raced" });
  }
  assert.equal(h.$("boot-status").textContent, "activation raced");
  assert.equal(h.$("boot-reload").hidden, false);
  await h.advance(60000);
  assert.equal(h.all(ACTIVATION).length, 4);
});

test("a network failure on activation retries with the stored token kept", async () => {
  const h = await load({ stored: { [KEY]: "kept" }, manualActivation: true });
  h.pending(ACTIVATION)[0].fail();
  await settle();
  assert.equal(h.$("boot-status").textContent, "Cannot reach the hub; retrying.");
  assert.deepEqual(h.store, { [KEY]: "kept" });
  await h.advance(1000);
  assert.deepEqual(auths(h, ACTIVATION), ["Bearer kept", "Bearer kept"]);
  assert.equal(h.all("/desk/pair/start").length, 0);
});

test("a 503 on activation shows the store message and retries", async () => {
  const h = await load({ stored: { [KEY]: "kept" }, manualActivation: true });
  await h.answer(ACTIVATION, 503, { error: "token store unreadable" });
  assert.equal(h.$("boot-status").textContent, STORE_UNREADABLE);
  assert.deepEqual(h.store, { [KEY]: "kept" });
  await h.advance(1000);
  assert.equal(h.all(ACTIVATION).length, 2);
  await h.answer(ACTIVATION, 200, { prior: "r1.0" });
  await h.answer(ACTIVATE, 503, { error: "token store unreadable" });
  assert.equal(h.$("boot-status").textContent, STORE_UNREADABLE);
  await h.advance(2000);
  await h.answer(ACTIVATION, 200, { prior: "r1.0" });
  await h.answer(ACTIVATE, 200, { activation: "a1" });
  assert.equal(h.$("desk").hidden, false);
});

test("a 503 on the state poll shows the store message until a snapshot comes", async () => {
  const h = await paired();
  await h.answer(POLL, 503, { error: "token store unreadable" });
  assert.equal(h.$("banner-token-store").hidden, false);
  assert.equal(h.$("banner-token-store").textContent, STORE_UNREADABLE);
  assert.equal(h.$("pairing").hidden, true, "a 503 is not a 401: the token stays");
  assert.deepEqual(h.store, { [KEY]: "tok" });
  await h.advance(1000);
  await h.answer(POLL, 200, snap());
  assert.equal(h.$("banner-token-store").hidden, true);
});

test("a claim answered 503 keeps polling the same claim, with the store's message", async () => {
  const h = await load({ manualClaim: true });
  for (const [error, text] of [["token store error", STORE_ERROR], ["token store unreadable", STORE_UNREADABLE],
    ["token store error", STORE_ERROR]]) {
    await h.advance(2000);
    await h.answer("/desk/pair/claim", 503, { error });
    assert.equal(h.$("pair-status").textContent, text);
    assert.equal(h.$("pair-new").hidden, true);
  }
  await h.advance(2000);
  await h.answer("/desk/pair/claim", 200, { token: "tok" });
  const claims = h.all("/desk/pair/claim");
  assert.equal(claims.length, 4);
  assert.ok(claims.every((c) => c.body.pair_id === "p1" && c.body.secret === claims[0].body.secret));
  assert.equal(h.$("desk").hidden, false);
});

test("claims stop at the code's deadline plus the page's grace, and the page says the code expired", async () => {
  const h = await load({ manualClaim: true, fakeClock: true });
  // The code lives 300 s; a claim is still sent up to 5 s past that.
  for (let at = 2000; at <= 304000; at += 2000) {
    await h.advance(2000);
    await h.answer("/desk/pair/claim", 409, { error: "not confirmed" });
  }
  assert.equal(h.all("/desk/pair/claim").length, 152);
  await h.advance(2000);
  assert.equal(h.pending("/desk/pair/claim").length, 0);
  assert.equal(h.all("/desk/pair/claim").length, 152, "a claim went out after the cutoff");
  assert.equal(h.$("pair-status").textContent, "The code expired.");
  assert.equal(h.$("pair-new").hidden, false);
});

test("the pairing id and its revoke command show in Settings", async () => {
  const h = await paired();
  const id = nodeCrypto.createHash("sha256").update("tok").digest("hex").slice(0, 8);
  assert.equal(h.$("pairing-id").textContent,
    "This tablet's pairing: " + id + ". To end it, on the Pi run: llm-switchboard desk revoke --token " + id);
  await h.answer("/desk/api/startup", 401, { error: "unauthorized" });
  assert.equal(h.$("pairing-id").textContent, "");
});

test("a grant that returns while the page pairs again is not released without a credential, and the new token stays", async () => {
  const h = await paired();
  // A Start whose grant request is given up on at the step deadline.
  h.$("conv-start").click();
  await settle();
  await h.answer(PATH.STATE, 200, snap());
  const grant = h.pending(PATH.GRANT)[0];
  await h.advance(L.LIMITS.STEP_MS);
  // A 401 on another call drops the token, and pairing starts again.
  await h.answer("/desk/api/startup", 401, { error: "unauthorized" });
  assert.equal(h.$("pairing").hidden, false);
  // The abandoned request answers with a grant while the page is unpaired.
  grant.answer(200, { grant: G.g1, expires_in: 15 });
  await settle();
  h.claimToken = "tok2";
  await h.advance(2000);
  assert.equal(h.$("pairing").hidden, true);
  assert.deepEqual(protectedCalls(h).filter((c) => !c.auth).map((c) => c.path), [],
    "a protected call went out without its credential");
  // Whatever went out with no credential is refused only now.
  for (const c of h.pending(PATH.RELEASE)) c.answer(401, { error: "unauthorized" });
  await settle();
  assert.deepEqual(h.store, { [KEY]: "tok2" });
  assert.equal(h.$("pairing").hidden, true);
  assert.equal(h.all("/desk/pair/start").length, 2);
});

test("a 503 'token store unreadable' on pair/start is retried with backoff, then pairs", async () => {
  const h = page({ manualStart: true });
  await settle();
  await h.answer("/desk/pair/start", 503, { error: "token store unreadable" });
  assert.equal(h.$("boot-status").textContent, STORE_UNREADABLE);
  await h.advance(1000);
  assert.equal(h.all("/desk/pair/start").length, 2);
  await h.answer("/desk/pair/start", 503, { error: "token store unreadable" });
  await h.advance(1000);
  assert.equal(h.all("/desk/pair/start").length, 2, "the backoff did not grow");
  await h.advance(1000);
  assert.equal(h.all("/desk/pair/start").length, 3);
  await h.answer("/desk/pair/start", 200, { pair_id: "p1", code: "ABC-DEF", expires_in: 300 });
  assert.equal(h.$("pair-code").textContent, "ABC-DEF");
  assert.equal(h.$("pairing").hidden, false);
});

test("a retry of pair/start that fires after a newer attempt does nothing", async () => {
  const h = page({ manualStart: true });
  await settle();
  await h.answer("/desk/pair/start", 503, { error: "token store unreadable" });
  h.$("pair-new").click();
  await settle();
  await h.advance(5000);
  assert.equal(h.all("/desk/pair/start").length, 2, "the stale retry started a second attempt");
});

const UNREADABLE = { error: "token store unreadable" };
const PAIRED = { pair_id: "p1", code: "ABC-DEF", expires_in: 300 };

test("an unreadable store, then a stopped hub, then the restarted hub: the page pairs", async () => {
  const h = page({ manualStart: true });
  await settle();
  await h.answer("/desk/pair/start", 503, UNREADABLE);
  await h.advance(1000);
  h.pending("/desk/pair/start")[0].fail();
  await settle();
  assert.equal(h.$("boot-status").textContent, "Cannot reach the hub; retrying.");
  await h.advance(2000);
  assert.equal(h.all("/desk/pair/start").length, 3);
  await h.answer("/desk/pair/start", 200, PAIRED);
  assert.equal(h.$("pair-code").textContent, "ABC-DEF");
  assert.equal(h.$("pairing").hidden, false);
});

test("a stopped hub on pair/start keeps the backoff going at its intervals", async () => {
  const h = page({ manualStart: true });
  await settle();
  await h.answer("/desk/pair/start", 503, UNREADABLE);
  let seen = 1;
  for (const wait of [1000, 2000, 4000, 8000, 10000, 10000]) {
    await h.advance(wait - 1);
    assert.equal(h.all("/desk/pair/start").length, seen, "tried before its interval");
    await h.advance(1);
    seen += 1;
    assert.equal(h.all("/desk/pair/start").length, seen);
    h.pending("/desk/pair/start")[0].fail();
    await settle();
  }
});

test("a first pair/start that meets a stopped hub retries until the hub answers", async () => {
  const h = page({ manualStart: true });
  await settle();
  h.pending("/desk/pair/start")[0].fail();
  await settle();
  await h.advance(1000);
  assert.equal(h.all("/desk/pair/start").length, 2);
  h.pending("/desk/pair/start")[0].fail();
  await settle();
  await h.advance(2000);
  await h.answer("/desk/pair/start", 200, PAIRED);
  assert.equal(h.$("pair-code").textContent, "ABC-DEF");
});

test("a real refusal on a pair/start retry ends the recovery", async () => {
  const h = page({ manualStart: true });
  await settle();
  await h.answer("/desk/pair/start", 503, UNREADABLE);
  await h.advance(1000);
  await h.answer("/desk/pair/start", 429, { error: "too many pairings" });
  assert.equal(h.$("pair-new").hidden, false);
  await h.advance(60000);
  assert.equal(h.all("/desk/pair/start").length, 2);
});

test("a pair/start retry after the page moved on does nothing", async () => {
  const h = page({ manualStart: true });
  await settle();
  h.pending("/desk/pair/start")[0].fail();
  await settle();
  h.$("pair-new").click();
  await settle();
  await h.advance(5000);
  assert.equal(h.all("/desk/pair/start").length, 2, "the stale retry started another attempt");
});

test("a tab waiting for the lock is inert: Settings stays shut and hiding it touches no speech", async () => {
  const h = await load({ lockBusy: true });
  h.$("settings-toggle").click();
  await settle();
  assert.equal(h.$("settings").hidden, true);
  h.document.visibilityState = "hidden";
  await h.fire("visibilitychange");
  await h.fire("pagehide");
  assert.equal(h.synth.cancels, 0);
  await h.releaseLock();
  h.$("settings-toggle").click();
  assert.equal(h.$("settings").hidden, false, "a started page opens Settings");
});
