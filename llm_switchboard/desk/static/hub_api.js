// The tablet page's one way to reach the hub: app.js builds its `api` here,
// and every call the page makes, the tap flow's, the conversation
// controller's and the startup view's, goes through it. No DOM of its own;
// the credential stays in page_session.js, read per call through `credential()`.
(function (root) {
  "use strict";

  function NetworkError(message) { this.message = message; }

  // o: {credential(opts), session(), onStatus(status, opts, session, sent),
  // onBodyLost(opts, session), retired()}. `credential(opts)` is the bearer a
  // call sends (opts.auth false: none), or null when there is none yet.
  // Once `retired()` (page_retire.js), a call sends nothing and a late
  // answer, its status line, body or failure, never settles: it is dropped.
  // A call other than a GET whose own status line retired the page (a 412)
  // still answers its caller, at once with that status and the hub's one
  // 412 refusal (DeskLogic.STALE_PAGE), unread: the status line alone proves
  // the call was not accepted, so no deadline of the caller's may pass
  // while a body is awaited. A read learns nothing
  // from it. `onStatus` hears each call's status line the
  // moment it arrives, before and whatever becomes of the body, with the
  // call's own opts, the session() it started in and the credential it
  // sent. A protected call with no credential is never sent: it rejects
  // with NetworkError at once, as no answer came. `onBodyLost` hears a
  // 200 whose body read failed (nothing usable was received, whether the
  // connection broke or the page aborted the read), before the caller does:
  // that 200 did not establish its call's success.
  //
  // api(method, path, body, opts) resolves {status, data} and rejects with
  // NetworkError when no response came. The status line is the hub's answer
  // even if the body never arrives: a body that can't be read or parsed
  // resolves with data null (answered, body unavailable), never as no answer.
  // A body that was received but is empty or not JSON is the caller's to judge.
  function never() { return new Promise(function () {}); }

  function create(o) {
    return function api(method, path, body, opts) {
      opts = opts || {};
      if (o.retired()) return never();
      var headers = {};
      var credential = opts.auth === false ? null : o.credential(opts);
      if (opts.auth !== false && !credential) return Promise.reject(new NetworkError("no credential"));
      if (credential) headers.Authorization = "Bearer " + credential;
      if (body !== undefined) headers["Content-Type"] = "application/json";
      var init = { method: method, headers: headers, cache: "no-store", credentials: "omit" };
      if (body !== undefined) init.body = JSON.stringify(body);
      if (opts.signal) init.signal = opts.signal;
      var started = o.session();
      return fetch(path, init).then(function (res) {
        if (o.retired()) return never();
        o.onStatus(res.status, opts, started, credential);
        if (o.retired()) return method !== "GET" ? { status: res.status, data: { error: root.DeskLogic.STALE_PAGE } } : never();
        return res.text().then(function (raw) {
          try { return raw ? JSON.parse(raw) : null; } catch (e) { return null; }
        }, function () {
          if (res.status === 200 && !o.retired()) o.onBodyLost(opts, started);
          return null;
        }).then(function (data) {
          if (o.retired()) return never();
          return { status: res.status, data: data };
        });
      }, function () {
        if (o.retired()) return never();
        throw new NetworkError("network");
      });
    };
  }

  root.DeskHubApi = { create: create, NetworkError: NetworkError };
})(typeof window !== "undefined" ? window : globalThis);
