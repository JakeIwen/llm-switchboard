// Render only: the terminal-command parts of the tablet page. The Review
// lines for a draft that starts with "/", and the frozen result panels, one per
// op. Hub and user text only ever goes through textContent. The words come
// from terminal_logic.js; the controller (terminal_commands.js) owns the ops.
(function (root) {
  "use strict";

  var Logic = root.DeskTerminalLogic || require("./terminal_logic.js");
  var Stable = root.DeskStableDom || require("./stable_dom.js");

  // doc: the document; o: {dismiss(opId), link(kind)}.
  function create(doc, o) {
    function $(id) { return doc.getElementById(id); }

    function el(tag, props, kids) {
      var node = doc.createElement(tag);
      Object.keys(props || {}).forEach(function (k) {
        if (k === "text") node.textContent = props[k];
        else if (k === "class") node.className = props[k];
        else node.setAttribute(k, props[k]);
      });
      (kids || []).forEach(function (kid) { node.appendChild(kid); });
      return node;
    }

    function line(cls, testid, text) { return el("p", { "class": cls, "data-testid": testid, text: text }); }

    // The Review's own lines for a command draft (`info` from
    // Logic.reviewOf, `label` the frozen destination's), or hidden for a message.
    function review(info, label) {
      var run = $("review-run"), expansion = $("review-expansion");
      run.hidden = !info;
      expansion.hidden = !info || !info.expansion;
      run.textContent = info ? (info.mac ? info.hint : Logic.runInText(label)) : "";
      expansion.textContent = info && info.expansion ? info.expansion : "";
    }

    function panel(op) {
      var v = Logic.describe(op);
      var kids = [
        el("p", { "class": "name", "data-testid": "command-title", text: v.title }),
        el("p", { "class": "result", "data-testid": "command-headline", "data-tone": v.tone, role: "status", text: v.headline })
      ];
      if (op.text) kids.splice(1, 0, el("pre", { "class": "text", "data-testid": "command-text", text: op.text }));
      if (v.steps) kids.push(line("note", "command-steps", v.steps));
      v.pre.forEach(function (text) { kids.push(el("pre", { "class": "text", "data-testid": "command-pre", text: text })); });
      if (v.diagnostic) kids.push(line("note", "command-diagnostic", v.diagnostic));
      if (v.note) kids.push(line("note", "command-note", v.note));
      var actions = [];
      if (v.link) {
        var link = el("button", { type: "button", "class": "btn quiet", "data-testid": "command-after-clear", text: v.link.text });
        link.addEventListener("click", function () { o.link(v.link.kind); });
        actions.push(link);
      }
      if (v.final) {
        var dismiss = el("button", { type: "button", "class": "btn quiet", "data-testid": "command-dismiss", text: "Dismiss" });
        dismiss.addEventListener("click", function () { o.dismiss(op.op_id); });
        actions.push(dismiss);
      }
      if (actions.length) kids.push(el("div", { "class": "row" }, actions));
      return el("li", { "data-testid": "command-op", "data-op": op.op_id, "data-state": op.final ? op.outcome.state : "running" }, kids);
    }

    // The panels, oldest first; an unchanged panel's markup is kept.
    function render(ops) {
      var fresh = doc.createElement("ul");
      ops.forEach(function (op) { fresh.appendChild(panel(op)); });
      $("command-area").hidden = !ops.length;
      Stable.replaceIfChanged($("command-ops"), fresh);
    }

    return { review: review, render: render };
  }

  var api = { create: create };
  root.DeskTerminalView = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
