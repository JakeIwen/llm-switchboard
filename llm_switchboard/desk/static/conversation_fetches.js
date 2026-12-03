// The fetches a conversation has in flight, at most one of each kind, for
// the controller (conversation.js): each gets its own id when it begins, and
// its answer is used only while that id is still the current one of its
// kind, so the answer of an abandoned fetch is seen and dropped. After an
// end, two abandoned fetches may still be heard (`late`): the one whose
// status line ended the conversation, and the send POST the end left open.
// Each fetch keeps its own deadline, whatever becomes of the conversation,
// as an absolute time: an answer that came after it finds it applied, and
// every answer enters the controller in the order heard() gives it
// (conversation_timers.js).
// No I/O of its own, so node can load it; the controller's tests in
// tests/js/ drive it.
(function (root) {
  "use strict";

  var L = root.DeskConversationLogic || require("./conversation_logic.js");
  var LIMITS = L.LIMITS;

  // The fetches a conversation can have in flight, one of each at most.
  var FETCH = Object.freeze({
    SNAPSHOT: "snapshot", WAKE: "wake", GRANT: "grant", BEAT: "beat", TICKET: "ticket", SEND: "send"
  });

  // Each fetch's own limit, which it keeps whatever becomes of the
  // conversation (deadline below), and whether the conversation aborts it
  // when it gives up on it: never the grant request (conversation.js,
  // abandonGrant).
  var SPEC = {};
  SPEC[FETCH.SNAPSHOT] = { abort: true, ms: LIMITS.STEP_MS };
  SPEC[FETCH.WAKE] = { abort: false };
  SPEC[FETCH.GRANT] = { abort: false, ms: LIMITS.STEP_MS };
  SPEC[FETCH.BEAT] = { abort: true, ms: LIMITS.BEAT_ABORT_MS };
  SPEC[FETCH.TICKET] = { abort: true, ms: LIMITS.STEP_MS };
  SPEC[FETCH.SEND] = { abort: true, ms: LIMITS.SEND_DEADLINE_MS };

  // `nextId` is the controller's one id counter; `AbortCtl` the page's
  // AbortController, or null where there is none; `clock` the
  // conversation's timers (conversation_timers.js); `bodyLost()` the
  // controller's entry for a 200 whose body never arrived.
  function create(nextId, AbortCtl, clock, bodyLost) {
    var current = {};        // kind -> the fetch in flight
    var live = {};           // id -> every fetch whose answer hasn't settled yet
    var late = { cause: null, send: null };

    // spec: {abort, ms, onDeadline, bound}. `abort`: the conversation aborts
    // it when it gives up on it. `ms`: a hub call's own limit, kept whatever
    // becomes of the conversation (deadline below); the wake lock has none.
    // `bound`: the controller's timer that limits the same step, if any
    // (its clock handle), applied with the deadline to a late answer (lapse).
    function begin(kind, spec) {
      var f = { id: nextId(), ctl: AbortCtl ? new AbortCtl() : null, abortable: !!spec.abort, failed: false,
        expired: false, lapsed: false, cutLate: false, timer: null, bound: spec.bound || null,
        onDeadline: spec.onDeadline || null };
      current[kind] = f;
      if (spec.ms) {
        f.timer = clock.setTimeout(function (late) { deadline(f, late); }, spec.ms);
        live[f.id] = f;
      }
      return f.id;
    }

    // Issues fetch `kind`: `call(opts)` makes its api call, and returns its
    // id. Its answer goes to `on.answer(r)`, or `on.none()` when no response
    // came, once the call's own limits that had passed by then are applied
    // (lapse), and through heard(): it silences when the call's limit had
    // passed before it, or `on.fails(r)`, the call's own success check,
    // holds; no answer at all silences. The deadline is disarmed once the
    // answer settles, body read and all.
    function run(kind, spec, call, on) {
      var id = begin(kind, spec);
      var f = live[id];
      call(opts(kind)).then(function (r) {
        lapse(f);
        done(f);
        var got = f.cutLate && r.data !== null && r.data !== undefined ? cutOff(r) : r;
        clock.heard(f.lapsed || on.fails(got), function () { on.answer(got); });
      }, function () {
        lapse(f);
        done(f);
        clock.heard(true, on.none);
      });
      return id;
    }

    // An answer to fetch `f` that came after its own limits: they apply
    // now, as their timers would have before it, and no other overdue timer
    // runs (conversation_timers.js, lapse).
    function lapse(f) {
      if (f.timer !== null) clock.lapse(f.bound !== null ? [f.bound, f.timer] : [f.timer]);
    }

    // The status line of call `id` arrived: its own limits, when they had
    // passed before it, apply first, so its body is treated as cut off.
    function statusArrived(id) {
      if (live[id]) lapse(live[id]);
    }

    // A body that arrived after its deadline, which was applied only once it
    // had (lapse, or another event's catchUp): what the abort at the
    // deadline would have left, the status with no body, and for a 200 a
    // lost body (bodyLost). A body the read had already lost was reported
    // where it was lost. One that arrives after an abort made on time was
    // read before that abort landed, and is the answer it is.
    function cutOff(r) {
      if (r.status === 200) bodyLost();
      return { status: r.status, data: null };
    }

    function done(f) {
      delete live[f.id];
      if (f.timer !== null) clock.clearTimeout(f.timer);
      f.timer = null;
    }

    // A call's own limit: its body may settle what it would until then, and
    // at it the fetch is aborted, current, abandoned or left open by an end
    // alike, so no read outlives it. A grant request is the one exception
    // until its status line shows it failed: an abort can't prove the hub
    // won't still grant it (conversation.js, abandonGrant).
    function deadline(f, late) {
      f.timer = null;
      f.expired = true;
      f.lapsed = !!late;
      if (f.onDeadline) f.onDeadline();
      if (!(f.abortable || f.failed)) return;
      f.cutLate = !!late;
      if (f.ctl) f.ctl.abort();
    }

    // Fetch `id` was answered with a status other than 200: the hub took no
    // action it could still take, so its read ends at its deadline, or now
    // when that has passed.
    function failed(id) {
      var f = live[id];
      if (!f) return;
      f.failed = true;
      if (f.expired && f.ctl) f.ctl.abort();
    }

    // The options the fetch's api call takes: its abort signal, if any, and
    // its id as `call`, which the page's api reports with each status line.
    function opts(kind) {
      var f = current[kind];
      if (!f) return {};
      return f.ctl ? { signal: f.ctl.signal, call: f.id } : { call: f.id };
    }

    function isCurrent(kind, id) { return !!current[kind] && current[kind].id === id; }

    // The kind of the current fetch with this id, or null.
    function kindOf(id) {
      var kinds = Object.keys(current).filter(function (kind) { return current[kind].id === id; });
      return kinds.length ? kinds[0] : null;
    }

    // True once for the current fetch of that kind; its answer is then used.
    function settle(kind, id) {
      if (!isCurrent(kind, id)) return false;
      delete current[kind];
      return true;
    }

    // Forgets the current fetch of a kind (its answer will be dropped), then
    // aborts it, unless its status line has already ended the conversation:
    // that one's body may still say why until its own deadline.
    function abandon(kind, abort) {
      var f = current[kind];
      if (!f) return false;
      delete current[kind];
      if (abort && f.ctl && f.id !== late.cause) f.ctl.abort();
      return true;
    }

    // Which late answer fetch `id` is, {cause, send}, true once for each role.
    function takeLate(id) {
      var role = { cause: id !== null && late.cause === id, send: id !== null && late.send === id };
      if (role.cause) late.cause = null;
      if (role.send) late.send = null;
      return role;
    }

    return {
      begin: begin, run: run, statusArrived: statusArrived, failed: failed, isCurrent: isCurrent, kindOf: kindOf,
      settle: settle, abandon: abandon, takeLate: takeLate,
      get: function (kind) { return current[kind] || null; },
      kinds: function () { return Object.keys(current); },
      // The fetch whose status line is ending the conversation; the send POST an end left open.
      lateCause: function (id) { late.cause = id; },
      lateSend: function (id) { late.send = id; },
      isLateSend: function (id) { return id !== null && id !== undefined && late.send === id; },
      // The send POST, current or left open by an end (a 412's own call: page_retire.js).
      isSend: function (id) { return id !== null && id !== undefined && (kindOf(id) === FETCH.SEND || late.send === id); },
      // A new start: no earlier conversation's answer settles anything.
      forgetLate: function () { late.cause = null; late.send = null; }
    };
  }

  var api = { create: create, FETCH: FETCH, SPEC: SPEC };
  root.DeskConversationFetches = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
