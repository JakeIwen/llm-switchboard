// Conversation mode's view (docs/voice-desk.md, "Conversation mode"): the
// Start conversation control on the selected session, and the full-screen
// overlay while a conversation exists and after it ends. It renders the
// controller's view() and forwards taps; every decision belongs to the
// controller (conversation.js) or conversation_logic.js. Text only ever goes
// through textContent.
(function (root) {
  "use strict";

  var L = root.DeskConversationLogic || require("./conversation_logic.js");
  var PHASE = L.PHASE, PHRASES = L.PHRASES, COMMAND = L.COMMAND;
  var STOP_REPLY_LABEL = PHRASES[L.EV.STOP_REPLY];
  var Activity = root.DeskActivityView || require("./activity_view.js");
  var Logic = root.DeskLogic || require("./desk_logic.js");

  // The reply phase distinguishes the stop-only listener from dictation.
  var STATE_TEXT = {};
  STATE_TEXT[PHASE.STARTING] = "Starting. The mic is closed.";
  STATE_TEXT[PHASE.LISTENING] = "Listening.";
  STATE_TEXT[PHASE.READING] = "Speaking. The mic is closed.";
  STATE_TEXT[PHASE.SENDING] = "Sending. The mic is closed.";
  STATE_TEXT[PHASE.WAITING] = "Sent. Waiting for the reply. The mic is closed.";
  STATE_TEXT[PHASE.SPEAKING] = "Reading the reply. Tap '" + STOP_REPLY_LABEL + "' to interrupt.";
  STATE_TEXT[PHASE.STOPPING] = "Stopping.";

  // While listening is paused page-wide (listen_pause.js): parked where the
  // mic would have opened, a resume waiting for its guard (the flag already
  // off), and what every other active phase's sentence gains.
  var PAUSED_TEXT = "The mic is muted. Tap Unmute the mic to talk.";
  var OPENING_TEXT = "Opening the mic.";
  var STAYS_PAUSED = " The mic will stay muted.";
  // Start conversation shows one action; the pause revision does the rest.
  var START_ACTION = "start";

  var END_LABEL = { active: "End conversation", ended: "Close" };

  // doc: the page's document. taps: {start(), end()}, called on the Start and
  // End/Close controls; taps.pause: listen_pause.js, which binds Start and
  // makes the overlay's Pause and Resume controls.
  function create(doc, taps) {
    function $(id) { return doc.getElementById(id); }
    var overlay = $("conv-overlay"), stopControl = $("conv-stop-control"), pauseControl = $("conv-pause-control");
    var Stable = root.DeskStableDom, bindAction = root.DeskDriveView.pointerActions(doc);
    var last = null;      // the last render's arguments, for the Close tap
    var closed = null;    // the serial of the ended conversation whose overlay was closed
    var open = false;     // whether the overlay is up
    var invoker = null;   // the control whose tap brought it up

    $("conv-commands").textContent = "Pause for the start tone before each thought. Say " +
      [COMMAND.SEND, COMMAND.READBACK, COMMAND.PAUSE, COMMAND.STOP].map(function (cmd) {
        return '"' + PHRASES[cmd] + '"';
      }).join(", ") + ' on their own. Say "' + PHRASES[COMMAND.SCRATCH] +
      '" alone or at the end of a thought to clear the whole draft.';

    // Bound to what Start showed at the press, the pause revision included:
    // Start can end a pause, so a press from before the pause last changed
    // does nothing.
    taps.pause.bindMic($("conv-start"), function () {
      // Saved before the tap's own render disables Start and makes the page
      // inert, either of which can blur it.
      invoker = $("conv-start");
      taps.start();
    }, function () { return START_ACTION; });
    $("conv-end").addEventListener("click", function () {
      // Close hides an ended conversation's overlay; a new Start brings a new serial.
      if (last && !last.v.active) { close(true); return; }
      taps.end();
      if (last) render(last.v, last.blocker, last.state, last.isFresh);
    });

    // v: the controller's view(). blocker: startBlocker() for the selected
    // target, or null when Start is offered.
    function render(v, blocker, snapshot, isFresh) {
      last = { v: v, blocker: blocker, state: snapshot, isFresh: isFresh };
      $("conv-start").disabled = !!blocker;
      var why = $("conv-why");
      why.hidden = !blocker;
      why.textContent = blocker ? "Start conversation is unavailable: " + blocker + "." : "";

      var shown = v.phase !== PHASE.OFF && v.serial !== closed;
      var genericEnd = v.phase === PHASE.ENDED && !v.label;
      overlay.hidden = !shown;
      overlay.setAttribute("aria-labelledby", genericEnd ? "conv-ended-title" : "conv-dest");
      $("conv-ended-title").hidden = !genericEnd;
      $("conv-ended-title").textContent = L.CUE.ENDED;
      $("conv-with").hidden = genericEnd;
      $("conv-dest").hidden = genericEnd;
      // What came from the hub is written hidden or not, so what the
      // controller forgets (a dropped token) leaves the closed overlay too.
      $("conv-dest").textContent = v.label || "";
      modal(shown, v);
      var driveShown = shown && taps.drive && taps.drive.showing();
      if (taps.drive) taps.drive.overlay(v, taps.command, driveShown,
        driveShown && v.stopReplyId != null ? stopButton(v, "btn primary") : null);
      $("conv-draft").textContent = v.draft || "";
      $("conv-interim").textContent = v.interim || "";
      // The full reply, the spoken summary's source, as text.
      $("conv-reply-area").hidden = !v.reply;
      $("conv-reply").textContent = v.reply ? v.reply.text : "";
      var activity = $("conv-activity");
      activity.hidden = !shown || !v.dest || v.phase === PHASE.ENDED;
      if (!activity.hidden) Activity.write(activity, Logic.findTarget(snapshot, v.dest), isFresh ? isFresh() : false);
      renderStop(v, shown && !driveShown);
      renderPause(v, shown, driveShown);
      renderMuted(v, shown);
      if (!shown) return;
      var ended = v.phase === PHASE.ENDED;
      var state = $("conv-state");
      state.textContent = ended ? L.CUE.ENDED + ": " + v.reason + "." : stateText(v);
      state.setAttribute("data-phase", v.waitingForMic ? PHASE.STARTING : v.phase);
      // Parked, no mic is open, so the spoken commands could not be heard.
      $("conv-commands").hidden = ended || v.phase === PHASE.PAUSED;
      $("conv-draft-area").hidden = ended;
      $("conv-end").textContent = ended ? END_LABEL.ended : endLabel(v.phase, driveShown);
    }

    function endLabel(phase, driveShown) {
      if (phase === PHASE.LISTENING) return PHRASES[COMMAND.STOP];
      return driveShown ? "End" : END_LABEL.active;
    }

    function stateText(v) {
      if (v.phase === PHASE.PAUSED) return v.listenPaused ? PAUSED_TEXT : OPENING_TEXT;
      return phaseText(v) + (v.listenPaused ? STAYS_PAUSED : "");
    }

    function phaseText(v) {
      if (v.waitingForMic) return "Waiting for the mic.";
      if (v.phase !== PHASE.SPEAKING) return STATE_TEXT[v.phase];
      if (v.stopReplyId == null) return "Reply finished. Waiting for the mic.";
      return v.stopListening ? "Reading the reply. Say or tap '" + STOP_REPLY_LABEL + "'." : STATE_TEXT[v.phase];
    }

    function renderStop(v, shown) {
      stopControl.hidden = !shown || v.stopReplyId == null;
      var next = doc.createElement("div");
      if (!stopControl.hidden) next.appendChild(stopButton(v, "btn"));
      Stable.replaceIfChanged(stopControl, next);
    }

    // The mute control, beside End, while the conversation is active. Drive
    // keeps it out of its rebuilt command row so a press that straddles a
    // row rebuild still lands on the same element.
    function renderPause(v, shown, drive) {
      var btn = shown ? taps.pause.overlayControl(v, drive) : null, next = doc.createElement("div");
      pauseControl.hidden = !btn;
      if (btn) next.appendChild(btn);
      Stable.replaceIfChanged(pauseControl, next);
    }

    // Large muted words in every active phase, from the flag and the phase
    // alone (listen_pause.js decides), so a tap shows them in its own render.
    function renderMuted(v, shown) {
      var words = shown ? taps.pause.indicator(v) : "";
      $("conv-muted").textContent = words;
      $("conv-muted").hidden = !words;
    }

    function stopButton(v, className) {
      var btn = Stable.element(doc, "button", { type: "button", "class": className, text: STOP_REPLY_LABEL,
        "data-stop-serial": v.serial, "data-stop-utterance": v.stopReplyId });
      bindAction(btn, function () { taps.stopReply(v.serial, v.stopReplyId); });
      return btn;
    }

    // The overlay is modal in fact: while it is up the page behind it is
    // inert, so the keyboard can't reach the controls it hides, and focus is
    // on End. On Close focus goes back to Start, or, when it can't take it
    // (Start is often disabled for the quiet period), to the session's heading.
    function modal(shown, v) {
      if (shown === open) return;
      open = shown;
      $("page").inert = shown;
      // Move the single playback control, not the identity it was rendered with.
      var placement = shown ? $("conv-commands") : $("stop-listener-warning");
      placement.parentElement.insertBefore($("page-playback"), placement);
      if (shown) {
        $("conv-end").focus();
        return;
      }
      var back = invoker;
      invoker = null;
      if (taps.drive && taps.drive.showing() && v.dest) { taps.drive.focus(v.dest); return; }
      if (back && !back.disabled) back.focus();
      if (!back || doc.activeElement !== back) $("detail-title").focus();
    }

    // A retired page's warning sits behind the overlay, which closes as on
    // Close once the conversation has ended (app.js ends it first).
    function close(manual) {
      if (!last || last.v.active) return;
      closed = last.v.serial;
      if (manual) taps.end();
      render(last.v, last.blocker, last.state, last.isFresh);
      if (taps.drive) { taps.drive.closed(last.v); taps.drive.render(); }
    }

    return { render: render, close: close };
  }

  var exported = { create: create };
  root.DeskConversationView = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
