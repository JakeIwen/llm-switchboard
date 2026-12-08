// The page-wide mic mute (docs/voice-desk.md, "Muting the mic"):
// the one flag and its revision, its storage, the page-level control, the
// conversation overlay's controls and the fan-out to every mic owner. While
// the flag is on the page opens no microphone by itself: the conversation
// parks where its mic would open (conversation_pause.js) and the stop-only
// listener starts no session. Only a tap that asks for a mic ends it, and
// only once that tap's own action has committed. Text only ever goes through
// textContent.
(function (root) {
  "use strict";

  var C = root.DeskConversationLogic;
  var Stable = root.DeskStableDom;
  var KEY = "desk.listenpause", ON = "on", OFF = "off";
  var ACTION = Object.freeze({ PAUSE: "pause", RESUME: "resume" });
  // Where a pause control sits: the page's own, and the overlay's slot beside
  // End conversation in Desk and in Drive; all show the same words. Only
  // Pause's are a spoken phrase: nothing spoken resumes, so Resume is a tap.
  var PLACE = Object.freeze({ PAGE: "page", OVERLAY: "overlay", DRIVE: "drive" });
  var LONG = Object.freeze({ [ACTION.PAUSE]: C.PHRASES[C.COMMAND.PAUSE], [ACTION.RESUME]: "Unmute the mic" });
  var CLASS = Object.freeze({ [PLACE.PAGE]: "btn", [PLACE.OVERLAY]: "btn conv-pause", [PLACE.DRIVE]: "btn conv-pause" });
  // While the flag is on every mute control carries this class, and a live
  // conversation shows these words large (conversation_view.js).
  var MUTED_CLASS = "is-muted", MUTED_WORDS = "MIC MUTED";
  var LINE = "The mic is muted. No mic opens until you tap Unmute the mic, Tap to talk, Start conversation or " +
    "Dictate. Replies are still read.";
  var UNSAVED = "This change may not survive a reload.";
  var UNREAD = "The saved mic choice could not be read, so the mic is muted.";
  var NOTES = ["listen-pause-note", "conv-pause-note"];

  // opts: {win, $(id), el: stable_dom's element builder, audio: page_audio.js,
  // listener: stop_listener.js, conv: the controller, changed(): render the
  // page, schedule(): Drive's automatic reading pass, shown(): this page is
  // paired, writable(): this page may still write (not retired)}.
  function create(opts) {
    var win = opts.win, $ = opts.$;
    var paused = false, revision = 0, loaded = false, note = "";
    // A press binds to what its control showed: the action and the revision
    // (and the conversation's serial, on the overlay). A control that changed
    // under the finger does nothing, and the page renders again.
    var bindAction = root.DeskDriveView.pointerActions(win.document);
    var mics = []; // the static controls whose tap can end a pause: {button, name()}

    function identity(name, serial) {
      return name + ":" + revision + (serial === undefined ? "" : ":" + serial);
    }
    function shownAction() { return paused ? ACTION.RESUME : ACTION.PAUSE; }

    // Every step runs even when an earlier one throws, so a fault in one mic
    // owner can't leave another open; the first fault is thrown after.
    function runAll(steps) {
      var fault = null;
      steps.forEach(function (step) { try { step(); } catch (e) { if (!fault) fault = e; } });
      if (fault) throw fault;
    }

    // The stored choice is read once per document, the first time this page
    // becomes the live page: a waiting tab neither reads nor writes it. A
    // read that throws fails closed.
    function load() {
      if (loaded) return;
      loaded = true;
      var stored = null;
      try { stored = win.localStorage.getItem(KEY); } catch (e) { note = UNREAD; }
      var on = paused || note === UNREAD || stored === ON;
      if (on !== paused) { paused = on; revision++; }
      render();
    }

    // A retired or waiting page never writes; a write that throws keeps the
    // choice in memory, and an older stored value can win after a reload.
    function store() {
      if (!loaded || !opts.writable()) return;
      try { win.localStorage.setItem(KEY, paused ? ON : OFF); } catch (e) { note = UNSAVED; }
    }

    // The flag and its revision move first, before any abort or notice can
    // call back into the page; then the store, then each mic owner.
    function change(on, fromConversation) {
      if (on === paused) return;
      paused = on;
      revision++;
      note = "";
      store();
      try {
        if (on) runAll([opts.audio.stopDictation, opts.listener.quiet,
          function () { if (!fromConversation) opts.conv.listenPause(true); }]);
        else runAll([function () { opts.conv.listenPause(false); }, opts.schedule]);
      } finally { opts.changed(); }
    }

    // Start conversation and Tap to talk end a pause only once the
    // conversation has accepted the Start.
    function started() {
      if (opts.conv.view().active) change(false, false);
    }

    function button(place, serial) {
      var action = shownAction(), words = LONG;
      var btn = opts.el("button", { type: "button", "class": CLASS[place] + (paused ? " " + MUTED_CLASS : ""), "data-pause-action": action,
        "data-pause-place": place, "data-bound": identity(action, serial), text: words[action] });
      // A retired page offers no pause control, and one still in reach (a
      // press from before) changes and confirms nothing: the choice could not
      // be saved, so a confirmation would be false.
      bindAction(btn, function () { if (opts.writable()) change(action === ACTION.PAUSE, false); }, function () {
        return identity(shownAction(), serial === undefined ? undefined : opts.conv.view().serial);
      }, opts.changed);
      return btn;
    }

    // The overlay's control while the conversation is active, or null.
    function overlayControl(v, drive) {
      return v.active && opts.writable() ? button(drive ? PLACE.DRIVE : PLACE.OVERLAY, v.serial) : null;
    }

    // The large muted words for a live conversation: the flag is on, the
    // control is offered, and the conversation is not parked (a parked one
    // already says it: Drive's phase word reads MUTED). Derived on every render.
    function indicator(v) {
      return paused && v.active && opts.writable() && v.phase !== C.PHASE.PAUSED ? MUTED_WORDS : "";
    }

    // A static control whose tap can end a pause (Dictate, Start
    // conversation): name() is the action it shows now.
    function bindMic(btn, action, name) {
      mics.push({ button: btn, name: name });
      bindAction(btn, action, function () { return identity(name()); }, opts.changed);
    }

    function render() {
      $("listen-pause").hidden = !loaded || !opts.shown() || !opts.writable();
      $("listen-pause-line").textContent = paused ? LINE : "";
      $("listen-pause-line").hidden = !paused;
      NOTES.forEach(function (id) { $(id).textContent = note; $(id).hidden = !note; });
      var next = win.document.createElement("div");
      next.appendChild(button(PLACE.PAGE));
      Stable.replaceIfChanged($("listen-pause-control"), next);
      mics.forEach(function (m) { m.button.setAttribute("data-bound", identity(m.name())); });
    }

    return {
      on: function () { return paused; }, rev: function () { return revision; },
      set: function (on) { change(!!on, false); }, fromConversation: function () { change(true, true); },
      load: load, render: render, started: started, bindMic: bindMic, overlayControl: overlayControl,
      indicator: indicator
    };
  }

  root.DeskListenPause = { create: create, ACTION: ACTION, MUTED_CLASS: MUTED_CLASS, MUTED_WORDS: MUTED_WORDS };
})(window);
