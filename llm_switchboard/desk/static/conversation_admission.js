// Interpret the snapshot and device facts that admit a conversation or end it.
(function (root) {
  "use strict";

  var V = root.DeskConversationVocabulary || require("./conversation_vocabulary.js");
  var REQUEST_STATE = V.REQUEST_STATE, REGISTRATION = V.REGISTRATION, REASON = V.REASON, BLOCKER = V.BLOCKER;

  var OUTSTANDING = {};
  OUTSTANDING[REQUEST_STATE.PENDING] = true;
  OUTSTANDING[REQUEST_STATE.HANDED_OFF] = true;
  var USABLE = {};
  USABLE[REGISTRATION.REPLIED] = true;
  USABLE[REGISTRATION.REGISTERED] = true;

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

  var exported = { OUTSTANDING: OUTSTANDING, findTarget: findTarget, requestsFor: requestsFor,
    requestsReadable: requestsReadable, targetProblem: targetProblem, startBlocker: startBlocker,
    targetStartBlocker: targetStartBlocker, deviceStartBlocker: deviceStartBlocker };
  root.DeskConversationAdmission = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
