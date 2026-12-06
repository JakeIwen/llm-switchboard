// Rendering only: live actions are revalidated by Drive before they run.
(function (root) {
  "use strict";
  var L = root.DeskDriveLogic;
  var C = root.DeskConversationLogic;
  var Stable = root.DeskStableDom, Activity = root.DeskActivityView;
  var COMMANDS = Object.freeze([[C.COMMAND.SEND, "Send"], [C.COMMAND.READBACK, "Read back"], [C.COMMAND.SCRATCH, "Scratch"]]);

  function create(doc, opts) {
    var $ = doc.getElementById.bind(doc), el = opts.el;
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
        btn.addEventListener("click", function () { opts.tap(tile); });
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

    function overlay(v, command, showing) {
      line("drive-phase", showing ? L.PHASE_WORD[v.phase] || "" : "");
      var next = doc.createElement("div");
      if (showing && v.active) COMMANDS.forEach(function (entry) {
        var cmd = entry[0], draft = cmd === C.COMMAND.SEND ? v.draft : undefined;
        var btn = el("button", { type: "button", "class": "btn", "data-command": cmd, text: entry[1] });
        btn.disabled = v.phase !== C.PHASE.LISTENING || (cmd === C.COMMAND.SEND && (!draft || !!v.interim));
        // Include the confirmed words in the DOM identity, without writing them to an attribute.
        btn.setAttribute("data-serial", v.serial);
        btn.addEventListener("click", function () { command(cmd, draft, v.serial); });
        next.appendChild(btn);
      });
      var controls = $("drive-commands");
      if (controls.confirmedDraft !== v.draft) controls.textContent = "";
      controls.confirmedDraft = showing ? v.draft : "";
      Stable.replaceIfChanged(controls, next);
    }

    return { line: line, grid: renderGrid, notices: renderNotices, focus: focus, overlay: overlay,
      clear: function () { $("drive-grid").textContent = ""; $("drive-notices").textContent = "";
        ["drive-end", "drive-blocker", "drive-startup", "drive-wake", "drive-phase"].forEach(function (id) { line(id, ""); }); } };
  }
  root.DeskDriveView = { create: create };
})(window);
