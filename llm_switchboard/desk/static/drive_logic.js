// Drive's display and tap decisions use the same snapshot and Start checks as Desk.
(function (root) {
  "use strict";
  var D = root.DeskLogic || require("./desk_logic.js");
  var L = root.DeskConversationLogic || require("./conversation_logic.js");
  var ACTION = Object.freeze({ START: "start", PLAY: "play", STOP: "stop" });
  var STATUS = Object.freeze({ [ACTION.START]: "Tap to talk", [ACTION.PLAY]: "Reply waiting",
    [ACTION.STOP]: L.PHRASES[L.EV.STOP_REPLY] });
  var PHASE_WORD = Object.freeze({ [L.PHASE.STARTING]: "STARTING", [L.PHASE.LISTENING]: "LISTENING",
    [L.PHASE.READING]: "SPEAKING", [L.PHASE.SPEAKING]: "SPEAKING", [L.PHASE.STOPPING]: "SPEAKING", [L.PHASE.SENDING]: "SENDING",
    [L.PHASE.WAITING]: "WAITING", [L.PHASE.PAUSED]: "PAUSED", [L.PHASE.ENDED]: "ENDED" });
  var ORDINARY = Object.freeze([L.REASON.STOPPED, L.REASON.END_TAPPED, L.REASON.IDLE]);
  var SWITCH_BLOCKERS = Object.freeze({ draft: "empty the draft", review: "finish or discard the review",
    dictating: "stop dictation", settings: "close Settings", confirmation: "finish or cancel the confirmation",
    sending: L.BLOCKER.TAP_SEND, clearing: "a Clear is in progress",
    acknowledging: "a startup acknowledgement is in progress", clearUnknown: "the Clear result is unknown",
    ackUnknown: "the startup acknowledgement result is unknown", sound: L.BLOCKER.NOT_QUIET });

  function switchBlocker(page) {
    var key = Object.keys(SWITCH_BLOCKERS).find(function (k) { return page[k]; });
    return key ? SWITCH_BLOCKERS[key] : null;
  }

  function pageBlocker(snap, page) {
    if (!snap) return L.BLOCKER.NO_STATE;
    if (snap.sends_enabled !== true) return L.BLOCKER.SENDS_OFF;
    if (snap.voice_confirm_enabled !== true) return L.BLOCKER.VOICE_OFF;
    if (snap.lock_store_error) return L.BLOCKER.LOCK_STORE;
    return L.deviceStartBlocker(page);
  }

  function tile(t, snap, page, unheard, playing) {
    var mine = D.requestsFor(snap.requests, t);
    var lock = t.lock || t.blocked_by_session_id;
    var reply = mine.slice().reverse().find(unheard), action, status;
    if (D.sameTarget(playing, t)) action = ACTION.STOP;
    else if (reply) action = ACTION.PLAY;
    else if (lock) status = "Locked";
    else if (mine.some(L.outstanding)) status = "Request outstanding";
    else {
      var why = L.targetStartBlocker(snap, t.session_id, t);
      if (why) status = "Unavailable: " + why;
      else if (page) status = "Unavailable";
      else action = ACTION.START;
    }
    var label = t.label || t.session_id;
    var collision = snap.targets.some(function (other) { return !D.sameTarget(t, other) && (other.label || other.session_id) === label; });
    var requestId = action === ACTION.PLAY ? reply.request_id : (action === ACTION.STOP ? playing.id : null);
    return { target: t, label: label, playbackId: action === ACTION.STOP ? playing.id : null, status: status || STATUS[action], reply: reply,
      evidence: lock ? D.badgeFor(t).text + " — Open Desk to check or clear" : "",
      detail: collision ? [t.cwd, t.session_id.slice(0, 8), D.piTargetKind(t, snap)].filter(Boolean).join(" · ") : "",
      binding: JSON.stringify([action || null, t.host, t.session_id, t.generation, snap.epoch, requestId]), action: action };
  }

  function ordinaryEnd(v) {
    return v.phase === L.PHASE.ENDED && !v.ownUnresolved && ORDINARY.indexOf(v.reason) !== -1;
  }

  // The overlay's phase word: parked with listening paused is PAUSED, and a
  // resume waiting for its guard (the flag already off) is OPENING.
  function phaseWord(v) {
    if (v.waitingForMic) return "WAITING FOR MIC";
    if (v.phase === L.PHASE.PAUSED && !v.listenPaused) return "OPENING";
    return PHASE_WORD[v.phase];
  }

  var exported = { ACTION: ACTION, PHASE_WORD: PHASE_WORD, phaseWord: phaseWord, switchBlocker: switchBlocker,
    pageBlocker: pageBlocker, tile: tile, ordinaryEnd: ordinaryEnd };
  root.DeskDriveLogic = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
