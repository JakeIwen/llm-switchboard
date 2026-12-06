// Enrollment on the tablet page (docs/voice-desk.md, "Enrollment for Mac
// sessions", "What the desk page shows"): the settings list with each
// target's host and its enroll or unenroll, the typed form's host choice,
// and the Mac sessions asking to join, each with Enroll now. Every Mac
// enroll, from a candidate or the form, waits for the Enroll now
// confirmation: enrolling a running Mac session takes effect at once. Every
// edit goes through the page's one `api` (hub_api.js), keyed by
// (host, session_id); the list of Pi sessions to enroll is read the same way. Text only ever goes through textContent.
(function (root) {
  "use strict";

  var Hosts = root.DeskHosts || require("./desk_hosts.js");
  var Stable = root.DeskStableDom || require("./stable_dom.js");
  var Logic = root.DeskLogic || require("./desk_logic.js");

  // o: {doc: the page's document, api: the page's api, hostBadge(host): an
  // element (link_view.js), paired(): whether the page holds a token}.
  function create(o) {
    var doc = o.doc;
    function $(id) { return doc.getElementById(id); }
    var state = null;
    // The Enroll now confirmation on screen: {host, session_id, label, from:
    // "candidate" | "form"}, or null.
    var pending = null;
    var piConfirmation = null, confirmationSerial = 0;
    var era = 0; // bumps on reset, so an answer from before it is dropped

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

    function empty(node) { while (node.firstChild) node.removeChild(node.firstChild); }

    function button(testid, text, onTap, cls) {
      var b = el("button", { type: "button", "class": cls || "btn", "data-testid": testid, text: text });
      b.addEventListener("click", onTap);
      return b;
    }

    // noteId: where the answer is said, beside the control that asked.
    function edit(kind, host, sessionId, noteId, dependents) {
      var mine = era;
      var req = Hosts.enrollRequest(kind, host, sessionId);
      if (dependents) req.body.dependents = dependents;
      function said(r) {
        if (mine !== era) return;
        $(noteId).textContent = Hosts.enrollOutcome(r, kind, host);
        if (kind === "enroll" && !Hosts.isMac(host) && r && r.status === 200) piEnrolled(sessionId);
        render(state);
      }
      o.api("POST", req.path, req.body).then(said, function () { said(null); });
    }

    function macConfirmation(value) {
      pending = value;
      render(state);
      o.changed();
    }

    // An enroll: the Pi's at once, a Mac's after its confirmation.
    function enroll(host, sessionId, label, from) {
      if (!Hosts.isMac(host)) return edit("enroll", host, sessionId, "settings-note");
      macConfirmation({ host: host, session_id: sessionId, label: label || sessionId, from: from });
    }

    function confirmed() {
      var p = pending;
      macConfirmation(null);
      if (p) edit("enroll", p.host, p.session_id, p.from === "candidate" ? "candidates-note" : "settings-note");
    }

    function confirmBox() {
      return el("div", { "class": "confirm", "data-testid": "enroll-now-confirm" }, [
        el("p", { "data-testid": "enroll-now-text", text: Hosts.ENROLL_NOW_NOTICE }),
        el("p", { "class": "note", text: pending.label + " (" + Hosts.hostLabel(pending.host) + ", " +
          pending.session_id + ")" }),
        el("div", { "class": "row" }, [
          button("enroll-now-yes", Hosts.ENROLL_NOW, confirmed, "btn warnbtn"),
          button("enroll-now-no", "Cancel", function () { macConfirmation(null); }, "btn quiet")
        ])
      ]);
    }

    function piActionsAllowed() { return o.paired() && o.online() && !$("settings").hidden; }

    function piUnenrollDetails(t) {
      if (!state || !t || Hosts.unenrollHosts(t, state).indexOf(Logic.PI) === -1) return null;
      var dependents = Logic.piDependents(state, t.session_id).sort(function (a, b) {
        return a.session_id.localeCompare(b.session_id);
      });
      // Ignore poll version, activity and replies. Only evidence the warning depends on must stay the same.
      var signature = JSON.stringify([state.epoch, t.host, t.session_id, t.label, t.enrolled, t.enrolled_on_two_hosts,
        t.generation, t.launch_id, t.registration === "none", dependents.map(function (d) {
          return [d.session_id, d.label, d.generation];
        })]);
      return { key: Logic.keyOf(t), signature: signature, dependents: dependents,
        rootName: Logic.keptName(state, t.session_id) };
    }

    function stillPiDetails(p) {
      var current = piUnenrollDetails(p && Logic.findTarget(state, p.key));
      return o.paired() && o.online() && current && current.signature === p.signature;
    }

    function piUnenrollButton(t, testid, text) {
      var p = piUnenrollDetails(t);
      var b = button(testid, text, function () {
        if (!p || !stillPiDetails(p)) return;
        if (!p.dependents.length) {
          edit("unenroll", Logic.PI, p.key.session_id, "settings-note");
          return;
        }
        if ($("settings").hidden) return;
        piConfirmation = Object.assign({ serial: ++confirmationSerial }, p);
        renderPiConfirmation();
        $("unenroll-confirm").querySelectorAll("[data-pi-cancel]")[0].focus();
      });
      // Stable markup must keep a handler only while its evidence is the same.
      if (p) b.setAttribute("data-dependencies", p.signature);
      return b;
    }

    function cancelPiConfirmation() {
      piConfirmation = null;
      renderPiConfirmation();
    }

    function renderPiConfirmation() {
      var host = $("unenroll-confirm");
      var p = piConfirmation, fresh = doc.createElement("div");
      if (p) {
        var cancel = button("pi-unenroll-no", "Cancel", function () { if (p === piConfirmation) cancelPiConfirmation(); }, "btn quiet");
        cancel.setAttribute("data-pi-cancel", "");
        var names = p.dependents.map(function (d) { return Logic.keptName(state, d.session_id); });
        fresh.appendChild(el("div", { "class": "confirm", "data-testid": "pi-unenroll-confirm", "data-confirmation": p.serial }, [
          el("p", { text: "Unenroll kept session " + p.rootName + "? The desk will stop routing to " + names.join(", ") +
            ". If " + p.rootName + " is still kept, its next launch will be without desk flags." }),
          el("div", { "class": "row" }, [
            button("pi-unenroll-yes", "Unenroll kept session", function () {
              if (p !== piConfirmation) return;
              cancelPiConfirmation();
              if (stillPiDetails(p)) edit("unenroll", Logic.PI, p.key.session_id, "settings-note",
                p.dependents.map(function (d) { return d.session_id; }));
              else $("settings-note").textContent = "Unenroll confirmation closed because the session or its dependencies changed, or the desk went offline. Review and try again.";
            }, "btn warnbtn"),
            cancel
          ])
        ]));
      }
      Stable.replaceIfChanged(host, fresh);
    }

    function renderCleanup() {
      var all = state ? state.targets : [];
      var pi = all.filter(function (t) { return t.host === Logic.PI && t.enrolled && !t.enrolled_on_two_hosts; });
      var rows = pi.filter(function (t) { return t.registration === "none"; });
      var cap = state && state.pi_enrollment_cap;
      var conflicts = all.some(function (t) { return t.enrolled_on_two_hosts; });
      var count = pi.length + (Number.isInteger(cap) ? " of " + cap : "") + " Pi enrollment slots used";
      $("pi-enrollment-count").textContent = count + (conflicts ? " (conflicting entries not counted)." : ".");
      $("pi-cleanup").hidden = !rows.length && !Number.isInteger(cap);
      var list = doc.createElement("ul");
      rows.forEach(function (t) {
        var required = Logic.piDependents(state, t.session_id);
        var text = Logic.keptName(state, t.session_id);
        if (required.length) text += " — kept; required by " + required.map(function (d) {
          return Logic.keptName(state, d.session_id);
        }).join(", ");
        list.appendChild(el("li", { "data-session": t.session_id }, [el("span", { text: text }),
          piUnenrollButton(t, "pi-cleanup-unenroll", "Unenroll")]));
      });
      Stable.replaceIfChanged($("pi-cleanup-list"), list);
    }

    function renderTargets(list) {
      (state ? state.targets : []).forEach(function (t) {
        var label = (t.label || t.session_id) + " (" + t.session_id + ")";
        var kind = Logic.piTargetKind(t, state);
        if (kind) label += " — " + kind;
        var row = el("li", { "data-host": t.host, "data-session": t.session_id }, [o.hostBadge(t.host),
          el("span", { text: label })]);
        var from = Hosts.unenrollHosts(t, state);
        from.forEach(function (host) {
          var text = from.length > 1 ? "Unenroll on " + Hosts.hostLabel(host) : "Unenroll";
          row.appendChild(host === Logic.PI ? piUnenrollButton(t, "unenroll-btn", text) :
            button("unenroll-btn", text, function () { edit("unenroll", host, t.session_id, "settings-note"); }));
        });
        if (!from.length) {
          row.appendChild(button("enroll-btn", Hosts.isMac(t.host) ? Hosts.ENROLL_NOW : "Enroll", function () {
            enroll(t.host, t.session_id, t.label, "form");
          }));
        }
        list.appendChild(row);
      });
    }

    function renderCandidates() {
      var list = doc.createElement("ul");
      var shown = Hosts.candidates(state);
      shown.forEach(function (c) {
        var item = el("li", { "data-testid": "candidate", "data-host": c.host, "data-session": c.session_id }, [
          o.hostBadge(c.host),
          el("span", { "class": "name", text: (c.label || c.session_id) + " (" + c.session_id.slice(0, 8) + ")" }),
          el("span", { "class": "folder", text: c.folder || "" })
        ]);
        if (pending && pending.from === "candidate" && Logic.sameTarget(pending, c)) item.appendChild(confirmBox());
        else item.appendChild(button("enroll-now", Hosts.ENROLL_NOW, function () {
          enroll(c.host, c.session_id, c.label, "candidate");
        }, "btn primary"));
        list.appendChild(item);
      });
      Stable.replaceIfChanged($("candidate-list"), list);
      // Kept up while its note says how the last Enroll now went, though
      // that candidate has left the list.
      $("candidates").hidden = !shown.length && !$("candidates-note").textContent;
    }

    // The typed form's host choice: `pi` and the hosts in `links`, keeping
    // the one chosen while it is still offered.
    function renderHostChoice() {
      var select = $("enroll-host");
      var chosen = select.value;
      var choices = Hosts.hostChoices(state);
      var fresh = doc.createElement("select");
      choices.forEach(function (host) { fresh.appendChild(el("option", { value: host, text: Hosts.hostLabel(host) })); });
      Stable.replaceIfChanged(select, fresh);
      select.value = choices.indexOf(chosen) === -1 ? Logic.PI : chosen;
    }

    function render(next) {
      if (state && next && state.epoch !== next.epoch) {
        listRequest = null;
        recoveries = [];
      }
      state = next;
      if (piConfirmation && !stillPiDetails(piConfirmation)) {
        piConfirmation = null;
        $("settings-note").textContent = "Unenroll confirmation closed because the session or its dependencies changed, or the desk went offline. Review and try again.";
      }
      renderPiConfirmation();
      renderCleanup();
      renderRecoveries();
      // A candidate's confirmation lasts only while the hub still lists it.
      if (pending && pending.from === "candidate" &&
          !Hosts.candidates(state).some(function (c) { return Logic.sameTarget(c, pending); })) pending = null;
      var list = doc.createElement("ul"), confirm = doc.createElement("div");
      renderTargets(list);
      Stable.replaceIfChanged($("enroll-list"), list);
      renderCandidates();
      renderHostChoice();
      if (pending && pending.from === "form") confirm.appendChild(confirmBox());
      Stable.replaceIfChanged($("enroll-form-confirm"), confirm);
    }

    // The Pi's kept sessions that can be enrolled, asked of the hub on demand
    // (opening Settings, Refresh, never the state loop) and only while the
    // page is paired and activated. An answer from before a reset is dropped
    // by `era`, like an edit's.
    var listed = [];
    var listRequest = null;
    var recoveries = [], enrollingRecovery = new Set();
    // Bumps on a successful Enroll, so a list asked before it, which may
    // still list the row, is dropped. Not `era`: that would also drop the
    // answers of other Enrolls still in flight.
    var enrolled = 0;

    function recoveryKey(r) { return r.launch_id + ":" + r.session_id; }

    function visibleRecoveries() {
      if (!piActionsAllowed() || !state) return [];
      return recoveries.filter(function (r) {
        var launch = Logic.findTarget(state, { host: Logic.PI, session_id: r.launch_id });
        return launch && launch.enrolled && !launch.enrolled_on_two_hosts && launch.registration === "none" &&
          !Logic.piDependents(state, r.launch_id).length && !state.targets.some(function (t) {
            return t.session_id === r.session_id && (t.enrolled || t.enrolled_on_two_hosts);
          });
      });
    }

    function renderRecoveries() {
      var list = doc.createElement("ul"), shown = visibleRecoveries();
      shown.forEach(function (r) {
        var key = recoveryKey(r);
        var b = button("recovery-enroll", "Enroll temporary conversation", function () {
          if (enrollingRecovery.has(key) || !visibleRecoveries().some(function (current) {
            return recoveryKey(current) === key;
          })) return;
          enrollingRecovery.add(key);
          enrollListed(r.session_id, b, key);
          renderRecoveries();
        });
        if (enrollingRecovery.has(key)) b.setAttribute("disabled", "disabled");
        list.appendChild(el("li", { "data-testid": "recovery-row", "data-session": r.session_id }, [
          el("span", { text: r.session_id + " — temporary; restart returns to " + Logic.keptName(state, r.launch_id) }), b
        ]));
      });
      Stable.replaceIfChanged($("recovery-list"), list);
      $("recoveries").hidden = !shown.length;
    }

    function renderListed(problem) {
      var list = $("session-list");
      empty(list);
      listed.forEach(function (s) {
        var row = el("li", { "data-testid": "session-row", "data-session": s.session_id }, [
          el("span", { "class": "name", text: s.label || s.session_id }),
          el("span", { "class": "folder", text: s.cwd || "" })
        ]);
        var b = button("session-enroll", "Enroll", function () { enrollListed(s.session_id, b); });
        row.appendChild(b);
        list.appendChild(row);
      });
      $("session-list-error").textContent = problem || "";
      $("session-list-empty").textContent = Hosts.SESSIONS_EMPTY;
      $("session-list-empty").hidden = !!problem || listed.length > 0;
    }

    // Every successful Pi enrollment, from the list or the typed form: a list
    // answer requested before it is stale, and the row goes.
    function piEnrolled(sessionId) {
      enrolled++;
      listed = listed.filter(function (s) { return s.session_id !== sessionId; });
      recoveries = recoveries.filter(function (r) { return r.session_id !== sessionId; });
      renderRecoveries();
      renderListed($("session-list-error").textContent);
    }

    function listAnswered(r) {
      var problem = Hosts.sessionsProblem(r);
      listed = problem ? [] : r.data.sessions;
      var suggestions = r && r.status === 200 && r.data && r.data.recoveries;
      recoveries = Array.isArray(suggestions) ? suggestions.filter(function (s) {
        return s && typeof s.session_id === "string" && typeof s.launch_id === "string" && s.session_id !== s.launch_id;
      }) : [];
      renderListed(problem);
      renderRecoveries();
    }

    function loadListed() {
      if (listRequest) return;
      var request = listRequest = {}, asked = enrolled;
      $("session-list-note").textContent = "";
      recoveries = [];
      renderRecoveries();
      function done(r) {
        if (listRequest !== request) return;
        listRequest = null;
        if (asked !== enrolled) return;
        listAnswered(r);
      }
      o.api("GET", Hosts.SESSIONS_PATH).then(done, function () { done(null); });
    }

    // Enrolling goes through the existing enroll route, as the typed form does.
    function enrollListed(sessionId, btn, recovery) {
      var mine = era;
      var req = Hosts.enrollRequest("enroll", Logic.PI, sessionId);
      btn.disabled = true;
      function said(r) {
        if (mine !== era) return;
        if (recovery) enrollingRecovery.delete(recovery);
        var ok = !!r && r.status === 200;
        if (ok) piEnrolled(sessionId);
        $("session-list-note").textContent = ok ? (recovery ? "Enrolled. Select the temporary conversation in Targets once it registers." :
          Hosts.LISTED_ENROLLED) : Hosts.enrollOutcome(r, "enroll", Logic.PI);
        renderListed($("session-list-error").textContent);
        renderRecoveries();
      }
      o.api("POST", req.path, req.body).then(said, function () { said(null); });
    }

    // Called when Settings opens, when the page is activated and by Refresh.
    function sessionsWanted() {
      var on = o.paired();
      $("session-list-area").hidden = !on;
      if (on && !$("settings").hidden) loadListed();
      else cancelPiConfirmation();
    }

    function submitted() {
      var id = $("enroll-input").value.trim();
      if (!id || !o.paired()) return;
      enroll($("enroll-host").value || Logic.PI, id, null, "form");
      $("enroll-input").value = "";
    }

    // A new pairing starts clean: no confirmation, note or answer from before.
    function reset() {
      era++;
      pending = null;
      $("settings-note").textContent = "";
      $("candidates-note").textContent = "";
      listed = [];
      recoveries = [];
      enrollingRecovery.clear();
      listRequest = null;
      cancelPiConfirmation();
      $("session-list-note").textContent = "";
      $("session-list-area").hidden = true;
      renderListed("");
      render(null);
    }

    $("enroll-form").addEventListener("submit", function (e) { e.preventDefault(); submitted(); });
    $("session-refresh").addEventListener("click", sessionsWanted);
    return { render: render, reset: reset, sessionsWanted: sessionsWanted, cancelPiConfirmation: cancelPiConfirmation,
      confirming: function () { return !!(pending || piConfirmation); } };
  }

  root.DeskEnrollView = { create: create };
})(typeof window !== "undefined" ? window : globalThis);
