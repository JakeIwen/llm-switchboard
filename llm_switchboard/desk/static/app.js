// Voice desk tablet page. No build step; CSP is default-src 'self', so no
// inline script or style. Server and user text only ever goes through
// textContent. The bearer token lives only in page_session.js's closure.
(function () {
  "use strict";

  var Rule = window.DeskTextRule;
  var Logic = window.DeskLogic;
  var Hosts = window.DeskHosts;
  var Terminal = window.DeskTerminalLogic;
  var ANSWERED = window.DeskConversationLogic.REQUEST_STATE.ANSWERED;
  var TEST_TEXT = 'Desk test: reply with "desk OK" and nothing else.';
  var POLL_ABORT_MS = 35000;
  var Activity = window.DeskActivityView, Stable = window.DeskStableDom;
  var activity = Activity.create(document, POLL_ABORT_MS);
  var SEND_DEADLINE_MS = 20000;
  var CLEAR_DEADLINE_MS = 20000;
  var BUSY_NOTE = "This target is busy.";

  var pairing = null; // page_session.js: the lock, the token and its activation, created in wire()
  var state = null; // last good /state body
  var selected = null; // {host, session_id}: the target on screen (desk_logic.js, keyOf)
  var requireSelection = false; // a vanished selection never silently moves to another conversation
  var clearFrozen = null; // {session_id, lock_id, request_id} while the confirmation is open
  var sentRequestId = null; // request whose "waiting" result is on screen
  var pollSeq = 0; // counts state requests as they start
  var sentAckSeq = null; // pollSeq when the send was acknowledged
  var sentAckVersion = null; // version of the fresh snapshot fetched after the send ack
  var compose = freshCompose();
  var draftRevision = 0; // edits and new tickets invalidate the command that could clear this draft
  // The opts of each tapped send POST not yet settled, kept apart from
  // `compose`, which a target change replaces while the POST is still out:
  // Start waits for them, and a 412 on another call keeps the page for them.
  var tapSendCalls = [];
  // What a 412's decision counts of the tap sends, whatever the selection,
  // the compose, the pairing or the result on screen since: each request id
  // handed off until a snapshot lists it answered, the one outcome this page
  // can learn of it (listed unknown, or no longer listed, is no outcome),
  // and whether a delivery was ever unknown, which nothing settles.
  var tapHandedOff = [];
  var tapUnknown = false;
  var retirement = null; // page_retire.js: a 412's one-way retirement, created in wire()
  var startup = null; // startup.js's blocked-session view, created in wire()
  var linkView = null; // link_view.js: the Mac link's lines and host badges, created in wire()
  var enrollView = null; // enroll_view.js: enrollment, candidates and Enroll now, created in wire()
  var conv = null, convView = null; // conversation.js's controller and conversation_view.js, created in wire()
  var drive = null, clearCalls = 0, clearUnknown = false;
  var listener = null, renderListener = null;
  var audio = null; // page_audio.js: reply speech, Play and one-shot Dictate, created in wire()
  var commands = null, terminalView = null; // terminal_commands.js and terminal_view.js, created in wire()

  function $(id) { return document.getElementById(id); }

  function freshCompose() {
    // dest is frozen when typing or dictation starts; seq invalidates
    // in-flight ticket responses after a void.
    return { dest: null, ticket: null, ticketPending: false, phase: "edit", seq: (compose ? compose.seq : 0) + 1 };
  }

  var el = Stable.element.bind(null, document), clear = Stable.clear;

  // ---- HTTP ---------------------------------------------------------------

  // hub_api.js: every call the page makes, resolving {status, data}.
  var api = window.DeskHubApi.create({
    credential: function (opts) { return pairing.credential(opts); }, session: function () { return pairing.session(); },
    onStatus: statusArrived, retired: function () { return retirement.retired(); },
    onBodyLost: bodyLost
  });

  // Every status line the hub sends, on any call, the moment it arrives:
  // first the conversation's gate (conversation.js, hubStatus), whichever
  // call it answers and whether or not its caller still wants it; then a
  // 401 on any protected request drops the token and returns to pairing,
  // only while that token is the one the call carried (`sent`).
  function statusArrived(status, opts, startedIn, sent) {
    // A 412 on a call of the current token: this load's activation was
    // replaced (a hub restart, a newer load). Decided and silenced first.
    if (status === 412 && opts.auth !== false && startedIn === pairing.session()) retirement.retire(opts);
    var refused = status === 401 && opts.auth !== false;
    if (refused && startedIn === pairing.session() && pairing.carries(sent)) return batch(function () {
      drive.purge();
      try { conv.hubStatus(status, opts.call); } catch (e) { pageFault(e); }
      dropToken("The hub no longer accepts this tablet.");
    });
    try { conv.hubStatus(status, opts.call, refused); } catch (e) { pageFault(e); }
  }

  // A 200 whose body never arrived, on any call: the conversation's one
  // entry for it (conversation.js, bodyLost), before the caller's own code
  // and whether or not that caller still wants the answer.
  function bodyLost() {
    try { conv.bodyLost(); } catch (e) { pageFault(e); }
  }

  function errorText(r) {
    return (r.data && r.data.error) ? r.data.error : "HTTP " + r.status;
  }

  // ---- Pairing ------------------------------------------------------------

  function dropToken(reason) {
    activity.clear();
    state = null;
    batch(function () {
      commands.forget(); // clear the old pairing's records before dropping its storage scope
      pairing.drop();
      conv.unpaired();
      voidCompose(null);
      audio.stopSpeaking();
      // A new pairing starts clean: no old draft, target, result or settings.
      selected = null;
      requireSelection = false;
      clearFrozen = null;
      sentRequestId = null;
      audio.forgetReplies();
      $("draft").value = "";
      $("interim").textContent = "";
      hideResult();
      enrollView.reset();
      $("desk").hidden = true;
      startup.stop();
      $("banner-sends").hidden = true;
      $("banner-lock-store").hidden = true;
      $("banner-token-store").hidden = true;
      // Nothing the hub sent stays in the page, hidden or not.
      ["detail-title", "detail-folder", "detail-badge", "detail-host", "detail-hint", "clear-text", "review-dest", "review-text", "replies",
        "banner-lock-store"]
        .forEach(function (id) { $(id).textContent = ""; });
    });
    setConn("offline", "Not paired");
    pairing.startPairing(reason);
  }

  // ---- State loop ---------------------------------------------------------

  function setConn(kind, text) {
    var node = $("conn");
    node.setAttribute("data-state", kind);
    node.textContent = text;
    if (kind !== "online") enrollView.cancelPiConfirmation();
  }

  function startStateLoop() {
    var mySession = pairing.session();
    var failures = 0;
    setConn("connecting", "Connecting");
    function once() {
      if (mySession !== pairing.session() || !pairing.active() || retirement.retired()) return;
      var ctl = new AbortController();
      var timer = setTimeout(function () { ctl.abort(); }, POLL_ABORT_MS);
      var startSeq = ++pollSeq, poll = activity.request();
      var path = "/desk/api/state" + (state && !poll.immediate ? "?after=" + encodeURIComponent(state.version) : "");
      api("GET", path, undefined, { signal: ctl.signal }).then(function (r) {
        clearTimeout(timer);
        if (mySession !== pairing.session()) return snapshotAside(r, mySession);
        tokenStoreBanner(r);
        if (r.status === 200 && r.data) {
          failures = 0;
          setConn("online", "Connected");
          activity.received(poll, ctl.signal.aborted);
          try { applyState(r.data, startSeq); } catch (e) { pageFault(e); }
          once();
        } else {
          // Any other status was the gate's, at its status line, and a lost
          // body bodyLost's; a 200 whose body holds no snapshot silences here.
          if (r.status === 200) conv.snapshot(null);
          retry();
        }
      }, function () {
        clearTimeout(timer);
        retry();
      });
    }
    function retry() {
      if (mySession !== pairing.session()) return;
      activity.invalidate();
      failures++;
      setConn("offline", "Disconnected, retrying");
      if (compose.phase === "edit" || compose.phase === "review") {
        voidCompose("Disconnected: the review was discarded.");
      }
      setTimeout(once, Math.min(10000, 500 * Math.pow(2, failures)));
    }
    once();
  }

  // The hub's token store can't be read: every protected call is answered
  // 503 and the token is kept; the banner says so until a snapshot comes.
  function tokenStoreBanner(r) {
    var text = pairing.storeText(r);
    $("banner-token-store").textContent = text || "";
    $("banner-token-store").hidden = !text;
    if (text) drive.render();
  }

  // A 200 to a state request outside the poll's own path (the tap flow's
  // refresh, an earlier pairing's poll) still reaches the controller, which
  // takes one from an earlier pairing only for what it silences; the page's
  // own state never takes it.
  function snapshotAside(r, askedIn) {
    if (r.status !== 200) return;
    var from = window.DeskConversation.SNAPSHOT_FROM;
    try { conv.snapshot(r.data, askedIn === pairing.session() ? from.FETCHED : from.EARLIER_PAIRING); } catch (e) { pageFault(e); }
  }

  // A fault in the page's own handling of a snapshot is shown, and polling
  // goes on: the next poll waits on the version already stored, so a fault
  // that repeats can't spin, and the next good snapshot shows Connected again.
  function pageFault(e) {
    activity.invalidate();
    setConn("fault", "Page error; reload if this stays");
    if (window.console) window.console.error(e);
  }

  // Everything that depends on the snapshot is reconciled before anything
  // can render it; the speech and the controller's snapshot come after, and
  // the renders they ask for wait for the batch's one render.
  function applyState(next, startSeq) {
    if (retirement.retired()) return;
    batch(function () {
      runAll([
        function () { reconcile(next, startSeq); },
        function () { audio.repliesArrived(next, selected, drive.showing(), drive.enqueue); },
        function () { conv.snapshot(next); },
        function () { audio.pruneReplies(next.requests); drive.reconcile(next); }
      ]);
    });
  }

  // The page state the snapshot decides. Renders nothing, speaks nothing.
  function reconcile(next, startSeq) {
    var epochChanged = state && state.epoch !== next.epoch, oldTarget = findTarget(selected);
    state = next;
    $("banner-sends").hidden = next.sends_enabled !== false;
    var lockErr = $("banner-lock-store");
    lockErr.hidden = !next.lock_store_error;
    lockErr.textContent = next.lock_store_error
      ? "Lock store error: " + String(next.lock_store_error) + ". Sends are refused."
      : "";
    var t = findTarget(selected);
    if (selected && (!t || (oldTarget && oldTarget.launch_id !== t.launch_id))) {
      requireSelection = true;
      changeSelection(null);
    } else if (!selected && !requireSelection && next.targets.length === 1 && !next.targets[0].launch_id) {
      changeSelection(Logic.keyOf(next.targets[0]));
    }
    if (epochChanged) voidCompose("The hub restarted: the review was discarded.");
    else validateCompose();
    tapHandedOff = tapHandedOff.filter(function (id) {
      return !next.requests.some(function (rq) { return rq.request_id === id && rq.state === ANSWERED; });
    });
    expireWaitingResult(next, startSeq);
    if (clearFrozen && !Logic.clearStillValid(clearFrozen, findTarget(clearFrozen))) clearFrozen = null;
  }

  // "Delivered, waiting" must not outlive the wait.
  function expireWaitingResult(next, startSeq) {
    if (!sentRequestId) return;
    // Gone from history (aged out before this tab saw the end) is as final as answered.
    if (Logic.waitingOver(sentRequestId, next, sentAckVersion, startSeq, sentAckSeq)) {
      sentAckVersion = null;
      sentAckSeq = null;
      sentRequestId = null;
      if (compose.phase === "done") compose = freshCompose();
      hideResult();
    }
  }

  // key: {host, session_id}; a target that moved to another host is another target.
  function findTarget(key) { return Logic.findTarget(state, key); }

  // The conversation controller and Start's checks name a target by its id
  // alone; the selection is cleared before the id's host can change under it.
  function selectedSessionId() { return selected ? selected.session_id : null; }

  // ---- Target display -----------------------------------------------------

  function folderOf(t) { return t.cwd || ""; }

  // ---- Rendering ----------------------------------------------------------
  //
  // A render shows one consistent page. While a batch changes several pieces
  // of page state (a snapshot applied, a target selected, the token dropped),
  // a render asked for in between, such as the controller's onChange from
  // track() or snapshot(), waits, and the batch renders once at its end.
  var held = 0;

  function batch(fn) {
    held++;
    try { fn(); } finally {
      held--;
      if (!held) render();
    }
  }

  // Every step runs even when an earlier one throws, so one fault can't keep
  // the rest (the controller's snapshot above all) from running; the first
  // fault is thrown after.
  function runAll(steps) {
    var fault = null;
    steps.forEach(function (step) { try { step(); } catch (e) { if (!fault) fault = e; } });
    if (fault) throw fault;
  }

  function render() {
    if (held) return;
    runAll([renderListener, audio.renderPlayback, renderTargets, renderDetail, function () { terminalView.render(commands.ops()); },
      function () { enrollView.render(state); }, function () { linkView.render(state); },
      function () { convView.render(conv.view(), startBlocker(), state, activityFresh); }, drive.render]);
  }

  // The controller's onChange and page_audio's changed: a fault in the
  // page's render is the page's, shown like a snapshot fault, and never
  // thrown into the steps that asked for it (track() before a speak(), a
  // fetch's answer, a dictation stopped on the way to a send's result).
  function renderForController() {
    try { render(); } catch (e) { pageFault(e); }
  }

  function activityFresh() {
    return activity.fresh() && !retirement.retired() && $("conn").getAttribute("data-state") === "online";
  }

  function renderTargets() {
    var list = $("targets");
    var fresh = document.createElement("ul");
    var targets = state ? state.targets : [];
    $("targets-empty").hidden = targets.length > 0;
    targets.forEach(function (t) {
      var badge = Logic.badgeFor(t), chip = el("span", { "class": "activity" });
      Activity.write(chip);
      var btn = el("button", { type: "button", "class": "target", "data-testid": "target", "data-session": t.session_id,
        "data-host": t.host }, [
        el("span", { "class": "name", text: t.label || t.session_id }),
        el("span", { "class": "folder", text: folderOf(t) }),
        linkView.hostBadge(t.host),
        el("span", { "class": "badge", "data-tone": badge.tone, text: badge.text }), chip
      ]);
      if (Logic.sameTarget(t, selected)) btn.setAttribute("aria-current", "true");
      var kind = Logic.piTargetKind(t, state);
      if (kind) btn.appendChild(el("span", { "class": "badge", text: kind }));
      btn.addEventListener("click", function () { if (findTarget(t)) batch(function () { changeSelection(Logic.keyOf(t)); }); });
      fresh.appendChild(el("li", {}, [btn]));
    });
    Stable.replaceIfChanged(list, fresh);
    var show = activityFresh();
    Array.prototype.forEach.call(list.querySelectorAll("[data-activity]"), function (chip, index) {
      Activity.write(chip, targets[index], show);
    });
  }

  function changeSelection(key) {
    if (Logic.sameTarget(key, selected)) return;
    // Invalidate the interaction, not the unresolved delivery ledger.
    var wasSelected = !!findTarget(selected);
    selected = key;
    draftRevision++;
    $("draft").value = "";
    $("interim").textContent = "";
    $("review-text").textContent = "";
    clearFrozen = sentRequestId = null;
    hideResult();
    runAll([function () { voidCompose(null); }, function () { conv.targetSelected(null); },
      function () { if (wasSelected) audio.stopSpeaking(); }]);
  }

  function renderDetail() {
    var t = findTarget(selected);
    $("detail").hidden = !t;
    $("pick-note").hidden = !!t;
    if (!t) return;
    var badge = Logic.badgeFor(t);
    $("detail-title").textContent = t.label || t.session_id;
    $("detail-folder").textContent = folderOf(t);
    Activity.write($("detail-activity"), t, activityFresh());
    var b = $("detail-badge");
    b.textContent = badge.text;
    b.setAttribute("data-tone", badge.tone);
    $("detail-host").textContent = Hosts.hostLabel(t.host);
    var hint = t.host === Logic.PI ? Logic.piHint(t, state) : Hosts.macHint(t, state);
    $("detail-hint").hidden = !hint;
    $("detail-hint").textContent = hint;

    $("clear-area").hidden = !t.lock;
    // Shown only while the target still shows the lock it names, whatever
    // the order the page's state was updated in.
    var confirm = Logic.clearStillValid(clearFrozen, t) ? clearFrozen : null;
    $("clear-confirm").hidden = !confirm;
    $("clear-btn").hidden = !!confirm;
    if (confirm) {
      $("clear-text").textContent =
        "Only clear if you checked the session and the earlier request is finished or lost. Lock " +
        confirm.lock_id + " for request " + confirm.request_id + ", since " +
        Logic.formatTime(t.lock.since) + ".";
    }

    var composable = Logic.canCompose(t);
    var editing = compose.phase === "edit";
    var busy = compose.phase === "sending" || conv.holds();
    // While Dictate listens only its words may change the draft (Test
    // rewrites it), so a late sound can undo them without losing typing.
    var dictating = audio.dictating();
    $("draft").disabled = !composable || busy || dictating;
    // A running dictation keeps its Stop; one that can't start says why.
    var unheard = dictating ? null : audio.dictateBlocker();
    $("dictate").disabled = !composable || busy || !!unheard;
    $("dictate-why").hidden = !unheard || !composable || !audio.speechInputAvailable();
    $("dictate-why").textContent = unheard ? "Dictate is unavailable: " + unheard + "." : "";
    $("test-btn").disabled = !composable || busy || dictating;
    $("review-btn").disabled = !composable || busy;
    $("dictate").textContent = dictating ? "Stop" : "Dictate";
    $("dictate").hidden = !audio.speechInputAvailable();
    var noteNode = $("compose-note");
    if (t.lock) {
      if (!noteNode.textContent) noteNode.textContent = BUSY_NOTE;
    } else if (noteNode.textContent === BUSY_NOTE) {
      noteNode.textContent = "";
    }
    if (!composable && !t.lock && editing) noteNode.textContent = "This target is not available for sends.";
    renderReview();
    audio.renderReplies(t, state.requests);
  }

  // ---- Compose / review ---------------------------------------------------

  function setNote(text) { $("compose-note").textContent = text || ""; }

  function hideResult() {
    clearUnknown = false;
    var r = $("send-result");
    r.hidden = true;
    r.textContent = "";
  }

  function showResult(text, tone, unknownClear) {
    clearUnknown = !!unknownClear;
    var r = $("send-result");
    r.hidden = false;
    r.textContent = text;
    r.setAttribute("data-tone", tone || "");
  }

  // Drops the frozen destination and ticket. Keeps the draft text so it can
  // be reviewed again against a fresh destination.
  function voidCompose(reason) {
    compose = freshCompose();
    $("review").hidden = true;
    setNote(reason || "");
    audio.stopDictation();
  }

  function validateCompose() {
    if (!compose.dest || (compose.phase !== "edit" && compose.phase !== "review")) return;
    var d = compose.dest;
    var t = findTarget(d);
    if (state.epoch !== d.epoch) return voidCompose("The hub restarted: the review was discarded.");
    if (!t) return voidCompose("The target went away: the review was discarded.");
    if (t.generation !== d.generation) return voidCompose("The target reconnected: the review was discarded.");
    if (!Logic.canCompose(t)) return voidCompose("The target changed state: the review was discarded.");
  }

  // Freeze destination and ask for a ticket; the first typed or dictated
  // character, Review, or Test calls this.
  function freezeDestination() {
    if (compose.dest) return true;
    var t = findTarget(selected);
    if (!Logic.canCompose(t) || !state) return false;
    var dest = Logic.destinationOf(t, state.epoch);
    draftRevision++;
    compose.dest = dest;
    compose.ticketPending = true;
    var seq = compose.seq;
    // The hub refuses the ticket unless the target is still on this host ("wrong host").
    api("POST", "/desk/api/ticket", { session_id: dest.session_id, generation: dest.generation, epoch: dest.epoch,
      host: dest.host })
      .then(function (r) {
        if (seq !== compose.seq) return;
        compose.ticketPending = false;
        if (r.status === 200 && r.data && r.data.ticket) {
          compose.ticket = r.data.ticket;
        } else {
          voidCompose("No ticket: " + errorText(r));
        }
        render();
      }, function () {
        if (seq !== compose.seq) return;
        voidCompose("No ticket: the hub could not be reached.");
        render();
      });
    return true;
  }

  function startReview(text) {
    // Dictation after this point would change the draft but not the review.
    audio.stopDictation();
    if (!freezeDestination()) return;
    draftRevision++;
    compose.phase = "review";
    compose.text = Rule.normalizeText(text);
    hideResult();
    render();
  }

  function renderReview() {
    var panel = $("review");
    var show = compose.dest && (compose.phase === "review" || compose.phase === "sending");
    panel.hidden = !show;
    if (!show) return;
    var dest = $("review-dest");
    clear(dest);
    [["To", compose.dest.label], ["Host", compose.dest.host], ["Session", compose.dest.session_id],
      ["Generation", String(compose.dest.generation)]].forEach(function (pair) {
      dest.appendChild(el("dt", { text: pair[0] }));
      dest.appendChild(el("dd", { text: pair[1] }));
    });
    $("review-text").textContent = compose.text;
    // A draft starting with "/" is a terminal command: its own lines, and Run command for Send.
    var command = Terminal.isCommandDraft(compose.text) ? Terminal.reviewOf(compose.text, compose.dest) : null;
    terminalView.review(command, compose.dest.label);
    var problem = command ? (command.mac ? null : command.problem) : Rule.checkText(compose.text);
    var wait = command && !problem && !command.mac ? Terminal.runBlocker(commands.ops(), Logic.keyOf(compose.dest)) : "";
    var off = command && state && state.commands_enabled === false ? Terminal.TEXT.COMMANDS_OFF : "";
    var p = $("review-problem");
    p.hidden = !problem && !wait && !off;
    p.textContent = problem ? Terminal.problemText(problem) : (wait || off);
    var sending = compose.phase === "sending";
    var ready = !problem && !wait && !off && !!compose.ticket && !compose.ticketPending && !!state &&
      state.sends_enabled === true && !state.lock_store_error && (!command || command.runnable);
    $("send-btn").hidden = !!(command && command.mac);
    $("send-btn").disabled = !ready || sending || conv.holds();
    $("send-btn").textContent = compose.ticketPending ? "Getting ticket..." : (sending ? "Sending..." :
      (command ? Terminal.TEXT.RUN : "Send"));
    $("edit-btn").disabled = sending;
    $("discard-btn").disabled = sending;
  }

  // Run command: the op is recorded as unresolved before its POST (terminal_commands.js);
  // the ticket is spent, the draft stays until the op says `ran`.
  function doRunCommand() {
    var review = Terminal.reviewOf(compose.text, compose.dest), dest = compose.dest;
    if (!review.runnable) return;
    var started = commands.run({ ticket: compose.ticket, text: compose.text, key: Logic.keyOf(dest), label: dest.label,
      generation: dest.generation, draftRevision: draftRevision });
    if (started.refused) { setNote(started.refused); return render(); }
    voidCompose(null);
    hideResult();
    render();
  }

  // A command that ran empties the draft it came from, if that draft is still on screen.
  function commandRan(op) {
    if (op.draftRevision === draftRevision && Rule.normalizeText($("draft").value) === op.text) {
      $("draft").value = "";
    }
    render();
  }

  function doSend() {
    if (compose.phase !== "review" || !compose.ticket) return;
    if (Terminal.isCommandDraft(compose.text)) return doRunCommand();
    var text = compose.text;
    if (Rule.checkText(text)) return;
    var seq = compose.seq;
    var ticket = compose.ticket, label = compose.dest.label, era = pairing.session();
    compose.phase = "sending";
    render();
    var ctl = new AbortController();
    var timer = setTimeout(function () { ctl.abort(); }, SEND_DEADLINE_MS);
    var call = { signal: ctl.signal };
    tapSendCalls.push(call);
    function settled(r) {
      clearTimeout(timer);
      tapSendCalls.splice(tapSendCalls.indexOf(call), 1);
      var result = Logic.classifySend(r);
      if (result.outcome === "handed_off") tapHandedOff.push(result.request_id);
      if (result.outcome === "unknown") tapUnknown = true;
      if (era === pairing.session()) drive.remember(result, label);
      if (seq !== compose.seq || compose.phase !== "sending") return render();
      settleSend(result);
    }
    api("POST", "/desk/api/send", { ticket: ticket, text: text }, call)
      .then(settled, function () { settled(null); });
  }

  // A fresh snapshot (no `after`) so a request evicted before this tab's next
  // poll still settles the banner.
  function refreshAfterSend(requestId) {
    var mySession = pairing.session(), askedFor = selected;
    pollSeq++;
    api("GET", "/desk/api/state", undefined, {}).then(function (r) {
      // The refresh can inform its own target, never the next selection.
      if (askedFor === selected || mySession !== pairing.session()) snapshotAside(r, mySession);
      if (mySession !== pairing.session() || sentRequestId !== requestId || r.status !== 200 || !r.data) return;
      sentAckVersion = r.data.version;
      expireWaitingResult(r.data);
    }, function () { /* the first poll started after the ack decides */ });
  }

  // Shows exactly what the hub said. Unknown is never retried.
  function settleSend(result) {
    audio.stopDictation();
    if (result.outcome === "handed_off") { sentRequestId = result.request_id; sentAckVersion = null; sentAckSeq = pollSeq; refreshAfterSend(result.request_id); }
    if (result.outcome === "handed_off" || result.outcome === "answered") $("draft").value = "";
    if (result.outcome === "unknown") {
      compose = freshCompose();
      compose.phase = "unknown";
      $("review").hidden = true;
      showResult(result.text, result.tone);
      render();
    } else {
      finishSend(result.text, result.tone);
    }
  }

  function finishSend(text, tone) {
    compose = freshCompose();
    compose.phase = "done";
    $("review").hidden = true;
    showResult(text, tone);
    render();
  }

  function resetAfterResult() {
    if (compose.phase === "done" || compose.phase === "unknown") {
      compose = freshCompose();
      hideResult();
    }
  }

  // ---- Dictation ----------------------------------------------------------

  function toggleDictation() {
    if (audio.dictating()) { audio.stopDictation(); return; }
    // Checked again at the tap: the render may predate the latest sound.
    if (audio.dictateBlocker()) { render(); return; }
    resetAfterResult();
    if (compose.phase === "review") { compose.phase = "edit"; $("review").hidden = true; }
    if (!freezeDestination()) { setNote("This target is not available for sends."); return; }
    draftRevision++;
    audio.startDictation();
  }

  // ---- Conversation -------------------------------------------------------

  function startChecks() {
    return { recognizer: audio.speechInputAvailable(), voice: audio.voiceAvailable(),
      tapSending: tapSendCalls.length > 0, canStart: conv.canStart(), blocker: conv.blocker() };
  }

  function startBlocker() { return window.DeskConversationLogic.startBlocker(state, selectedSessionId(), startChecks()); }

  function drivePage() {
    var ack = startup.driveState();
    return { state: state, start: startChecks(), fresh: activityFresh(), paired: pairing.active(),
      storeError: !$("banner-token-store").hidden, waiting: ack.waiting,
      switches: { draft: !!$("draft").value, review: compose.phase === "review", dictating: audio.dictating(),
        settings: !$("settings").hidden, confirmation: !!clearFrozen || enrollView.confirming(), sending: !!tapSendCalls.length,
        clearing: !!clearCalls, acknowledging: ack.ack, clearUnknown: clearUnknown, ackUnknown: ack.unknown,
        sound: !audio.playback() && !conv.soundClear() } };
  }

  // A started conversation owns the target: the tap flow's review, ticket and dictation go.
  function startConversation() {
    if (retirement.retired()) return;
    batch(function () {
      if (!startBlocker() && conv.start(Logic.destinationOf(findTarget(selected), state.epoch))) voidCompose(null);
    });
  }

  // ---- Clear --------------------------------------------------------------

  function doClear() {
    // Submit only the pair the operator confirmed, never the current lock.
    var frozen = clearFrozen;
    var t = frozen ? findTarget(frozen) : null;
    if (!frozen || !Logic.clearStillValid(frozen, t)) {
      clearFrozen = null;
      render();
      return;
    }
    var askedFor = selected, era = pairing.session();
    clearFrozen = null;
    clearCalls++;
    render();
    var ctl = new AbortController();
    var timer = setTimeout(function () { ctl.abort(); }, CLEAR_DEADLINE_MS);
    function settled(r) {
      clearTimeout(timer);
      clearCalls--;
      if (era === pairing.session() && askedFor === selected) {
        if (ctl.signal.aborted || !r || (r.status === 200 && !r.data)) showResult("Clear result unknown: the hub could not be reached.", "warn", true);
        else if (r.status === 200) hideResult();
        else showResult("Not cleared: " + errorText(r) + ".", "bad");
      }
      render();
    }
    api("POST", "/desk/api/clear", { session_id: frozen.session_id, lock_id: frozen.lock_id }, { signal: ctl.signal })
      .then(settled, function () { settled(null); });
  }

  // ---- Settings -----------------------------------------------------------

  function setSettings(open) {
    $("settings").hidden = !open;
    $("settings-toggle").setAttribute("aria-expanded", String(open));
    enrollView.sessionsWanted();
    drive.render();
  }

  // A cleared conversation's panel points to Settings' "After /clear".
  function showAfterClear() {
    if (!pairing.started()) return;
    setSettings(true);
    var area = $("session-list-area");
    if (area.scrollIntoView) area.scrollIntoView();
  }

  // ---- Retirement (page_retire.js) ---------------------------------------

  // The tap compose's part of a 412's decision: a send POST in flight other
  // than the call the 412 answered, a hand-off whose wait no snapshot has
  // shown over (listed by one yet or not), or a delivery that was unknown.
  function tapUnresolved(opts) {
    return tapSendCalls.some(function (call) { return call !== opts; }) || tapHandedOff.length > 0 || tapUnknown;
  }

  // Local silence only: the hub is told nothing and the stored token stays.
  // What was on screen stays, out of reach of taps.
  function retireLocally() {
    drive.retire();
    activity.invalidate();
    batch(function () {
      conv.pageExit();
      audio.stopDictation();
      audio.stopSpeaking();
    });
    startup.halt();
    ["desk", "settings", "startup"].forEach(function (id) { $(id).inert = true; });
    setConn("offline", "Stopped");
  }

  // ---- Wiring -------------------------------------------------------------

  function wire() {
    var env = window.DeskConversation.browserEnv(window);
    listener = window.DeskStopListener.create(window, env, { changed: function (expired) { conv.listenerChanged(expired); },
      allowed: function () { return pairing.active() && !retirement.retired() && !conv.micOwned() && !audio.micOwned() && drive.foreground(); } });
    renderListener = listener.wire($);
    conv = window.DeskConversation.create({ api: api, env: env, listener: listener, deps: {
      selectedId: selectedSessionId, selection: function () { return selected; },
      visible: function () { return document.visibilityState === "visible"; },
      voiceAvailable: function () { return audio.voiceAvailable(); }, onChange: renderForController,
      playbackCancelled: function () { audio.cancelled(); }, replySubmitted: function (id, host) { audio.submitted(id, host); }, lateSound: function () { return audio.lateSound(); }, draftingReleased: listener.draftingReleased } });
    audio = window.DeskPageAudio.create({ win: window, $: $, conv: conv, el: el, note: setNote, changed: renderForController, listener: listener,
      stopped: function () { drive.playbackStopped(); }, manualStarted: function () { drive.allowReading(); }, allowed: function () { return pairing.active() && !retirement.retired() && drive.foreground(); }, epoch: function () { return pairing.session(); } });
    linkView = window.DeskLinkView.create(document);
    enrollView = window.DeskEnrollView.create({ doc: document, api: api, hostBadge: linkView.hostBadge,
      changed: function () { drive.render(); },
      paired: function () { return pairing.active() && !retirement.retired(); },
      online: function () { return $("conn").getAttribute("data-state") === "online"; } });
    drive = window.DeskDrive.create(window, { conv: conv, audio: audio, el: el, hostBadge: linkView.hostBadge,
      page: drivePage, pairing: function () { return pairing.session(); }, listener: listener, start: function (key) { batch(function () { changeSelection(key); startConversation(); }); },
      close: function () { convView.close(); } });
    convView = window.DeskConversationView.create(document, { start: startConversation, end: conv.endTap, drive: drive, stopReply: conv.stopReply,
      command: function (cmd, draft, serial) { if (drive.showing() && conv.view().serial === serial) conv.command(cmd, draft); } });
    startup = window.DeskStartup.create({
      api: api, changed: drive.render,
      // The startup view lists the Pi's supervisor panes only.
      labelFor: function (id) { var t = findTarget({ host: Logic.PI, session_id: id }); return t ? t.label : null; }
    });
    commands = window.DeskTerminalCommands.create({ api: api,
      store: window.DeskCommandStore.create(window, function () { return pairing.persistedPairing(); }),
      session: function () { return pairing.session(); }, retired: function () { return retirement.retired(); },
      runId: function () { return state && typeof state.run_id === "string" ? state.run_id : ""; },
      changed: renderForController, onRan: commandRan, now: function () { return Date.now(); },
      randomHex: function (bytes) { return window.DeskTerminalCommands.randomHex(window, bytes); },
      setTimer: function (fn, ms) { return setTimeout(fn, ms); }, clearTimer: function (id) { clearTimeout(id); } });
    terminalView = window.DeskTerminalView.create(document, { dismiss: commands.dismiss, link: showAfterClear });
    pairing = window.DeskPageSession.create({ $: $, win: window, api: api, errorText: errorText, onActive: function () {
      $("desk").hidden = false;
      audio.forgetReplies();
      drive.resetReading();
      enrollView.sessionsWanted();
      startStateLoop();
      startup.start();
      commands.resume();
      drive.render();
    } });
    $("pair-new").addEventListener("click", function () { pairing.startPairing(); });
    $("boot-reload").addEventListener("click", function () { window.location.reload(); });
    retirement = window.DeskPageRetire.create({
      senders: [tapUnresolved, function (opts) { return conv.unresolved(opts.call); }, startup.unresolved,
        commands.unresolved],
      snapshot: function () { return state; }, silence: retireLocally,
      // The conversation overlay would cover the warning and its Reload.
      warn: function (text) { convView.close(); $("retired-text").textContent = text; $("banner-retired").hidden = false; },
      reload: function () { window.location.reload(); }
    });
    $("retired-reload").addEventListener("click", function () { window.location.reload(); });
    $("settings-toggle").addEventListener("click", function () {
      if (!pairing.started()) return;
      setSettings($("settings").hidden);
    });
    $("draft").addEventListener("input", function () {
      draftRevision++;
      resetAfterResult();
      if (compose.phase === "review") { compose.phase = "edit"; $("review").hidden = true; }
      freezeDestination();
      render();
    });
    $("review-btn").addEventListener("click", function () { resetAfterResult(); startReview($("draft").value); });
    $("test-btn").addEventListener("click", function () {
      resetAfterResult();
      voidCompose(null);
      $("draft").value = TEST_TEXT;
      startReview(TEST_TEXT);
    });
    $("dictate").addEventListener("click", toggleDictation);
    $("send-btn").addEventListener("click", doSend);
    $("edit-btn").addEventListener("click", function () {
      if (compose.phase === "review") { compose.phase = "edit"; render(); }
    });
    $("discard-btn").addEventListener("click", function () {
      voidCompose("Review discarded.");
      render();
    });
    $("clear-btn").addEventListener("click", function () {
      clearFrozen = Logic.freezeClear(findTarget(selected));
      render();
    });
    $("clear-no").addEventListener("click", function () { clearFrozen = null; render(); });
    $("clear-yes").addEventListener("click", doClear);
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState !== "hidden" || !pairing.started()) return;
      batch(function () {
        conv.hidden();
        enrollView.cancelPiConfirmation();
        audio.stopDictation();
        audio.stopSpeaking();
        if (compose.phase === "edit" || compose.phase === "review") {
          voidCompose("The page was hidden: the review and ticket were discarded.");
        }
      });
    });
    if ("speechSynthesis" in window) {
      window.speechSynthesis.addEventListener("voiceschanged", function () { if (state) render(); });
    }
    // Leaving is a silent end whatever visibilityState still says: a page
    // being unloaded or frozen can't be relied on to finish a cue.
    function leave() {
      if (!pairing.started()) return;
      batch(function () { drive.fence(); conv.pageExit(); audio.stopSpeaking(); });
    }
    document.addEventListener("freeze", leave);
    window.addEventListener("pagehide", leave);
  }

  wire();
  pairing.boot();
})();
