// The grant request a conversation gave up on, for the controller
// (conversation.js). No DOM of its own; the controller's tests in tests/js/
// drive it.
//
// The grant request is left open when the conversation gives up on it,
// and never aborted: once the hub has read a request it runs it to
// completion, behind the state lock if need be, and grants whatever free
// target it names. Neither an abort nor a page-side timer proves it won't
// still do so, so Start waits until one of two things does: its response
// arrives (and a grant in it is released), or a poll shows a new hub
// epoch (the request named the old one, and its connection died with
// that hub process). A request that fails with no response, before or
// after the page gave up on it, leaves Start refused until the epoch
// changes or the page is reloaded.
(function (root) {
  "use strict";

  // o: {fetches, kind (the grant's FETCH kind), release(grant) -> Promise,
  // changed()}: the controller's fetches, its release call and its notify.
  function create(o) {
    // {id, epoch}: an abandoned grant request, or the release of the grant
    // it brought. Start waits for it, so it can't reach the hub after a
    // newer acquisition and replace that grant (the hub keeps the latest).
    var held = null;

    // Gives up on the grant request in flight, if any, named for `epoch`.
    function abandon(epoch) {
      var f = o.fetches.get(o.kind);
      if (!f) return false;
      o.fetches.abandon(o.kind, false);
      held = { id: f.id, epoch: epoch };
      return true;
    }

    // An abandoned grant request answered: a grant it brought is released
    // at once, and Start waits for that release to settle.
    function answered(id, got) {
      if (!got) return forget(id);
      o.release(got).then(function () { forget(id); });
    }

    function forget(id) {
      if (!held || held.id !== id) return;
      held = null;
      o.changed();
    }

    // A poll showed hub epoch `epoch`.
    function epochSeen(epoch) {
      if (held && epoch !== held.epoch) forget(held.id);
    }

    return { abandon: abandon, answered: answered, forget: forget, epochSeen: epochSeen,
      waiting: function () { return !!held; } };
  }

  var api = { create: create };
  root.DeskConversationStraggler = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
