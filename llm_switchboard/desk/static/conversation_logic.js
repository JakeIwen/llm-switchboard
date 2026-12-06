// Conversation mode's pure state machine (docs/voice-desk.md, "Conversation
// mode"): reduce(c, event) -> {c, fx}. No DOM, clock or I/O: every event
// carries `now` (a monotonic ms clock) and `quietAt` (when this page's most
// recent utterance ended, errored or was cancelled), and every effect is a
// plain object that the controller (conversation.js) carries out. The
// controller gives each recognizer, utterance, timer and fetch its own id and
// passes on only callbacks from the current one; this reducer then checks
// that the phase allows what the event would do. Tested through `reduce` by
// tests/js/conversation_logic.test.js (run by tests/test_desk_conversation_js.py).
(function (root) {
  "use strict";

  var Rule = root.DeskTextRule || require("./text_rule.js");

  var V = root.DeskConversationVocabulary || require("./conversation_vocabulary.js");
  var PHASE = V.PHASE, CONFIRM = V.CONFIRM, REQUEST_STATE = V.REQUEST_STATE, REGISTRATION = V.REGISTRATION;
  var LIMITS = V.LIMITS, GRANT_ID = V.GRANT_ID, SPEECH_DEADLINE_FACTOR = V.SPEECH_DEADLINE_FACTOR;
  var TIMER = V.TIMER, SAY = V.SAY, FX = V.FX, EV = V.EV, COMMAND = V.COMMAND, CUE = V.CUE;
  var REASON = V.REASON, BLOCKER = V.BLOCKER, withDetail = V.withDetail;

  // Only an isolated phrase is a command; anything else is draft text.
  var PHRASES = Object.freeze({
    "send it": COMMAND.SEND, "scratch that": COMMAND.SCRATCH,
    "read it back": COMMAND.READBACK, "stop listening": COMMAND.STOP
  });

  // The ends the page decides by itself, the only ones its closing cue may
  // follow (the controller adds that the grant is held and fresh, the page
  // visible, the voice there and nothing cut off). Every other end is
  // silent, whatever brought it: what the hub answers, shows or fails to
  // answer can only stop this page speaking, never permit it, since another
  // page may own the sound slot by then. A reason added to REASON is silent
  // until it is added here.
  var SPOKEN_ENDS = Object.freeze([
    REASON.STOPPED, REASON.END_TAPPED, REASON.IDLE, REASON.TURN, REASON.REPLY_TIMEOUT,
    REASON.REC_FAILED, REASON.REC_HUNG, REASON.REC_LOOP
  ]);

  var OUTSTANDING = {};
  OUTSTANDING[REQUEST_STATE.PENDING] = true;
  OUTSTANDING[REQUEST_STATE.HANDED_OFF] = true;
  var USABLE = {};
  USABLE[REGISTRATION.REPLIED] = true;
  USABLE[REGISTRATION.REGISTERED] = true;
  // The POST's answer states that mean the hub took the request.
  var ACCEPTED = {};
  ACCEPTED[REQUEST_STATE.HANDED_OFF] = true;
  ACCEPTED[REQUEST_STATE.ANSWERED] = true;

  // What became of the send POST an end left unanswered, one of the two
  // facts an end's reason is built from (the other is its cause): OPEN
  // until the POST's status line, answer or deadline settles it, and final
  // once settled. NONE when no POST was out, or the cause itself says.
  var DELIVERY = Object.freeze({
    NONE: "none", OPEN: "open", UNKNOWN: "unknown", HANDED_OFF: "handed_off", NOT_SENT: "not_sent"
  });

  // What each delivery adds after the cause.
  var AFTER = {};
  AFTER[DELIVERY.NONE] = function () { return ""; };
  AFTER[DELIVERY.OPEN] = function () { return "; " + REASON.UNKNOWN; };
  AFTER[DELIVERY.UNKNOWN] = AFTER[DELIVERY.OPEN];
  AFTER[DELIVERY.HANDED_OFF] = function () { return "; " + REASON.HANDED_OFF; };
  AFTER[DELIVERY.NOT_SENT] = function (c) { return "; " + withDetail(REASON.NOT_SENT, c.deliveryDetail); };

  function initial() {
    return {
      phase: PHASE.OFF, dest: null, label: "", draft: "", frozenText: null,
      // Which start this is, counted per page: a forget() replaces the dest, not the conversation.
      serial: 0,
      // Request ids the start's snapshot held for the target (history), and
      // the ids this conversation's sends returned.
      history: {}, historyTaken: false, own: {},
      // Whether this turn's send POST was issued; while it is unresolved,
      // the request ids and lock owners seen on the target, judged when it settles.
      posted: false, evidence: null,
      current: null, seenCurrent: false, sentCueLive: false, pendingReply: null,
      // Which mic opening the pending guard timer is for: "turn" or "resume".
      guardFor: null,
      quickEnds: 0, listenAt: null, freshUntil: 0, snap: null,
      // The drafting deadlines as absolute times; their timers may fire late.
      turnAt: null, idleAt: null,
      reason: null,
      // After an end, the two facts its reason is built from: its cause, and
      // what became of a send POST it left unanswered (a DELIVERY, with the
      // hub's words for NOT_SENT). `deliveryWords`: a 401 settled NOT_SENT at
      // the send's status line, and that send's own body may still word it.
      cause: null, delivery: DELIVERY.NONE, deliveryDetail: null, deliveryWords: false,
      // After an end at a status line of the conversation's own call: the
      // conversation as it was then, which that call's answer is replayed on
      // to settle the cause.
      replay: null,
      // Kept across starts for a 412's decision (unresolved): the request
      // ids this page's voice sends handed off, each until a snapshot lists
      // it answered, and whether a send's delivery stayed open or unknown
      // when a start replaced it, which nothing settles.
      handedOff: {}, lostSend: false
    };
  }

  function active(c) { return c.phase !== PHASE.OFF && c.phase !== PHASE.ENDED; }
  function fresh(c, now) { return c.freshUntil > 0 && now <= c.freshUntil; }

  // The deadline after a beat started at `startedAt` succeeded at `now`: 0
  // when the old deadline had already passed, since nothing revives a grant
  // the page gave up on, and never earlier than the old one.
  function renew(freshUntil, startedAt, now) {
    if (!(freshUntil > 0 && now <= freshUntil)) return 0;
    return Math.max(freshUntil, startedAt + LIMITS.FRESH_MS);
  }

  function utf8Bytes(text) { return new TextEncoder().encode(text).length; }

  // "Send it." / " SEND IT " -> COMMAND.SEND; anything else -> null.
  function command(text) {
    var norm = String(text).toLowerCase().replace(/\p{P}/gu, "").replace(/\s+/g, " ").trim();
    return Object.prototype.hasOwnProperty.call(PHRASES, norm) ? PHRASES[norm] : null;
  }

  // Appends a final result word for word. A result that would take the
  // draft past the limit clears it all, so no prefix can be sent unnoticed.
  function appendDraft(draft, text) {
    var piece = String(text).trim();
    if (!piece) return { draft: draft, overflow: false };
    var next = draft ? draft + " " + piece : piece;
    if (utf8Bytes(next) > LIMITS.MAX_DRAFT_BYTES) return { draft: "", overflow: true };
    return { draft: next, overflow: false };
  }

  // The hub's text rule (text_rule.js mirrors text_rule.py) plus the voice
  // limit; null when sendable.
  function draftProblem(draft) {
    return Rule.checkText(draft) || (utf8Bytes(draft) > LIMITS.MAX_DRAFT_BYTES ? "too long for a voice send" : null);
  }

  // About 150 words a minute plus a second of start-up. The spike measured
  // about 190 words a minute, so twice this is roughly 2.5 times real speech.
  function estimateMs(text) {
    var words = String(text).trim().split(/\s+/).filter(Boolean).length;
    return 1000 + words * 400;
  }

  // A snapshot is the hub's answer, so its shape is not trusted: a targets
  // list or an entry that is no record shows no target, rather than
  // throwing past the check that would cut a closing cue.
  function findTarget(snap, id) {
    var targets = snap && Array.isArray(snap.targets) ? snap.targets : [];
    for (var i = 0; i < targets.length; i++) {
      var t = targets[i];
      if (t && typeof t === "object" && t.session_id === id) return t;
    }
    return null;
  }

  function isRecord(x) { return !!x && typeof x === "object"; }

  // The hub always sends its requests as a list of records. One the page
  // can't read hides what reached the target, so targetProblem treats it as
  // no usable target state instead of letting a reader throw on it.
  function requestsReadable(snap) {
    return !!snap && Array.isArray(snap.requests) && snap.requests.every(isRecord);
  }

  function requestsFor(snap, id) {
    return requestsReadable(snap) ? snap.requests.filter(function (rq) { return rq.session_id === id; }) : [];
  }

  // Ends that hold in every phase: the epoch, the switches and the target
  // (absent, at another generation, unenrolled or unregistered), as the
  // first REASON that holds for `dest` in snapshot `snap`, or null when it
  // is usable. The controller asks the same of every poll while the
  // closing cue plays.
  function targetProblem(dest, snap) {
    if (snap.epoch !== dest.epoch) return REASON.EPOCH;
    if (snap.sends_enabled !== true) return REASON.SENDS_OFF;
    if (snap.voice_confirm_enabled !== true) return REASON.VOICE_OFF;
    if (snap.lock_store_error) return REASON.LOCK_STORE;
    var t = findTarget(snap, dest.session_id);
    if (!t || t.generation !== dest.generation || t.enrolled !== true || !USABLE[t.registration]) return REASON.TARGET;
    if (t.blocked_by_session_id) return REASON.BUSY;
    if (!requestsReadable(snap)) return REASON.TARGET;
    return null;
  }

  // Checked at every mic opening and before a final result is used: the
  // grant fresh, the tablet's voice there (`ev.voice`, read by the
  // controller for every event), the target available, and the turn's
  // absolute deadlines not passed, whether or not their timers have run.
  function admissionProblem(c, ev) {
    if (!fresh(c, ev.now)) return REASON.HUB_LOST;
    if (!ev.voice) return REASON.NO_VOICE;
    var why = targetProblem(c.dest, c.snap);
    if (why) return why;
    if (c.turnAt !== null && ev.now >= c.turnAt) return REASON.TURN;
    if (c.idleAt !== null && ev.now >= c.idleAt) return REASON.IDLE;
    return null;
  }

  // Foreign activity: a request on the target that is neither history from
  // the start nor one of ours, in any state (a foreign turn can start and
  // finish between two polls), or a lock not tied to our current request.
  function foreignRequest(c, id) { return !c.history[id] && !c.own[id]; }
  function foreignLock(c, requestId) { return c.current === null || requestId !== c.current; }

  function foreign(c, snap) {
    var t = findTarget(snap, c.dest.session_id);
    if (t && t.lock && foreignLock(c, t.lock.request_id)) return true;
    return requestsFor(snap, c.dest.session_id).some(function (rq) { return foreignRequest(c, rq.request_id); });
  }

  // While the send POST is unresolved our own request can't be told from a
  // foreign one yet, so everything seen is kept, not only the last poll.
  function gather(c, snap) {
    var t = findTarget(snap, c.dest.session_id);
    if (t && t.lock) c.evidence.locks[t.lock.request_id] = true;
    requestsFor(snap, c.dest.session_id).forEach(function (rq) { c.evidence.requests[rq.request_id] = true; });
  }

  // Judged once the POST returned our request id.
  function evidenceForeign(c) {
    return Object.keys(c.evidence.locks).some(function (id) { return foreignLock(c, id); }) ||
      Object.keys(c.evidence.requests).some(function (id) { return foreignRequest(c, id); });
  }

  // The first BLOCKER that holds for `targetId` in snapshot `snap`, or null
  // when Start may be offered. `page` = {recognizer, voice, tapSending,
  // canStart, blocker}: the tablet's own facts, the controller's canStart()
  // and, optionally, its blocker() for the reason Start is refused.
  function startBlocker(snap, targetId, page) {
    if (!snap) return BLOCKER.NO_STATE;
    if (snap.sends_enabled !== true) return BLOCKER.SENDS_OFF;
    if (snap.voice_confirm_enabled !== true) return BLOCKER.VOICE_OFF;
    if (snap.lock_store_error) return BLOCKER.LOCK_STORE;
    return targetStartBlocker(snap, targetId) || deviceStartBlocker(page);
  }

  function targetStartBlocker(snap, targetId, target) {
    var t = target || findTarget(snap, targetId);
    if (!t || t.enrolled !== true || !USABLE[t.registration]) return BLOCKER.UNAVAILABLE;
    if (t.lock || t.blocked_by_session_id || requestsFor(snap, targetId).some(function (rq) { return (!target || rq.host === t.host) && OUTSTANDING[rq.state]; })) return BLOCKER.BUSY;
    return null;
  }

  function deviceStartBlocker(page) {
    if (!page.recognizer) return BLOCKER.NO_RECOGNIZER;
    if (!page.voice) return BLOCKER.NO_VOICE;
    if (page.tapSending) return BLOCKER.TAP_SEND;
    if (!page.canStart) return page.blocker || BLOCKER.NOT_QUIET;
    return null;
  }

  function timer(name, ms) { return { fx: FX.TIMER, name: name, ms: ms }; }
  function clearTimer(name) { return { fx: FX.CLEAR_TIMER, name: name }; }

  // The controller's END effect tears down every effect; the reducer only
  // forgets what the conversation held. `reason` is a REASON, shown with
  // its `detail` if any; the effect's `cue` is whether it is a SPOKEN_ENDS
  // reason, the only ends the controller may speak.
  // An end that abandons a send POST issued and never answered says so
  // after its cause, the prompt may have been delivered, until that POST's
  // own answer settles it (settleLate). `silent`: an end that may not be
  // spoken whatever its reason.
  function finish(c, fx, reason, detail, silent) {
    c.cause = withDetail(reason, detail);
    c.delivery = c.phase === PHASE.SENDING && c.posted && reason !== REASON.UNKNOWN ? DELIVERY.OPEN : DELIVERY.NONE;
    c.deliveryDetail = null;
    c.deliveryWords = false;
    compose(c);
    c.posted = false;
    c.phase = PHASE.ENDED;
    c.draft = "";
    c.frozenText = null;
    c.pendingReply = null;
    c.guardFor = null;
    fx.push({ fx: FX.END, reason: c.reason, cue: !silent && SPOKEN_ENDS.indexOf(reason) !== -1 });
  }

  // The reason shown: the cause, then what became of the send it left open.
  function compose(c) { c.reason = c.cause + AFTER[c.delivery](c); }

  // Settles what became of the open send, once: a delivery already settled
  // never changes.
  function settleDelivery(c, delivery, detail) {
    if (c.delivery !== DELIVERY.OPEN) return;
    c.delivery = delivery;
    c.deliveryDetail = detail || null;
    compose(c);
  }

  // Whether an ended conversation still listens for its send POST's answer.
  function awaitsSend(c) { return c.delivery === DELIVERY.OPEN || c.deliveryWords; }

  // Every mic opening: only while admissionProblem finds nothing, and never
  // sooner than the guard after this page's last sound. Until the guard has
  // passed the phase stays where it is (starting, reading, speaking, or
  // listening between recognizers).
  function toListening(c, ev, fx, newTurn) {
    var why = admissionProblem(c, ev);
    if (why) return finish(c, fx, why);
    var wait = ev.quietAt + LIMITS.GUARD_MS - ev.now;
    if (wait > 0) {
      c.guardFor = newTurn ? "turn" : "resume";
      fx.push(timer(TIMER.GUARD, wait));
      return;
    }
    c.guardFor = null;
    c.phase = PHASE.LISTENING;
    if (newTurn) {
      c.draft = "";
      c.quickEnds = 0;
      // The turn's deadline runs from its first mic opening; nothing resets it.
      c.turnAt = ev.now + LIMITS.TURN_MS;
      c.idleAt = ev.now + LIMITS.IDLE_MS;
      fx.push(timer(TIMER.TURN, LIMITS.TURN_MS), timer(TIMER.IDLE, LIMITS.IDLE_MS));
    }
    c.listenAt = ev.now;
    fx.push({ fx: FX.LISTEN }, timer(TIMER.WATCHDOG, LIMITS.WATCHDOG_MS));
  }

  function closeMic(fx) { fx.push({ fx: FX.STOP_LISTEN }, clearTimer(TIMER.WATCHDOG), { fx: FX.INTERIM, text: "" }); }

  // A cue or read-back inside a turn: the mic is closed while it plays.
  function speakInTurn(c, fx, text, kind) {
    c.phase = PHASE.READING;
    closeMic(fx);
    fx.push({ fx: FX.SAY, text: text, kind: kind });
  }

  function speakReply(c, fx, reply) {
    c.phase = PHASE.SPEAKING;
    c.pendingReply = null;
    var text = typeof reply.spoken === "string" && reply.spoken.trim() ? reply.spoken : CUE.NO_SPOKEN;
    fx.push(clearTimer(TIMER.ACK), clearTimer(TIMER.REPLY), { fx: FX.SAY, text: text, kind: SAY.REPLY, requestId: c.current });
  }

  // Waiting follows the exact request id the POST returned.
  function follow(c, fx, snap) {
    var rq = requestsFor(snap, c.dest.session_id).filter(function (x) { return x.request_id === c.current; })[0];
    if (!rq) {
      // Absent before it was ever seen: the snapshot may predate the ack.
      if (c.seenCurrent) finish(c, fx, REASON.NO_REPLY);
      return;
    }
    if (!c.seenCurrent) { c.seenCurrent = true; fx.push(clearTimer(TIMER.ACK)); }
    if (OUTSTANDING[rq.state]) return;
    if (rq.state === REQUEST_STATE.ANSWERED && rq.reply) {
      if (!c.sentCueLive) return speakReply(c, fx, rq.reply);
      // Spoken once the "sent" cue's own end comes; the reply wait is over.
      c.pendingReply = rq.reply;
      fx.push(clearTimer(TIMER.REPLY));
      return;
    }
    finish(c, fx, rq.state === REQUEST_STATE.UNKNOWN ? REASON.UNKNOWN : REASON.NO_REPLY);
  }

  // The reply to the current request in the latest snapshot the conversation
  // took, or null. The overlay shows its full text, which matters most when
  // only "No spoken summary." was heard.
  function currentReply(c) {
    if (!c.current || !c.snap) return null;
    var rq = requestsFor(c.snap, c.dest.session_id).filter(function (x) { return x.request_id === c.current; })[0];
    return rq && rq.reply ? rq.reply : null;
  }

  // The token is gone: what the conversation kept from the hub (the
  // snapshot, and with it the reply; the request ids; the draft; the
  // session's label, also in its frozen dest) goes with it. The phase, the
  // end reason and what a 412's decision counts stay.
  function forget(c) {
    var next = copy(c);
    next.snap = null;
    next.current = null;
    next.pendingReply = null;
    next.draft = "";
    next.frozenText = null;
    next.history = {};
    next.own = {};
    next.evidence = null;
    next.label = "";
    next.replay = null;
    if (next.dest) next.dest = Object.freeze(Object.assign({}, next.dest, { label: "" }));
    return next;
  }

  function newer(c, snap) {
    return !c.snap || snap.epoch !== c.snap.epoch || snap.version >= c.snap.version;
  }

  // A hand-off's outcome is learned only when a snapshot lists its request
  // as answered; ids carry their hub's epoch, so any snapshot can. Listed
  // unknown, or no longer listed (aged out, another hub run), is no outcome.
  function settleHandoffs(c, snap) {
    if (!requestsReadable(snap)) return;
    snap.requests.forEach(function (rq) {
      if (c.handedOff[rq.request_id] && rq.state === REQUEST_STATE.ANSWERED) delete c.handedOff[rq.request_id];
    });
  }

  function onSnapshot(c, fx, ev) {
    var snap = ev.snapshot;
    settleHandoffs(c, snap);
    // An older snapshot answering late, or one from an earlier pairing, is
    // never state (a request "gone" from it may only not have existed yet),
    // but the target problem it shows ends the conversation, as it cuts a
    // closing cue: the hub's answers can only silence the page.
    if (ev.earlier || !newer(c, snap)) {
      var why = targetProblem(c.dest, snap);
      if (why) finish(c, fx, why);
      return;
    }
    c.snap = snap;
    recheck(c, fx);
  }

  function recheck(c, fx) {
    var why = targetProblem(c.dest, c.snap);
    if (why) return finish(c, fx, why);
    // Until the start's snapshot is taken there is no history to compare
    // with. Only while the POST itself is unresolved do the request and lock
    // checks wait, with what they saw kept; before it, the ticket fetch
    // included, foreign activity ends the conversation and nothing is posted.
    if (!c.historyTaken) return;
    if (c.phase === PHASE.SENDING && c.posted) return gather(c, c.snap);
    if (foreign(c, c.snap)) return finish(c, fx, REASON.FOREIGN);
    if (c.phase === PHASE.WAITING && !c.pendingReply) follow(c, fx, c.snap);
  }

  // The start's own snapshot: the target must be free, and what it already
  // holds for the target is history.
  function onStartSnapshot(c, fx, ev) {
    if (c.phase !== PHASE.STARTING || c.historyTaken) return;
    var snap = ev.snapshot;
    if (newer(c, snap)) c.snap = snap;
    var why = targetProblem(c.dest, snap);
    if (why) return finish(c, fx, why);
    var t = findTarget(snap, c.dest.session_id);
    var mine = requestsFor(snap, c.dest.session_id);
    if (t.lock || mine.some(function (rq) { return OUTSTANDING[rq.state]; })) return finish(c, fx, REASON.BUSY);
    mine.forEach(function (rq) { c.history[rq.request_id] = true; });
    c.historyTaken = true;
    // A newer poll already held may show a request the start's snapshot lacked.
    if (foreign(c, c.snap)) return finish(c, fx, REASON.BUSY);
    fx.push({ fx: FX.WAKE_LOCK });
  }

  function onWake(c, fx) {
    if (c.phase === PHASE.STARTING && c.historyTaken) fx.push({ fx: FX.GRANT });
  }

  // The last checks before the first mic opening, against the page as it is now.
  function onGrant(c, fx, ev) {
    if (c.phase !== PHASE.STARTING) return;
    c.freshUntil = ev.startedAt + LIMITS.FRESH_MS;
    if (!fresh(c, ev.now)) return finish(c, fx, REASON.HUB_LOST);
    fx.push(timer(TIMER.TICK, LIMITS.TICK_MS));
    var ctx = ev.ctx || {};
    if (ctx.selectedId !== c.dest.session_id) return finish(c, fx, REASON.RETARGET);
    if (!ctx.visible) return finish(c, fx, REASON.HIDDEN);
    if (!ev.voice) return finish(c, fx, REASON.NO_VOICE);
    var why = targetProblem(c.dest, c.snap);
    if (why) return finish(c, fx, why);
    if (foreign(c, c.snap)) return finish(c, fx, REASON.BUSY);
    toListening(c, ev, fx, true);
  }

  function onInput(c, fx, ev) {
    if (c.phase !== PHASE.LISTENING) return;
    if (ev.type === EV.RESULT && !ev.final) { fx.push({ fx: FX.INTERIM, text: String(ev.text || "") }); return; }
    var why = admissionProblem(c, ev);
    if (why) return finish(c, fx, why);
    c.quickEnds = 0;
    c.idleAt = ev.now + LIMITS.IDLE_MS;
    fx.push({ fx: FX.INTERIM, text: "" }, timer(TIMER.IDLE, LIMITS.IDLE_MS));
    var cmd = ev.type === EV.COMMAND ? ev.command : command(ev.text);
    if (cmd === COMMAND.SEND) return onSendCommand(c, fx);
    if (cmd === COMMAND.SCRATCH) {
      c.draft = "";
      return speakInTurn(c, fx, CUE.CLEARED, SAY.CUE);
    }
    if (cmd === COMMAND.READBACK) {
      if (!c.draft) return speakInTurn(c, fx, CUE.EMPTY_DRAFT, SAY.CUE);
      return speakInTurn(c, fx, c.draft, SAY.READBACK);
    }
    if (cmd === COMMAND.STOP) return finish(c, fx, REASON.STOPPED);
    var next = appendDraft(c.draft, ev.text);
    c.draft = next.draft;
    if (next.overflow) speakInTurn(c, fx, CUE.OVERFLOW, SAY.CUE);
  }

  function onSendCommand(c, fx) {
    if (!c.draft) return speakInTurn(c, fx, CUE.NOTHING_TO_SEND, SAY.CUE);
    var problem = draftProblem(c.draft);
    if (problem) return speakInTurn(c, fx, CUE.CANT_SEND + ": " + problem + ".", SAY.CUE);
    // Out of `listening` in the same step, before any request.
    c.phase = PHASE.SENDING;
    c.frozenText = c.draft;
    c.posted = false;
    c.evidence = null;
    closeMic(fx);
    // The turn deadline is a drafting deadline; the reply wait is separate.
    c.turnAt = null;
    c.idleAt = null;
    fx.push(clearTimer(TIMER.IDLE), clearTimer(TIMER.TURN), { fx: FX.TICKET });
  }

  function onRecAudiostart(c, fx) {
    if (c.phase === PHASE.LISTENING) fx.push(clearTimer(TIMER.WATCHDOG));
  }

  // Recognition restarts on the recognizer's `end`: a silent session ends
  // with `nomatch` then `end` and no error.
  function onRecEnd(c, fx, ev) {
    if (c.phase !== PHASE.LISTENING) return;
    c.quickEnds = ev.now - c.listenAt < LIMITS.QUICK_END_MS ? c.quickEnds + 1 : 0;
    fx.push(clearTimer(TIMER.WATCHDOG), { fx: FX.INTERIM, text: "" });
    if (c.quickEnds >= LIMITS.QUICK_ENDS) return finish(c, fx, REASON.REC_LOOP);
    toListening(c, ev, fx, false);
  }

  // A no-speech error is not a failure: its `end` brings the restart.
  function onRecError(c, fx, ev) {
    if (c.phase !== PHASE.LISTENING || ev.error === "no-speech") return;
    finish(c, fx, REASON.REC_FAILED, ev.error);
  }

  function onRecStartFailed(c, fx) {
    if (c.phase === PHASE.LISTENING) finish(c, fx, REASON.REC_FAILED);
  }

  function onSendOk(c, fx, ev) {
    if (c.phase !== PHASE.SENDING) return;
    if (!ACCEPTED[ev.state] || typeof ev.request_id !== "string") return finish(c, fx, REASON.UNKNOWN);
    c.own[ev.request_id] = true;
    c.handedOff[ev.request_id] = true;
    c.current = ev.request_id;
    c.posted = false;
    if (c.evidence && evidenceForeign(c)) return finish(c, fx, REASON.FOREIGN);
    c.evidence = null;
    c.seenCurrent = false;
    c.draft = "";
    c.frozenText = null;
    c.phase = PHASE.WAITING;
    c.sentCueLive = true;
    fx.push({ fx: FX.SAY, text: CUE.SENT, kind: SAY.SENT },
      timer(TIMER.ACK, LIMITS.ACK_WAIT_MS), timer(TIMER.REPLY, LIMITS.REPLY_WAIT_MS));
    // The answer may already be in the latest snapshot (it can beat the POST).
    if (c.snap) { settleHandoffs(c, c.snap); recheck(c, fx); }
  }

  // Only the utterance each phase is waiting for moves it on.
  function onSayEnd(c, fx, ev) {
    if (ev.kind === SAY.SENT) {
      c.sentCueLive = false;
      if (c.phase === PHASE.WAITING && c.pendingReply) speakReply(c, fx, c.pendingReply);
      return;
    }
    if (c.phase === PHASE.READING && (ev.kind === SAY.CUE || ev.kind === SAY.READBACK)) toListening(c, ev, fx, false);
    else if (c.phase === PHASE.SPEAKING && ev.kind === SAY.REPLY) toListening(c, ev, fx, true);
  }

  var DRAFTING = {};
  DRAFTING[PHASE.LISTENING] = true;
  DRAFTING[PHASE.READING] = true;

  var TIMEOUTS = {};
  TIMEOUTS[TIMER.GUARD] = function (c, fx, ev) {
    if (c.guardFor) toListening(c, ev, fx, c.guardFor === "turn");
  };
  TIMEOUTS[TIMER.WATCHDOG] = function (c, fx) {
    if (c.phase === PHASE.LISTENING) finish(c, fx, REASON.REC_HUNG);
  };
  TIMEOUTS[TIMER.IDLE] = function (c, fx) {
    if (DRAFTING[c.phase]) finish(c, fx, REASON.IDLE);
  };
  TIMEOUTS[TIMER.TURN] = function (c, fx) {
    if (DRAFTING[c.phase]) finish(c, fx, REASON.TURN);
  };
  TIMEOUTS[TIMER.ACK] = function (c, fx) {
    if (c.phase === PHASE.WAITING && !c.seenCurrent) finish(c, fx, REASON.UNKNOWN);
  };
  TIMEOUTS[TIMER.REPLY] = function (c, fx) {
    if (c.phase === PHASE.WAITING && !c.pendingReply) finish(c, fx, REASON.REPLY_TIMEOUT);
  };

  function onTimeout(c, fx, ev) {
    var handler = TIMEOUTS[ev.name];
    if (handler) handler(c, fx, ev);
  }

  function onTick(c, fx, ev) {
    if (c.freshUntil === 0) return;
    if (!fresh(c, ev.now)) return finish(c, fx, REASON.HUB_LOST);
    fx.push(timer(TIMER.TICK, LIMITS.TICK_MS));
  }

  // Only the newest beat's success reaches here (the controller drops the
  // rest), and only while the grant is still fresh (reduce checks that).
  function onBeatOk(c, fx, ev) {
    if (c.freshUntil === 0) return;
    c.freshUntil = renew(c.freshUntil, ev.startedAt, ev.now);
  }

  var HANDLERS = {};
  HANDLERS[EV.END] = function (c, fx, ev) { finish(c, fx, ev.reason, ev.detail, ev.silent); };
  HANDLERS[EV.FAIL] = function (c, fx, ev) { if (c.phase === PHASE.STARTING) finish(c, fx, ev.reason, ev.detail); };
  HANDLERS[EV.SNAPSHOT_FETCHED] = onStartSnapshot;
  HANDLERS[EV.WAKE_OK] = onWake;
  HANDLERS[EV.GRANT_OK] = onGrant;
  HANDLERS[EV.SNAPSHOT] = onSnapshot;
  HANDLERS[EV.TICK] = onTick;
  HANDLERS[EV.BEAT_OK] = onBeatOk;
  HANDLERS[EV.COMMAND] = HANDLERS[EV.RESULT] = onInput;
  HANDLERS[EV.REC_AUDIOSTART] = onRecAudiostart;
  HANDLERS[EV.REC_END] = onRecEnd;
  HANDLERS[EV.REC_ERROR] = onRecError;
  HANDLERS[EV.REC_START_FAILED] = onRecStartFailed;
  HANDLERS[EV.SAY_END] = onSayEnd;
  HANDLERS[EV.SAY_FAILED] = function (c, fx) { finish(c, fx, REASON.SPEECH); };
  HANDLERS[EV.TIMEOUT] = onTimeout;
  HANDLERS[EV.TICKET_OK] = function (c, fx, ev) {
    if (c.phase !== PHASE.SENDING || c.posted) return;
    c.posted = true;
    c.evidence = { requests: {}, locks: {} };
    fx.push({ fx: FX.SEND, ticket: ev.ticket, text: c.frozenText });
  };
  // A ticket or send that failed before handoff: `ev.reason`, the hub's
  // words or what became of the call, is shown after "not sent", and the
  // end is silent like every end the hub brings.
  function refused(c, fx, ev) {
    c.posted = false; // answered: nothing was handed off
    finish(c, fx, REASON.NOT_SENT, ev.reason);
  }

  HANDLERS[EV.TICKET_FAIL] = function (c, fx, ev) {
    if (c.phase === PHASE.SENDING) refused(c, fx, ev);
  };
  HANDLERS[EV.SEND_OK] = onSendOk;
  // A refusal before handoff ends the conversation; nothing is retried.
  HANDLERS[EV.SEND_REFUSED] = function (c, fx, ev) {
    if (c.phase === PHASE.SENDING) refused(c, fx, ev);
  };
  // An answer that leaves delivery open, or none at all: silent too.
  HANDLERS[EV.SEND_UNKNOWN] = function (c, fx) {
    if (c.phase === PHASE.SENDING) finish(c, fx, REASON.UNKNOWN);
  };

  // The gate (conversation.js, hubStatus): a status other than 200 ends
  // the conversation silently at the status line, a 401 as unpaired (it
  // needs no body), any other with the status as its provisional cause.
  // When it is a status of the conversation's own call (`ev.own`), the
  // conversation as it was is kept, so that call's answer, once its body
  // arrives, settles the cause to what it would have shown (settleLate).
  HANDLERS[EV.HUB_STATUS] = function (c, fx, ev) {
    var before = ev.own && ev.status !== 401 ? copy(c) : null;
    if (ev.status === 401) finish(c, fx, REASON.UNPAIRED);
    else finish(c, fx, REASON.CALL_FAILED, "HTTP " + ev.status);
    c.replay = before;
    settleLate(c, ev);
  };

  var SEND_ANSWER = {};
  SEND_ANSWER[EV.SEND_OK] = true;
  SEND_ANSWER[EV.SEND_REFUSED] = true;
  SEND_ANSWER[EV.SEND_UNKNOWN] = true;

  // Whether an ended conversation still takes event `ev` (settleLate).
  function lateEvent(c, ev) {
    return ev.type === EV.HUB_STATUS || (!!ev.settles && !!c.replay) || (awaitsSend(c) && !!SEND_ANSWER[ev.type]);
  }

  // What an ended conversation still learns from the answers its end left
  // open. It changes only the reason shown: the conversation stays ended
  // and nothing is spoken. The reason is two facts, each settled once by
  // its own evidence and never unsettled by the other's: the cause, which
  // the answer of the call whose status ended the conversation
  // (`ev.settles`) settles by being replayed on the conversation as it was
  // then; and the open send's delivery, which a 401 at that POST's status
  // line proves "not sent", and otherwise its own answer settles (handed
  // off, not sent, or unknown at its deadline or for an answer that proves
  // nothing).
  function settleLate(c, ev) {
    if (ev.type === EV.HUB_STATUS) {
      if (ev.status === 401 && ev.send && c.delivery === DELIVERY.OPEN) {
        settleDelivery(c, DELIVERY.NOT_SENT, "HTTP " + ev.status);
        c.deliveryWords = true;
      }
      return;
    }
    if (ev.settles && c.replay) return replay(c, ev);
    if (!SEND_ANSWER[ev.type]) return;
    if (c.deliveryWords && ev.type === EV.SEND_REFUSED) {
      c.deliveryDetail = ev.reason;
      compose(c);
    }
    c.deliveryWords = false;
    if (deliveryOf(ev) === DELIVERY.HANDED_OFF) c.own[ev.request_id] = c.handedOff[ev.request_id] = true;
    settleDelivery(c, deliveryOf(ev), ev.reason);
  }

  function deliveryOf(ev) {
    if (ev.type === EV.SEND_OK && ACCEPTED[ev.state] && typeof ev.request_id === "string") return DELIVERY.HANDED_OFF;
    return ev.type === EV.SEND_REFUSED ? DELIVERY.NOT_SENT : DELIVERY.UNKNOWN;
  }

  // The cause call's answer, replayed on the conversation as it was at its
  // status line: the cause that replay ends with replaces the provisional
  // one. When that call was the send itself, its cause already says what
  // became of the prompt, so delivery settles with nothing to add.
  function replay(c, ev) {
    var then = copy(c.replay);
    c.replay = null;
    var handler = HANDLERS[ev.type];
    if (handler) handler(then, [], ev);
    if (then.phase !== PHASE.ENDED) return;
    c.cause = then.cause;
    if (SEND_ANSWER[ev.type]) settleDelivery(c, DELIVERY.NONE);
    compose(c);
  }

  function copy(c) {
    var next = {};
    Object.keys(c).forEach(function (k) { next[k] = c[k]; });
    next.history = Object.assign({}, c.history);
    next.own = Object.assign({}, c.own);
    next.handedOff = Object.assign({}, c.handedOff);
    next.evidence = c.evidence && { requests: Object.assign({}, c.evidence.requests), locks: Object.assign({}, c.evidence.locks) };
    return next;
  }

  // The start event carries `dest`, the destination frozen at the tap:
  // {host, session_id, generation, label, epoch}.
  function reduce(prev, ev) {
    if (ev.type === EV.START) {
      if (active(prev)) return { c: prev, fx: [] }; // a second tap is ignored
      var c0 = initial();
      c0.phase = PHASE.STARTING;
      c0.serial = (prev.serial || 0) + 1;
      c0.dest = ev.dest;
      c0.label = ev.dest.label;
      // The controller stops listening for an earlier send's answer here.
      c0.handedOff = Object.assign({}, prev.handedOff);
      c0.lostSend = prev.lostSend || sendUnsettled(prev, false);
      return { c: c0, fx: [{ fx: FX.SNAPSHOT }] };
    }
    if (!active(prev) && ev.type === EV.SNAPSHOT) {
      var seen = copy(prev);
      settleHandoffs(seen, ev.snapshot);
      return { c: seen, fx: [] };
    }
    var handler = HANDLERS[ev.type];
    if (ev.type === EV.COMMAND && prev.phase !== PHASE.LISTENING) return { c: prev, fx: [] };
    if (!active(prev) && lateEvent(prev, ev)) {
      var ended = copy(prev);
      settleLate(ended, ev);
      return { c: ended, fx: [] };
    }
    if (!active(prev) || !handler) return { c: prev, fx: [] };
    var c = copy(prev);
    var fx = [];
    // Freshness is an absolute deadline: once it has passed, no event acts
    // or renews, whether or not the 1 s tick has run yet. Only the page's
    // own end keeps its reason, and a status other than 200, a definite
    // failure that renews nothing, is still recorded as one (HUB_STATUS).
    if (ev.type !== EV.END && ev.type !== EV.HUB_STATUS && c.freshUntil > 0 && !fresh(c, ev.now)) {
      // The send's own answer, come too late to act on, still says what
      // became of the prompt.
      finish(c, fx, REASON.HUB_LOST);
      settleLate(c, ev);
      fx.forEach(function (f) { if (f.fx === FX.END) f.reason = c.reason; });
    } else {
      handler(c, fx, ev);
    }
    return { c: c, fx: fx };
  }

  // This conversation's send: posted and unanswered, unless a 412 answered
  // that very send (`ownCall`), which proves it was not sent; or its
  // delivery shown as unknown, by its own answer or by an end.
  function sendUnsettled(c, ownCall) {
    if (c.phase === PHASE.SENDING && c.posted && !ownCall) return true;
    if (c.delivery === DELIVERY.OPEN && !ownCall) return true;
    return c.delivery === DELIVERY.UNKNOWN || (typeof c.cause === "string" && c.cause.indexOf(REASON.UNKNOWN) === 0);
  }

  // The conversation's part of a 412's decision (page_retire.js): whether
  // it holds an outcome the hub has not settled on this screen. Its send
  // unsettled, a prompt handed off that no snapshot has shown answered yet
  // (whatever the phase since), or an earlier conversation's send lost.
  function unresolved(c, ownCall) {
    return c.lostSend || Object.keys(c.handedOff).length > 0 || sendUnsettled(c, ownCall);
  }

  var api = {
    PHASE: PHASE, CONFIRM: CONFIRM, REQUEST_STATE: REQUEST_STATE, REGISTRATION: REGISTRATION,
    LIMITS: LIMITS, TIMER: TIMER, SAY: SAY, FX: FX, EV: EV, COMMAND: COMMAND, CUE: CUE, REASON: REASON,
    BLOCKER: BLOCKER, SPEECH_DEADLINE_FACTOR: SPEECH_DEADLINE_FACTOR, SPOKEN_ENDS: SPOKEN_ENDS,
    GRANT_ID: GRANT_ID, DELIVERY: DELIVERY, targetProblem: targetProblem, awaitsSend: awaitsSend,
    initial: initial, reduce: reduce, active: active, fresh: fresh, renew: renew, withDetail: withDetail,
    ownUnresolved: function (c) { return sendUnsettled(c, false) || Object.keys(c.own).some(function (id) { return c.handedOff[id]; }); },
    startBlocker: startBlocker, targetStartBlocker: targetStartBlocker, deviceStartBlocker: deviceStartBlocker,
    outstanding: function (rq) { return !!OUTSTANDING[rq.state]; }, currentReply: currentReply, forget: forget, unresolved: unresolved,
    command: command, appendDraft: appendDraft, draftProblem: draftProblem, estimateMs: estimateMs
  };
  root.DeskConversationLogic = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
