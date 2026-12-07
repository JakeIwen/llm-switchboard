// A 412 retires the page: the hub restarted, or a newer load of this
// browser activated, so this load's credential will never work again. The
// one-way `retired` flag is set first; with it, hub_api.js sends nothing and
// drops every late answer, and the page's loops and steps return at once.
// Whether to reload by itself is decided once, before the flag is set and
// before anything is silenced: every part of the page that can send or
// acknowledge (the tap compose, the conversation controller, the startup
// view, the terminal commands) answers for itself whether it holds an
// outcome the hub has not settled on this screen, and the last snapshot adds
// any request it listed
// as outstanding. Nothing unresolved: one reload, which activates afresh.
// Otherwise the screen stays as it was, with the warning and Reload.
// No DOM of its own, so node can load it.
(function (root) {
  "use strict";

  var V = root.DeskConversationVocabulary || require("./conversation_vocabulary.js");
  var OUTSTANDING = [V.REQUEST_STATE.PENDING, V.REQUEST_STATE.HANDED_OFF];

  var WARNING = "The desk restarted or this page was replaced while something was in progress. " +
    "Check the session before sending or acknowledging again.";

  // `answers`: each sender's own unresolved(); `snapshot`: the last one the
  // page applied, or null.
  function unresolved(answers, snapshot) {
    if (answers.some(Boolean)) return true;
    var requests = snapshot && Array.isArray(snapshot.requests) ? snapshot.requests : [];
    return requests.some(function (rq) { return OUTSTANDING.indexOf(rq.state) !== -1; });
  }

  // o: {senders: [function (opts) -> bool], snapshot(), silence(),
  // warn(text), reload()}. Each sender is asked about everything but the
  // call `opts` the 412 answered: only that 412 proves its own call had no
  // effect.
  function create(o) {
    var retired = false;

    function retire(opts) {
      if (retired) return;
      var busy = unresolved(o.senders.map(function (sender) { return sender(opts); }), o.snapshot());
      retired = true;
      o.silence();
      if (busy) o.warn(WARNING);
      else o.reload();
    }

    return { retire: retire, retired: function () { return retired; } };
  }

  var api = { create: create, unresolved: unresolved, WARNING: WARNING };
  root.DeskPageRetire = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
