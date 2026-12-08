// Rendering only: live actions are revalidated by Drive before they run.
(function (root) {
  "use strict";
  var L = root.DeskDriveLogic;
  var C = root.DeskConversationLogic;
  var Stable = root.DeskStableDom, Activity = root.DeskActivityView;
  var COMMANDS = Object.freeze([C.COMMAND.SEND, C.COMMAND.READBACK, C.COMMAND.SCRATCH]);

  // One tracker per document. Pointer-down (per id) and fresh Enter/Space
  // outside text entry store the origin's opaque id and data-bound, not its
  // node or text. Only an enabled bound control is eligible when pressed.
  // Matching up anywhere starts expiry; cancel clears its pointer only;
  // window blur or a hidden page clears every gesture and the held key.
  // A click with a finite positive pointer id matches only that id. Without
  // an id, match the click's origin: key first, then the newest pointer.
  // A bound click consumes its attributed gesture even if refused. An
  // unbound click consumes only a match from its own origin. Activation
  // needs an eligible match on the same control with unchanged binding, or
  // a press-free click (no gestures and no positive finite pointer id,
  // mouse/touch/pen type, or positive detail click count). In either case the
  // rendered binding must still pass the live check.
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

  function enabled(node) {
    return !node.disabled && node.getAttribute("aria-disabled") !== "true";
  }

  var KEY_GESTURE = Symbol("key gesture"), BLOCKED = Symbol("unmatched click");
  function gestureSlots() {
    var pending = new Map();
    function take(slot) {
      var gesture = pending.get(slot);
      if (!gesture) return null;
      if (gesture.expiry !== null) root.clearTimeout(gesture.expiry);
      pending.delete(slot);
      return gesture;
    }
    function start(slot, gesture) {
      take(slot);
      pending.set(slot, gesture);
    }
    function release(slot) {
      var gesture = pending.get(slot);
      if (gesture && gesture.expiry === null) gesture.expiry = root.setTimeout(function () { take(slot); }, PRESS_EXPIRY_MS);
    }
    function originSlot(originId) {
      var key = pending.get(KEY_GESTURE);
      if (key && key.id === originId) return KEY_GESTURE;
      // Map insertion order is press order: start() deletes a reused slot.
      var match = null;
      pending.forEach(function (gesture, slot) {
        if (gesture.id === originId) match = slot;
      });
      return match;
    }
    function forClick(event, originId, bound) {
      // Some touch clicks have the same -1 (or absent) id as keyboard clicks.
      var explicit = Number.isFinite(event.pointerId) && event.pointerId > 0;
      var slot = explicit ? event.pointerId : originSlot(originId);
      var gesture = pending.get(slot);
      if (gesture && (bound || gesture.id === originId)) return take(slot);
      var type = event.pointerType;
      var pointerMetadata = explicit || type === "mouse" || type === "touch" || type === "pen" || event.detail > 0;
      return pending.size || pointerMetadata ? BLOCKED : null;
    }
    return { start: start, release: release, take: take, forClick: forClick,
      clear: function () { pending.forEach(function (_gesture, slot) { take(slot); }); } };
  }

  function newTracker(doc) {
    var ids = new WeakMap(), controls = new WeakSet(), latestId = 0;
    var clicks = new WeakMap(), slots = gestureSlots(), held = null;
    function identity(node) {
      if (!node || node.nodeType !== 1) return null;
      if (!ids.has(node)) ids.set(node, ++latestId);
      return ids.get(node);
    }
    function reset() { slots.clear(); held = null; }
    // A press or click on a control's label or icon belongs to the enclosing control.
    function boundControl(target) {
      var node = target;
      while (node && !controls.has(node)) node = node.parentElement;
      return node;
    }
    function start(target, slot) {
      var node = boundControl(target);
      slots.start(slot, { id: identity(node || target), shown: node ? node.getAttribute("data-bound") : null,
        eligible: !!node && enabled(node), expiry: null });
    }
    doc.addEventListener("pointerdown", function (event) { start(event.target, event.pointerId); }, true);
    doc.addEventListener("pointerup", function (event) { slots.release(event.pointerId); }, true);
    doc.addEventListener("pointercancel", function (event) { slots.take(event.pointerId); }, true);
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
      start(event.target, KEY_GESTURE);
    }, true);
    doc.addEventListener("keyup", function (event) {
      if (event.key !== held) return;
      held = null;
      slots.release(KEY_GESTURE);
    }, true);
    // Capture settles clicks before any handler, including clicks outside a
    // control. The authorization belongs only to this event, not a later one.
    doc.addEventListener("click", function (event) {
      var node = boundControl(event.target);
      var match = slots.forClick(event, identity(node || event.target), !!node);
      if (node) clicks.set(event, match);
    }, true);
    return function (button, action, live, refused) {
      controls.add(button);
      button.addEventListener("click", function (event) {
        var began = clicks.get(event), shown = button.getAttribute("data-bound");
        if (!enabled(button)) return;
        var authorized = began === null || (began && began !== BLOCKED && began.eligible &&
          began.id === identity(button) && began.shown === shown);
        if (!authorized || (live && live() !== shown)) { if (refused) refused(); return; }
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
