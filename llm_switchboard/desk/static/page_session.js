// The tablet page's credential: the Web Lock that keeps one live page per
// browser, the token kept in localStorage across loads, pairing when there
// is none, and this load's activation, which every protected call but the
// two that obtain it carries (`<token>.<activation>`). The session counter
// stops an earlier token's loops and drops its answers. Same rules as
// app.js: no build step, text only through textContent; app.js asks it
// for the credential per call (hub_api.js).
(function () {
  "use strict";

  var CLAIM_EVERY_MS = 2000;
  var STORAGE_KEY = "desk.token";
  var LOCK_NAME = "desk-page";
  // The lock is normally granted at once; the other-tab message waits this
  // long so a free lock never flashes it on every load.
  var OTHER_TAB_AFTER_MS = 400;
  // A living page that loses the activation race reads and activates again
  // this many times in all before it shows the hub's message.
  var ACTIVATE_TRIES = 4;
  var REVOKE_COMMAND = "llm-switchboard desk revoke --token ";

  var TEXT = Object.freeze({
    OTHER_TAB: "The desk is open in another tab on this tablet. Close that tab and this one starts by itself.",
    MEMORY_ONLY: "This browser can't keep the pairing; reloading means pairing again.",
    CONNECTING: "Connecting to the desk...",
    UNREACHABLE: "Cannot reach the hub; retrying.",
    OUT_OF_DATE: "This page is out of date.",
    STORE_UNREADABLE: "The desk can't read its saved pairings. On the Pi run: llm-switchboard desk status",
    STORE_ERROR: "The desk could not save the pairing; retrying."
  });
  // The hub's 503 texts (refusals.py) and what the page shows for each.
  var STORE_TEXT = { "token store unreadable": TEXT.STORE_UNREADABLE, "token store error": TEXT.STORE_ERROR };

  function toHex(bytes) {
    return Array.prototype.map.call(new Uint8Array(bytes), function (b) {
      return ("0" + b.toString(16)).slice(-2);
    }).join("");
  }

  function sha256Hex(text) {
    return crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)).then(toHex);
  }

  // The hub refuses a claim or an activation from a page of another build
  // (a tab from before an install).
  function pageBuild() {
    var meta = document.querySelector('meta[name="desk-build"]');
    return meta ? meta.getAttribute("content") : "";
  }

  // The store message for a 503 the hub answered, or null.
  function storeText(r) {
    return r && r.status === 503 && r.data && STORE_TEXT[r.data.error] || null;
  }

  // o: {$, win, api(method, path, body, opts), errorText(r), onActive()}.
  // `onActive` runs once per token, when its activation answered: from then
  // on the page may make protected calls.
  function create(o) {
    var $ = o.$, api = o.api, win = o.win;
    var token = null; // in memory, and in storage unless memoryOnly
    var activation = null; // this load's, for the token in `token`
    var pairingHash = null; // stable across activations; never use the bearer as a storage key
    var session = 0; // bumps on every token taken up or dropped, so stale loops stop
    // No Web Lock or no usable storage: the page pairs in memory only.
    var memoryOnly = false;
    var saveFailed = false; // storage threw on the write after a claim
    var started = false; // holds the Web Lock, or runs in memory-only mode

    // ---- Storage: every access guarded; a throw means memory only ----------

    function storage(fn) {
      if (memoryOnly) return null;
      try { return fn(win.localStorage); } catch (e) { memoryOnly = true; return null; }
    }
    function readStored() { return storage(function (s) { return s.getItem(STORAGE_KEY); }); }
    function writeStored(t) {
      return storage(function (s) { s.setItem(STORAGE_KEY, t); return true; }) === true;
    }
    // Removes the stored token only while it is still the one refused: a
    // newer page of this browser may have stored its own since.
    function forgetStored(t) {
      storage(function (s) { if (s.getItem(STORAGE_KEY) === t) s.removeItem(STORAGE_KEY); });
    }

    // ---- The Web Lock ------------------------------------------------------

    // Everything the page does happens inside the lock's callback, which
    // never returns, so the lock passes only when this document is gone.
    function boot() {
      var locks = win.navigator && win.navigator.locks;
      if (!locks || typeof locks.request !== "function") return memoryStart();
      var granted = false;
      var waiting = setTimeout(function () { if (!granted) bootStatus(TEXT.OTHER_TAB, false); }, OTHER_TAB_AFTER_MS);
      function holding() {
        granted = true;
        clearTimeout(waiting);
        $("boot").hidden = true;
        begin();
        return new Promise(function () {});
      }
      function refused() {
        if (granted) return;
        granted = true;
        clearTimeout(waiting);
        memoryStart();
      }
      var request;
      try { request = locks.request(LOCK_NAME, holding); } catch (e) { return refused(); }
      if (request && typeof request.then === "function") request.then(null, refused);
    }

    function memoryStart() {
      memoryOnly = true;
      $("boot").hidden = true;
      begin();
    }

    // A stored token skips pairing.
    function begin() {
      started = true;
      var stored = readStored();
      if (!stored) return startPairing();
      token = stored;
      startActivation(++session);
    }

    // ---- The boot panel: waiting for the lock, activating ------------------

    function bootStatus(text, reload) {
      $("pairing").hidden = true;
      $("desk").hidden = true;
      $("boot").hidden = false;
      $("boot-status").textContent = text;
      $("boot-reload").hidden = !reload;
    }

    // ---- Pairing -----------------------------------------------------------

    function startPairing(reason, failures) {
      var mySession = ++session;
      $("boot").hidden = true;
      $("pairing").hidden = false;
      $("desk").hidden = true;
      $("banner-memory").hidden = true;
      $("pair-memory").textContent = memoryOnly ? TEXT.MEMORY_ONLY : "";
      $("pair-memory").hidden = !memoryOnly;
      $("pair-new").hidden = true;
      $("pair-code").textContent = "...";
      $("pair-code-inline").textContent = "<code>";
      $("pair-status").textContent = reason || "Requesting a code...";
      var secretBytes = new Uint8Array(32);
      crypto.getRandomValues(secretBytes);
      var secret = toHex(secretBytes);
      function again(n) { startPairing(undefined, n); }
      sha256Hex(secret).then(function (secretHash) {
        return api("POST", "/desk/pair/start", { secret_hash: secretHash }, { auth: false });
      }).then(function (r) {
        if (mySession !== session) return;
        if (r.status === 503 && r.data && r.data.error === "token store unreadable") {
          // The operator may fix the store and restart the hub: keep asking.
          retry(mySession, TEXT.STORE_UNREADABLE, failures || 0, again);
          return;
        }
        if (r.status !== 200 || !r.data || !r.data.code) {
          pairProblem(storeText(r) || o.errorText(r));
          return;
        }
        $("pair-code").textContent = r.data.code;
        $("pair-code-inline").textContent = r.data.code;
        $("pair-status").textContent = "Waiting for confirmation on the Pi.";
        var deadline = Date.now() + (r.data.expires_in || 300) * 1000;
        pollClaim(mySession, r.data.pair_id, secret, deadline);
      }).catch(function () {
        // A stopped hub is part of the same repair (a restart), so it keeps the backoff.
        if (mySession === session) retry(mySession, TEXT.UNREACHABLE, failures || 0, again);
      });
    }

    function pairProblem(message) {
      $("pair-status").textContent = message;
      $("pair-new").hidden = false;
    }

    // A 503 from the token store is "not confirmed" too: the same claim is
    // polled again until the code's own deadline.
    function pollClaim(mySession, pairId, secret, deadline) {
      setTimeout(function () {
        if (mySession !== session) return;
        // 5 s past the code's own expiry: this clock and the hub's differ a
        // little, and a confirmation just before expiry must still be claimable.
        if (Date.now() > deadline + 5000) { pairProblem("The code expired."); return; }
        var claim = { pair_id: pairId, secret: secret, build: pageBuild() };
        api("POST", "/desk/pair/claim", claim, { auth: false }).then(function (r) {
          if (mySession !== session) return;
          if (r.status === 200 && r.data && r.data.token) {
            claimed(mySession, r.data.token);
          } else if (r.status === 409 && r.data && r.data.error === "not confirmed") {
            pollClaim(mySession, pairId, secret, deadline);
          } else if (storeText(r)) {
            $("pair-status").textContent = storeText(r);
            pollClaim(mySession, pairId, secret, deadline);
          } else {
            pairProblem("The code expired or was refused (" + o.errorText(r) + ").");
          }
        }).catch(function () {
          if (mySession === session) pollClaim(mySession, pairId, secret, deadline);
        });
      }, CLAIM_EVERY_MS);
    }

    // A write that throws keeps the token in memory: the page goes on with
    // it, claims nothing again, and says on the desk that a reload pairs again.
    function claimed(mySession, claimedToken) {
      token = claimedToken;
      activation = null;
      if (!memoryOnly && !writeStored(token)) saveFailed = true;
      startActivation(mySession);
    }

    // ---- Activation --------------------------------------------------------

    // A 401 on the first activation request needs the scope to clear this
    // pairing's stored command records before dropping the token.
    async function startActivation(mySession) {
      bootStatus(TEXT.CONNECTING, false);
      var hash = null;
      try { hash = await sha256Hex(token); } catch (e) { /* Activate without a scope. */ }
      if (mySession !== session) return;
      pairingHash = hash;
      activate(mySession, 1);
    }

    // Reads where the token stands, then activates with that `prior`. Only
    // these two calls carry the bare token (credential below).
    function activate(mySession, tries, failures) {
      bootStatus(TEXT.CONNECTING, false);
      var bare = { bare: true };
      api("POST", "/desk/api/activation", {}, bare).then(function (r) {
        if (mySession !== session) return null;
        if (r.status !== 200 || !r.data || typeof r.data.prior !== "string") return r;
        return api("POST", "/desk/api/activate", { build: pageBuild(), prior: r.data.prior }, bare);
      }).then(function (r) {
        if (!r || mySession !== session) return;
        if (r.status === 200 && r.data && typeof r.data.activation === "string") return activated(r.data.activation);
        refused(mySession, r, tries, failures || 0);
      }, function () {
        if (mySession === session) retry(mySession, TEXT.UNREACHABLE, failures || 0);
      });
    }

    // A 401 needs nothing here: its status line already dropped the token
    // (app.js, statusArrived), which ended this session.
    function refused(mySession, r, tries, failures) {
      if (r.status === 401) return;
      if (r.status === 403) return bootStatus(TEXT.OUT_OF_DATE, true);
      if (r.status === 409) {
        if (tries < ACTIVATE_TRIES) return activate(mySession, tries + 1, failures);
        return bootStatus(o.errorText(r), true);
      }
      retry(mySession, storeText(r) || "The hub answered " + o.errorText(r) + "; retrying.", failures);
    }

    // `again(failures)` defaults to activating this session's token again.
    function retry(mySession, text, failures, again) {
      bootStatus(text, false);
      setTimeout(function () {
        if (mySession !== session) return;
        if (again) again(failures + 1); else activate(mySession, 1, failures + 1);
      }, Math.min(10000, 500 * Math.pow(2, failures + 1)));
    }

    function activated(id) {
      activation = id;
      $("boot").hidden = true;
      $("pairing").hidden = true;
      $("banner-memory").textContent = saveFailed ? TEXT.MEMORY_ONLY : "";
      $("banner-memory").hidden = !saveFailed;
      // As `desk status` prints it: the first 8 hex of the token's SHA-256.
      var pairingId = pairingHash && pairingHash.slice(0, 8);
      $("pairing-id").textContent = pairingId ? "This tablet's pairing: " + pairingId + ". To end it, on the Pi run: " + REVOKE_COMMAND + pairingId : "";
      o.onActive();
    }

    return {
      boot: boot,
      startPairing: startPairing,
      session: function () { return session; },
      // False while the page waits for another tab's lock: it must stay inert.
      started: function () { return started; },
      // Paired and activated: protected calls may be made.
      active: function () { return !!(token && activation); },
      // Storage is shared only while we hold the Web Lock and this token is
      // still persisted. Memory-only pages never touch another pairing's ops.
      persistedPairing: function () { return pairingHash && token && readStored() === token ? pairingHash : null; },
      // What a call sends as its bearer: the bare token only for the two
      // activation calls, `<token>.<activation>` for every other, nothing
      // before the activation answered.
      credential: function (opts) {
        if (!token) return null;
        if (opts.bare) return token;
        return activation ? token + "." + activation : null;
      },
      // Whether `sent`, the credential a call carried, is this token's: a 401
      // drops only the token it refused.
      carries: function (sent) { return !!token && (sent === token || (!!activation && sent === token + "." + activation)); },
      // The store message for a 503 on a protected call, or null.
      storeText: storeText,
      // A 401 refused the token: it goes from memory and, if still the one
      // kept, from storage; every loop and answer of its session stops.
      drop: function () {
        if (token) forgetStored(token);
        token = null;
        activation = null;
        pairingHash = null;
        session++;
        $("pairing-id").textContent = "";
      },
      TEXT: TEXT
    };
  }

  window.DeskPageSession = { create: create, TEXT: TEXT };
})();
