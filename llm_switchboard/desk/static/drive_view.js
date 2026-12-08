// Rendering only: live actions are revalidated by Drive before they run.
(function (root) {
  "use strict";
  var L = root.DeskDriveLogic;
  var C = root.DeskConversationLogic;
  var Stable = root.DeskStableDom, Activity = root.DeskActivityView;
  var COMMANDS = Object.freeze([C.COMMAND.SEND, C.COMMAND.READBACK, C.COMMAND.SCRATCH]);

  // A click can land on a new control after a pointer goes down. Keep only
  // the pressed control's identity, not the node or its (possibly private) text.
  // Enter and Space press a focused control the same way. A control bound
  // with live() also names what it shows: its `data-bound`, written at each
  // render, is what a press saw, and the click acts only while live() still
  // says the same, so a control that changed under the press (Dictate's Stop
  // turned back into Dictate, a pause that came and went) does nothing, and
  // `refused` renders the page again. A click with no press before it
  // (keyboard or assistive activation) is checked against what the control
  // shows now; one that follows a press on another control never acts.
  //
  // There is one tracker per document, shared by every module that binds a
  // control (Drive's tiles and commands, the pause controls, Dictate, the
  // overlay, playback): a click is press-free only when no press at all is
  // outstanding on the document, so a press that began on one group can't be
  // taken for "no press" by another group's control. A held key presses once,
  // at its first keydown: autorepeat keeps that press and never authorizes
  // whatever the control shows after it changed, so releasing a held Space
  // on Dictate's Stop can't start a new Dictate.
  var KEY_PRESS = "key";
  var NO_BINDING = {}; // a repeat's press: no control's binding is this one
  var trackers = new WeakMap();
  function pointerActions(doc) {
    if (trackers.has(doc)) return trackers.get(doc);
    var tracker = newTracker(doc);
    trackers.set(doc, tracker);
    return tracker;
  }

  function newTracker(doc) {
    var bindings = new WeakMap(), press = null, held = null;
    function boundOn(target) {
      for (var node = target; node; node = node.parentElement) if (bindings.has(node)) return node;
      return null;
    }
    // Every press on the document is recorded, on a control or not: one on
    // anything else (another button, a plain element, the background) is
    // outstanding too, and no bound control acts on a click while it is.
    function pressOn(target, pointer) {
      var node = boundOn(target);
      if (node && !node.disabled) return { binding: bindings.get(node), pointer: pointer, shown: node.getAttribute("data-bound") };
      return { binding: NO_BINDING, pointer: pointer, shown: null, stray: true, target: target };
    }
    doc.addEventListener("pointerdown", function (event) {
      press = null;
      held = null;
      if (event.button !== 0 || event.isPrimary === false) return;
      press = pressOn(event.target, event.pointerId);
    }, true);
    // A key held on a control that lost its keyup (focus moved to another
    // window) must not make the next fresh press look like a repeat.
    function releaseKeys() { held = null; }
    if (root.addEventListener) root.addEventListener("blur", releaseKeys);
    doc.addEventListener("visibilitychange", function () { if (doc.visibilityState === "hidden") releaseKeys(); });
    doc.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" && event.key !== " ") return;
      // An explicit repeat flag decides; only an event without one falls back
      // on the same key having gone down before its keyup.
      var repeat = typeof event.repeat === "boolean" ? event.repeat : held === event.key;
      held = event.key;
      // Typing in a field is not a press: only a key on a control is.
      if (!repeat) press = boundOn(event.target) ? pressOn(event.target, KEY_PRESS) : null;
      else if (!press) press = { binding: NO_BINDING, pointer: KEY_PRESS, shown: null };
    }, true);
    doc.addEventListener("keyup", function (event) {
      if (event.key === held) held = null;
    }, true);
    doc.addEventListener("pointercancel", function (event) {
      if (press && press.pointer === event.pointerId) press = null;
    }, true);
    // A press that ended on something else is cancelled, not a click's.
    doc.addEventListener("pointerup", function (event) {
      if (press && press.stray && press.pointer === event.pointerId && press.target !== event.target) press = null;
    }, true);
    // A click on anything but a bound control completes whatever press it
    // ends; a bound control's own handler takes its press itself.
    doc.addEventListener("click", function (event) {
      if (!boundOn(event.target)) press = null;
    }, true);
    // refused: called when a control changed under its press, to render again.
    return function (button, action, live, refused) {
      var binding = {};
      bindings.set(button, binding);
      button.addEventListener("click", function (event) {
        var began = press, shown;
        press = null;
        if (button.disabled) return;
        if (!began) {
          // Keyboard and assistive activations have no gesture of their own.
          if (event.detail !== 0 || event.pointerType) return;
          shown = button.getAttribute("data-bound");
        } else {
          if (began.binding !== binding) return;
          if (began.pointer !== KEY_PRESS && event.pointerType && began.pointer !== event.pointerId) return;
          shown = began.shown;
        }
        if (live && live() !== shown) { if (refused) refused(); return; }
        action();
      });
    };
  }

  function create(doc, opts) {
    var $ = doc.getElementById.bind(doc), el = opts.el, bindAction = pointerActions(doc);
    function line(id, text) { $(id).textContent = text; $(id).hidden = !text; }
    function focus(key) {
      var tile = Array.from($("drive-grid").querySelectorAll("[data-binding]")).find(function (btn) {
        return btn.getAttribute("data-host") === key.host && btn.getAttribute("data-session") === key.session_id;
      });
      if (tile && !tile.disabled) tile.focus();
      else $("drive-title").focus();
    }

    // rev: the listening pause's revision, part of every tile's identity, so a
    // press from before a pause changed starts nothing.
    function renderGrid(tiles, fresh, rev) {
      var grid = $("drive-grid"), next = doc.createElement("div");
      tiles.forEach(function (tile) {
        var t = tile.target, chip = el("span", { "class": "activity" });
        Activity.write(chip);
        var btn = el("button", { type: "button", "class": "drive-tile", "data-binding": tile.binding,
          "data-host": t.host, "data-session": t.session_id, "data-pause-rev": rev }, [
          el("span", { "class": "drive-label", text: tile.label }),
          el("span", { "class": "drive-badges" }, [opts.hostBadge(t.host), chip]),
          el("span", { "class": "drive-status", "data-status": tile.action || "", text: tile.status })
        ]);
        if (tile.detail) btn.appendChild(el("span", { text: tile.detail }));
        if (tile.evidence) btn.appendChild(el("span", { "class": "drive-evidence", text: tile.evidence }));
        btn.disabled = !tile.action;
        bindAction(btn, function () { opts.tap(tile, rev); });
        next.appendChild(btn);
      });
      Stable.replaceIfChanged(grid, next);
      Array.from(grid.querySelectorAll("[data-activity]")).forEach(function (chip, i) { Activity.write(chip, tiles[i].target, fresh); });
    }

    function renderNotices(notices) {
      var next = doc.createElement("div");
      notices.forEach(function (notice) {
        var btn = el("button", { type: "button", "class": "btn quiet", "data-notice": notice.id, text: "Dismiss" });
        btn.addEventListener("click", function () { opts.dismiss(notice.id); });
        next.appendChild(el("div", { "class": "drive-notice" }, [el("span", { text: notice.text }), btn]));
      });
      Stable.replaceIfChanged($("drive-notices"), next);
    }

    // pause: the overlay's Pause or Resume control (listen_pause.js), or null.
    function overlay(v, command, showing, stop, pause) {
      var label = L.phaseWord(v);
      line("drive-phase", showing ? label || "" : "");
      var next = doc.createElement("div");
      if (showing && v.active) COMMANDS.forEach(function (cmd) {
        var draft = cmd === C.COMMAND.SEND ? v.draft : undefined;
        var btn = el("button", { type: "button", "class": "btn", "data-command": cmd, text: C.PHRASES[cmd] });
        btn.disabled = v.phase !== C.PHASE.LISTENING || (cmd === C.COMMAND.SEND && (!draft || !!v.interim));
        // Include the confirmed words in the DOM identity, without writing them to an attribute.
        btn.setAttribute("data-serial", v.serial);
        bindAction(btn, function () { command(cmd, draft, v.serial); });
        next.appendChild(btn);
      });
      if (pause) next.appendChild(pause);
      if (stop) next.appendChild(stop);
      var controls = $("drive-commands");
      if (controls.confirmedDraft !== v.draft) controls.textContent = "";
      controls.confirmedDraft = showing ? v.draft : "";
      Stable.replaceIfChanged(controls, next);
    }

    return { line: line, grid: renderGrid, notices: renderNotices, focus: focus, overlay: overlay,
      clear: function () { $("drive-grid").textContent = ""; $("drive-notices").textContent = "";
        ["drive-end", "drive-blocker", "drive-startup", "drive-wake", "drive-phase"].forEach(function (id) { line(id, ""); }); } };
  }
  root.DeskDriveView = { create: create, pointerActions: pointerActions };
})(window);
