// Drive owns no sends or mic. It runs the page's existing Start and tracker.
(function (root) {
  "use strict";
  var L = root.DeskDriveLogic, D = root.DeskLogic, C = root.DeskConversationLogic;
  var STORAGE_KEY = "desk.view", DRIVE = "drive", HASH = "#drive", END_MS = 4000;
  var FACT = Object.freeze({ UNKNOWN: "unknown", HANDOFF: "handed_off" });
  var NOTICE = Object.freeze({
    [FACT.UNKNOWN]: function (label) { return "Delivery of a tapped send to " + label + " is unknown. Check that session."; },
    [FACT.HANDOFF]: function (label) { return "A tapped send to " + label + " was handed off and no reply was seen. Check that session."; }
  });

  function create(win, opts) {
    var doc = win.document, $ = doc.getElementById.bind(doc), conv = opts.conv, audio = opts.audio;
    var showing = false, retired = false, wanted = win.location.hash === HASH || stored();
    var wake = null, pending = null, wakeTried = false, wakeFailed = false;
    var queue = new Map(), pass = null, paused = false, exited = false;
    var endTimer = null, lastEnd = "", serial = null;
    var tone = root.DeskEndTone.create(win, conv.reserveSound), toneHandled = null;
    var notices = new Map(), noticeId = 0;
    var view = root.DeskDriveView.create(doc, { el: opts.el, hostBadge: opts.hostBadge, tap: tap,
      dismiss: function (id) { notices.delete(id); render(); } });

    function stored(value) {
      try {
        if (value === undefined) return win.localStorage.getItem(STORAGE_KEY) === DRIVE;
        win.localStorage.setItem(STORAGE_KEY, value ? DRIVE : "desk");
      } catch (e) { return false; }
    }
    function overlayOpen() { return !$("conv-overlay").hidden; }
    function visible() { return doc.visibilityState === "visible"; }
    function eligible(p) { return p.paired && !p.storeError && !retired; }

    function release(s) {
      if (s) Promise.resolve(s.release()).catch(function () {});
    }
    function syncWake() {
      if (!showing || retired || !visible()) {
        var old = wake;
        wake = pending = null;
        wakeTried = false;
        if (!showing || retired) wakeFailed = false;
        release(old);
        return;
      }
      if (wakeTried) return;
      wakeTried = true;
      var lock = win.navigator && win.navigator.wakeLock, attempt = {};
      pending = attempt;
      Promise.resolve().then(function () { return lock.request("screen"); }).then(function (s) {
        if (pending !== attempt) return release(s);
        pending = null;
        wake = s;
        s.addEventListener("release", function () {
          if (wake !== s) return;
          wake = null;
          // Retry only at the next visibility or view transition.
          wakeFailed = true;
          render();
        });
        if (wakeFailed) { wakeFailed = false; render(); }
      }, function () {
        if (pending !== attempt) return;
        pending = null;
        wakeFailed = true;
        render();
      });
    }

    function setShowing(value) {
      if (value === showing) return;
      showing = value;
      if (!value) fenceTone();
      if (value) doc.body.setAttribute("data-view", DRIVE);
      else doc.body.removeAttribute("data-view");
      syncWake();
    }
    function switchView() {
      var p = opts.page();
      if (!eligible(p) || overlayOpen() || (!showing && L.switchBlocker(p.switches))) return render();
      wanted = !showing;
      stored(wanted);
      if (!wanted && win.location.hash === HASH) win.location.hash = "";
      render();
    }
    function hashChanged() {
      if (retired || overlayOpen()) return;
      wanted = win.location.hash === HASH;
      render();
    }

    function playReply(rq, label, auto) {
      var words = (rq.reply.spoken || "").trim();
      return audio.play(rq, label, label + ": " + (words || "no spoken summary."), auto, auto ? retry : null);
    }
    function enqueue(rq) { queue.set(audio.replyKey(rq), { host: rq.host, request_id: rq.request_id }); }
    function retry(rq) {
      var p = opts.page(), key = audio.replyKey(rq);
      if (retired || !p.state || !p.state.requests.some(function (r) { return audio.replyKey(r) === key && r.reply; })) return false;
      paused = true;
      queue = new Map([[key, { host: rq.host, request_id: rq.request_id }]].concat(Array.from(queue)));
      return true;
    }
    function allowReading() { paused = false; render(); }
    function playbackStopped() { if (showing) queue.clear(); }
    function pruneQueue() {
      queue.forEach(function (rq, key) { if (!audio.unheard(rq)) queue.delete(key); });
    }
    function schedule() {
      if (pass || paused || retired || !showing || !queue.size) return;
      var ticket = { era: opts.pairing() };
      pass = ticket;
      win.setTimeout(function () {
        if (pass !== ticket) return;
        pass = null;
        if (ticket.era === opts.pairing()) readOne();
      }, 0);
    }
    function readOne() {
      var p = opts.page();
      if (paused || exited || !showing || !visible() || !eligible(p) || overlayOpen() || conv.holds() ||
          audio.dictating() || opts.listener.blocker() || !conv.soundClear() || !audio.voiceAvailable() || !p.state) return;
      var candidates = new Map(p.state.requests.filter(function (r) { return r.reply; })
        .map(function (rq) { return [audio.replyKey(rq), rq]; }));
      for (var key of queue.keys()) {
        var rq = candidates.get(key), t = rq && D.findTarget(p.state, rq);
        if (!t || !audio.unheard(rq)) continue;
        queue.delete(key);
        playReply(rq, t.label || t.session_id, true);
        return;
      }
    }
    function tileFor(t, p) {
      return L.tile(t, p.state, L.pageBlocker(p.state, p.start), audio.unheard, audio.playback());
    }
    var actions = Object.freeze({ [L.ACTION.STOP]: function (tile) { audio.stopPlayback(tile.playbackId); },
      [L.ACTION.PLAY]: function (tile) { playReply(tile.reply, tile.label, false); },
      [L.ACTION.START]: function (tile) {
        if (!visible()) return;
        tone.unlock();
        opts.start(D.keyOf(tile.target));
      } });
    // rev: the listening pause's revision the tile was rendered with.
    function tap(bound, rev) {
      var p = opts.page();
      if (!showing || !eligible(p) || overlayOpen()) return;
      var target = D.findTarget(p.state, bound.target), live = target && tileFor(target, p);
      if (live && live.action && live.binding === bound.binding && rev === p.pauseRev) actions[live.action](live);
      render();
    }

    function cancelEnd() {
      if (!endTimer) return;
      win.clearTimeout(endTimer.handle);
      endTimer = null;
    }
    function fence() {
      exited = true;
      fenceTone();
      audio.fence();
    }
    function fenceTone() {
      toneHandled = conv.view().serial;
      tone.stop();
    }
    function updateTone(v) {
      if (v.phase !== C.PHASE.ENDED || v.endCue === null || toneHandled === v.serial) return;
      toneHandled = v.serial;
      if (showing && visible() && v.endCue === false) tone.play();
    }
    function updateEnd(v) {
      updateTone(v);
      if (serial !== v.serial) { serial = v.serial; if (v.active) lastEnd = ""; }
      if (!showing || !overlayOpen() || !L.ordinaryEnd(v) || v.speaking) return cancelEnd();
      if (endTimer && endTimer.serial === v.serial && endTimer.reason === v.reason) return;
      cancelEnd();
      var ticket = { serial: v.serial, reason: v.reason };
      endTimer = ticket;
      ticket.handle = win.setTimeout(function () {
        var live = conv.view();
        if (endTimer !== ticket) return;
        endTimer = null;
        if (!retired && showing && overlayOpen() && live.serial === ticket.serial && live.reason === ticket.reason &&
            L.ordinaryEnd(live) && !live.speaking) opts.close();
      }, END_MS);
    }
    function closed(v) {
      cancelEnd();
      schedule();
      if (showing && !retired && L.ordinaryEnd(v)) {
        lastEnd = v.label + ": " + C.CUE.ENDED + ": " + v.reason + ".";
        view.line("drive-end", lastEnd);
      }
    }

    function render() {
      if (retired) return;
      var p = opts.page(), blocked = L.switchBlocker(p.switches), allowed = eligible(p);
      if (!allowed) setShowing(false);
      else if (!overlayOpen() && showing !== wanted && (showing || !blocked)) setShowing(wanted);
      $("drive-toggle").hidden = !allowed;
      $("drive-toggle").textContent = showing ? "Desk" : "Drive";
      $("drive-toggle").disabled = !showing && !!blocked;
      view.line("drive-why", allowed && !showing && blocked ? "Drive is unavailable: " + blocked + "." : "");
      updateEnd(conv.view());
      if (!showing) return;
      pruneQueue();
      schedule();
      $("drive-reading-paused").hidden = !paused;
      var targets = p.state ? p.state.targets : [];
      view.grid(targets.map(function (t) { return tileFor(t, p); }), p.fresh, p.pauseRev);
      view.notices(Array.from(notices.values()));
      view.line("drive-blocker", L.pageBlocker(p.state, p.start) || "");
      view.line("drive-startup", p.waiting ? "A session is waiting at its startup warning. Open Desk." : "");
      view.line("drive-wake", wakeFailed ? "Screen wake lock unavailable." : "");
      view.line("drive-end", lastEnd);
    }

    function remember(result, label) {
      var words = NOTICE[result.outcome];
      if (!words) return;
      var id = ++noticeId;
      notices.set(id, { id: id, text: words(label), requestId: result.request_id });
      var state = opts.page().state;
      if (state) reconcile(state);
    }
    function reconcile(snap) {
      var answered = new Set(snap.requests.filter(function (r) { return r.state === C.REQUEST_STATE.ANSWERED; })
        .map(function (r) { return r.request_id; }));
      notices.forEach(function (n, id) { if (answered.has(n.requestId)) notices.delete(id); });
    }
    function purge() {
      resetReading();
      setShowing(false);
      fenceTone();
      audio.fence();
      cancelEnd();
      notices.clear();
      lastEnd = "";
      view.clear();
    }
    function resetReading() {
      queue.clear();
      paused = false;
      pass = null;
    }
    function retire() {
      retired = true;
      fenceTone();
      cancelEnd();
      syncWake();
      pass = null;
      audio.fence();
      $("drive").inert = true;
      $("drive-toggle").disabled = true;
    }

    $("drive-allow-reading").addEventListener("click", allowReading);
    $("drive-toggle").addEventListener("click", switchView);
    win.addEventListener("hashchange", hashChanged);
    doc.addEventListener("visibilitychange", function () {
      if (!visible()) fence();
      else { exited = false; schedule(); }
      syncWake();
    });

    function resumed() { exited = false; schedule(); }
    doc.addEventListener("resume", resumed);
    win.addEventListener("pageshow", resumed);
    return { enqueue: enqueue, resetReading: resetReading, allowReading: allowReading, playbackStopped: playbackStopped, schedule: schedule,
      foreground: function () { return visible() && !exited; }, showing: function () { return showing; }, render: render, purge: purge, retire: retire,
      fence: fence, remember: remember, reconcile: reconcile, closed: closed, focus: view.focus, overlay: view.overlay };
  }
  root.DeskDrive = { create: create };
})(window);
