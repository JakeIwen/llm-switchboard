// The tablet page's pairing: the token, the session counter that stops an
// earlier pairing's loops and drops its answers, and the pairing screen's
// code and claim poll. Same rules as app.js: no build step, text only
// through textContent. app.js asks it for the token per call (hub_api.js).
(function () {
  "use strict";

  var CLAIM_EVERY_MS = 2000;

  function toHex(bytes) {
    return Array.prototype.map.call(new Uint8Array(bytes), function (b) {
      return ("0" + b.toString(16)).slice(-2);
    }).join("");
  }

  // The hub refuses a claim from a page of another build (a tab from before an install).
  function pageBuild() {
    var meta = document.querySelector('meta[name="desk-build"]');
    return meta ? meta.getAttribute("content") : "";
  }

  // o: {$, api(method, path, body, opts), errorText(r), onPaired()}.
  // `onPaired` runs once a claim brought a token, the pairing screen hidden.
  function create(o) {
    var $ = o.$, api = o.api;
    var token = null; // never stored anywhere else
    var session = 0; // bumps on every (re)pairing so stale loops stop

    function startPairing(reason) {
      var mySession = ++session;
      $("pairing").hidden = false;
      $("desk").hidden = true;
      $("pair-new").hidden = true;
      $("pair-code").textContent = "...";
      $("pair-code-inline").textContent = "<code>";
      $("pair-status").textContent = reason || "Requesting a code...";
      var secretBytes = new Uint8Array(32);
      crypto.getRandomValues(secretBytes);
      var secret = toHex(secretBytes);
      var enc = new TextEncoder().encode(secret);
      crypto.subtle.digest("SHA-256", enc).then(function (digest) {
        return api("POST", "/desk/pair/start", { secret_hash: toHex(digest) }, { auth: false });
      }).then(function (r) {
        if (mySession !== session) return;
        if (r.status !== 200 || !r.data || !r.data.code) {
          pairProblem(o.errorText(r));
          return;
        }
        $("pair-code").textContent = r.data.code;
        $("pair-code-inline").textContent = r.data.code;
        $("pair-status").textContent = "Waiting for confirmation on the Pi.";
        var deadline = Date.now() + (r.data.expires_in || 300) * 1000;
        pollClaim(mySession, r.data.pair_id, secret, deadline);
      }).catch(function () {
        if (mySession === session) pairProblem("Cannot reach the hub.");
      });
    }

    function pairProblem(message) {
      $("pair-status").textContent = message;
      $("pair-new").hidden = false;
    }

    function pollClaim(mySession, pairId, secret, deadline) {
      setTimeout(function () {
        if (mySession !== session) return;
        if (Date.now() > deadline + 5000) { pairProblem("The code expired."); return; }
        var claim = { pair_id: pairId, secret: secret, build: pageBuild() };
        api("POST", "/desk/pair/claim", claim, { auth: false }).then(function (r) {
          if (mySession !== session) return;
          if (r.status === 200 && r.data && r.data.token) {
            token = r.data.token;
            $("pairing").hidden = true;
            o.onPaired();
          } else if (r.status === 409 && r.data && r.data.error === "not confirmed") {
            pollClaim(mySession, pairId, secret, deadline);
          } else {
            pairProblem("The code expired or was refused (" + o.errorText(r) + ").");
          }
        }).catch(function () {
          if (mySession === session) pollClaim(mySession, pairId, secret, deadline);
        });
      }, CLAIM_EVERY_MS);
    }

    return {
      token: function () { return token; },
      session: function () { return session; },
      startPairing: startPairing,
      // The token is dropped: every loop and answer of its pairing stops.
      forget: function () { token = null; session++; }
    };
  }

  window.DeskPageSession = { create: create };
})();
