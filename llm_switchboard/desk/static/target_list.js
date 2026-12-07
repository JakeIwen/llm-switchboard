// The Desk view's target list (render only): one button per target with its
// name, folder, host, state and activity. Unchanged markup keeps its nodes,
// so a poll never takes focus or a press away; what a tap selects is app.js's.
// Text only ever goes through textContent.
(function (root) {
  "use strict";
  var Logic = root.DeskLogic, Activity = root.DeskActivityView, Stable = root.DeskStableDom;

  // opts: {el: stable_dom's element builder, hostBadge(host) -> node,
  // select(target): the target's button was tapped}.
  function create(doc, opts) {
    var el = opts.el;

    function render(state, selected, fresh) {
      var list = doc.getElementById("targets");
      var next = doc.createElement("ul");
      var targets = state ? state.targets : [];
      doc.getElementById("targets-empty").hidden = targets.length > 0;
      targets.forEach(function (t) {
        var badge = Logic.badgeFor(t), chip = el("span", { "class": "activity" });
        Activity.write(chip);
        var btn = el("button", { type: "button", "class": "target", "data-testid": "target", "data-session": t.session_id,
          "data-host": t.host }, [
          el("span", { "class": "name", text: t.label || t.session_id }),
          el("span", { "class": "folder", text: t.cwd || "" }),
          opts.hostBadge(t.host),
          el("span", { "class": "badge", "data-tone": badge.tone, text: badge.text }), chip
        ]);
        if (Logic.sameTarget(t, selected)) btn.setAttribute("aria-current", "true");
        var kind = Logic.piTargetKind(t, state);
        if (kind) btn.appendChild(el("span", { "class": "badge", text: kind }));
        btn.addEventListener("click", function () { opts.select(t); });
        next.appendChild(el("li", {}, [btn]));
      });
      Stable.replaceIfChanged(list, next);
      Array.prototype.forEach.call(list.querySelectorAll("[data-activity]"), function (chip, index) {
        Activity.write(chip, targets[index], fresh);
      });
    }

    return { render: render };
  }

  root.DeskTargetList = { create: create };
})(window);
