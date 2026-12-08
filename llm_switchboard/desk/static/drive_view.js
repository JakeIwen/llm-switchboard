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
  // Allow a touch click in a later task, but don't let an abandoned release
  // block an independent press-free activation for more than a second.
  var PRESS_EXPIRY_MS = 1000;
  var TEXT_INPUTS = new Set(["text", "search", "url", "tel", "email", "password", "number"]);
  var trackers = new WeakMap();
  function pointerActions(doc) {
    if (trackers.has(doc)) return trackers.get(doc);
    var tracker = newTracker(doc);
    trackers.set(doc, tracker);
    return tracker;
  }

  function textEntry(target) {
    for (var node = target; node && node.nodeType === 1; node = node.parentElement) {
      if (node.tagName === "TEXTAREA" || node.tagName === "SELECT") return true;
      if (node.tagName === "INPUT" && TEXT_INPUTS.has(node.type || "text")) return true;
      var editable = node.getAttribute("contenteditable");
      if (editable !== null) {
        editable = editable.toLowerCase();
        if (editable === "false") return false;
        if (editable === "" || editable === "true" || editable === "plaintext-only") return true;
      }
    }
    return false;
  }

  function newTracker(doc) {
    var ids = new WeakMap(), controls = new WeakSet(), latestId = 0;
    var clicks = new WeakMap(), gesture = null, held = null, expiry = null;
    function identity(node) {
      if (!node || node.nodeType !== 1) return null;
      if (!ids.has(node)) ids.set(node, ++latestId);
      return ids.get(node);
    }
    function forget() {
      if (expiry !== null) root.clearTimeout(expiry);
      expiry = null;
      gesture = null;
    }
    function reset() { forget(); held = null; }
    function start(target, kind, trigger) {
      forget();
      // A press on a control's label or icon belongs to the enclosing control.
      var node = target;
      while (node && !controls.has(node)) node = node.parentElement;
      gesture = { id: identity(node || target), shown: node ? node.getAttribute("data-bound") : null,
        kind: kind, trigger: trigger };
    }
    function release(kind, trigger) {
      if (gesture && gesture.kind === kind && gesture.trigger === trigger && expiry === null) {
        expiry = root.setTimeout(forget, PRESS_EXPIRY_MS);
      }
    }
    doc.addEventListener("pointerdown", function (event) { start(event.target, "pointer", event.pointerId); }, true);
    doc.addEventListener("pointerup", function (event) { release("pointer", event.pointerId); }, true);
    doc.addEventListener("pointercancel", reset, true);
    if (root.addEventListener) root.addEventListener("blur", reset);
    doc.addEventListener("visibilitychange", function () { if (doc.visibilityState === "hidden") reset(); });
    doc.addEventListener("keydown", function (event) {
      if ((event.key !== "Enter" && event.key !== " ") || textEntry(event.target)) return;
      // An explicit repeat flag decides; only an event without one falls back
      // on the same key having gone down before its keyup.
      var repeat = typeof event.repeat === "boolean" ? event.repeat : held === event.key;
      if (repeat) {
        // Enter clicks on keydown. Once the first click consumed its press,
        // suppress another native activation rather than mint a new press.
        if (event.key === "Enter") event.preventDefault();
        return;
      }
      held = event.key;
      start(event.target, "key", event.key);
    }, true);
    doc.addEventListener("keyup", function (event) {
      if (textEntry(event.target)) return;
      if (event.key === held) held = null;
      release("key", event.key);
    }, true);
    // Capture consumes even a click that won't reach a bound control. Pass
    // its origin to a handler only for this event, never to a later click.
    doc.addEventListener("click", function (event) {
      clicks.set(event, gesture);
      forget();
    }, true);
    return function (button, action, live, refused) {
      controls.add(button);
      button.addEventListener("click", function (event) {
        var began = clicks.get(event), shown = button.getAttribute("data-bound");
        if (button.disabled) return;
        if ((began && (began.id !== identity(button) || began.shown !== shown)) || (live && live() !== shown)) {
          if (refused) refused();
          return;
        }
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
