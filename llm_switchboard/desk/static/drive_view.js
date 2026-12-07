// Rendering only: live actions are revalidated by Drive before they run.
(function (root) {
  "use strict";
  var L = root.DeskDriveLogic;
  var C = root.DeskConversationLogic;
  var Stable = root.DeskStableDom, Activity = root.DeskActivityView;
  var COMMANDS = Object.freeze([[C.COMMAND.SEND, "Send"], [C.COMMAND.READBACK, "Read back"], [C.COMMAND.SCRATCH, "Scratch"]]);

  // A click can land on a new control after a pointer goes down. Keep only
  // the pressed control's identity, not the node or its (possibly private) text.
  function pointerActions(doc) {
    var bindings = new WeakMap(), press = null;
    doc.addEventListener("pointerdown", function (event) {
      press = null;
      if (event.button !== 0 || event.isPrimary === false) return;
      for (var node = event.target; node; node = node.parentElement) {
        if (!bindings.has(node)) continue;
        if (!node.disabled) press = { binding: bindings.get(node), pointer: event.pointerId };
        return;
      }
    }, true);
    doc.addEventListener("pointercancel", function (event) {
      if (press && press.pointer === event.pointerId) press = null;
    }, true);
    return function (button, action) {
      var binding = {};
      bindings.set(button, binding);
      button.addEventListener("click", function (event) {
        // Keyboard and assistive activations have no pointer gesture.
        if (event.detail === 0 && !event.pointerType) { if (!button.disabled) action(); return; }
        var began = press;
        press = null;
        if (!button.disabled && began && began.binding === binding &&
            (!event.pointerType || began.pointer === event.pointerId)) action();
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

    function renderGrid(tiles, fresh) {
      var grid = $("drive-grid"), next = doc.createElement("div");
      tiles.forEach(function (tile) {
        var t = tile.target, chip = el("span", { "class": "activity" });
        Activity.write(chip);
        var btn = el("button", { type: "button", "class": "drive-tile", "data-binding": tile.binding,
          "data-host": t.host, "data-session": t.session_id }, [
          el("span", { "class": "drive-label", text: tile.label }),
          el("span", { "class": "drive-badges" }, [opts.hostBadge(t.host), chip]),
          el("span", { "class": "drive-status", "data-status": tile.action || "", text: tile.status })
        ]);
        if (tile.detail) btn.appendChild(el("span", { text: tile.detail }));
        if (tile.evidence) btn.appendChild(el("span", { "class": "drive-evidence", text: tile.evidence }));
        btn.disabled = !tile.action;
        bindAction(btn, function () { opts.tap(tile); });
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

    function overlay(v, command, showing, stop) {
      var label = v.waitingForMic ? "WAITING FOR MIC" : L.PHASE_WORD[v.phase];
      line("drive-phase", showing ? label || "" : "");
      var next = doc.createElement("div");
      if (showing && v.active) COMMANDS.forEach(function (entry) {
        var cmd = entry[0], draft = cmd === C.COMMAND.SEND ? v.draft : undefined;
        var btn = el("button", { type: "button", "class": "btn", "data-command": cmd, text: entry[1] });
        btn.disabled = v.phase !== C.PHASE.LISTENING || (cmd === C.COMMAND.SEND && (!draft || !!v.interim));
        // Include the confirmed words in the DOM identity, without writing them to an attribute.
        btn.setAttribute("data-serial", v.serial);
        bindAction(btn, function () { command(cmd, draft, v.serial); });
        next.appendChild(btn);
      });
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
