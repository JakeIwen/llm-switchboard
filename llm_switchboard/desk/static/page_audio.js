// The tap flow's own sound (docs/voice-desk.md, "Conversation mode"): the
// automatic speech of new replies, Play, and one-shot Dictate. A conversation
// owns every mic and sound while it holds the voice (conversation.js), so
// this file defers to the controller it is given: its speech is tracked by
// conv.track(), and it stays silent while conv.holds(). Text only ever goes
// through textContent; app.js keeps the compose flow and the token.
(function (root) {
  "use strict";

  var Logic = root.DeskLogic || require("./desk_logic.js");
  var Stable = root.DeskStableDom || require("./stable_dom.js");
  var L = root.DeskConversationLogic || require("./conversation_logic.js");

  var Recognition = root.DeskConversationRecognition || require("./conversation_recognition.js");
  var Stop = root.DeskStopListenerLogic || require("./stop_listener_logic.js");

  var MAX_UNOBSERVED_CLAIMS = 256;

  // opts: {win: the page's window, $(id) -> element, conv: the controller,
  // note(text): the compose note, for dictation errors, changed(): dictation
  // started or ended, by any route, so the page re-renders the controls that
  // depend on it}.
  function create(opts) {
    var win = opts.win, $ = opts.$, conv = opts.conv, el = opts.el;
    var recognition = null, playback = null, serial = 0;
    var ownership = Recognition.micOwnership();
    var listener = opts.listener, bindAction = root.DeskDriveView.pointerActions(win.document);
    var replies = new Map();
    var claims = new Set(); // a reply submitted from a controller snapshot this poll has not seen
    var primed = false;     // the first state after pairing must not speak old replies
    var dictatedFrom = "";  // the draft as it was when the running dictation started

    function voiceAvailable() {
      return "speechSynthesis" in win && win.speechSynthesis.getVoices().length > 0;
    }

    function speechInputAvailable() {
      return typeof win.webkitSpeechRecognition === "function" || typeof win.SpeechRecognition === "function";
    }

    // Every cancel goes through the controller's tracker, which marks the
    // cut-off utterance and disarms its watchdog; a conversation's own
    // speech is the controller's to stop.
    function stopSpeaking() {
      if ("speechSynthesis" in win) conv.stopPageSpeech();
    }

    function cancelled() { playback = null; }

    function stopPlayback(id) {
      if (!playback || playback.id !== id || conv.holds()) return;
      opts.stopped();
      stopSpeaking();
      opts.changed();
    }

    function fence() {
      listener.invalidate();
      if (playback) stopSpeaking();
    }

    function renderPlayback() {
      var next = win.document.createElement("div"), current = playback;
      if (current) {
        var btn = el("button", { type: "button", "class": "btn", "data-playback": current.id,
          "aria-describedby": "playback-context", text: L.PHRASES[L.EV.STOP_REPLY] });
        bindAction(btn, function () { stopPlayback(current.id); });
        next.appendChild(btn);
        next.appendChild(el("span", { id: "playback-context", "class": "note", text: "Reading " + current.label }));
      }
      Stable.replaceIfChanged($("page-playback"), next);
    }

    function play(rq, label, text, auto, retry) {
      if (!opts.allowed() || !voiceAvailable() || !text || conv.holds() || dictating()) return false;
      conv.stopPageSpeech();
      var u = new win.SpeechSynthesisUtterance(text);
      u.lang = "en-US";
      var key = replyKey(rq), unread = replies.get(key) === true, era = opts.epoch();
      var current = { id: ++serial, host: rq.host, session_id: rq.session_id,
        request_id: rq.request_id, utterance: u, auto: auto, label: label };
      playback = current;
      replies.set(key, current.id);
      function terminal(error, event) {
        listener.terminal(u, error ? Stop.TERMINAL.ERROR : Stop.TERMINAL.END);
        if (playback !== current) return;
        playback = null;
        if (error && !current.started && era === opts.epoch() && replies.get(key) === current.id &&
            retry && event && (event.error === L.SPEECH_ERROR.NOT_ALLOWED || event.name === "NotAllowedError")) {
          if (retry(rq)) replies.set(key, true);
        }
      }
      listener.attach(u, function () { stopPlayback(current.id); });
      u.addEventListener("start", function () {
        if (playback !== current) return;
        current.started = true;
        if (!auto) opts.manualStarted();
      });
      var unsubmitted = conv.track(u, terminal);
      try { win.speechSynthesis.speak(u); }
      catch (e) {
        terminal(true, e || {});
        if (!retry && replies.get(key) === current.id) replies.set(key, unread);
        unsubmitted();
      }
      return true;
    }

    // Speaks a reply only when it newly arrives for the target on screen;
    // while conv.holds() it is only marked spoken. A reply to a voice send is
    // the conversation's, by the hub's own record of the request, so it is
    // never voiced here: not after its conversation ended, and not when the
    // send's answer never reached the page. Play still speaks it.
    // selected: the target on screen, {host, session_id} (desk_logic.js, keyOf).
    function replyKey(rq) { return JSON.stringify([rq.host, rq.request_id]); }

    function submitted(requestId, host) {
      var key = replyKey({ host: host, request_id: requestId });
      if (replies.has(key)) replies.set(key, false);
      else {
        claims.add(key);
        // An unobserved claim can't outlive the bounded history the hub keeps.
        if (claims.size > MAX_UNOBSERVED_CLAIMS) claims.delete(claims.values().next().value);
      }
    }

    function repliesArrived(next, selected, drive, queued) {
      next.requests.forEach(function (rq) {
        var key = replyKey(rq);
        if (!rq.reply || replies.has(key)) return;
        var claimed = claims.delete(key);
        var unheard = primed && !claimed;
        replies.set(key, unheard);
        if (drive && unheard) queued(rq);
        if (!drive && unheard && rq.confirm !== L.CONFIRM.VOICE && Logic.sameTarget(rq, selected)) {
          var target = Logic.findTarget(next, rq);
          play(rq, target ? target.label || target.session_id : rq.session_id, rq.reply.spoken, true);
        }
      });
      primed = true;
    }

    // A new pairing: nothing already listed is spoken.
    function forgetReplies() {
      primed = false;
      replies.clear();
      claims.clear();
    }

    function pruneReplies(requests) { Logic.pruneIds(replies, requests, replyKey); }

    function renderReplies(t, requests) {
      var list = win.document.createElement("ul");
      var mine = Logic.requestsFor(requests, t);
      mine.reverse();
      if (!mine.length) {
        list.appendChild(el("li", { "class": "note", text: "No requests yet." }));
      }
      mine.forEach(function (rq) {
        var li = el("li", { "data-testid": "request", "data-request": rq.request_id }, [
          el("div", { "class": "reply-meta", text: describeState(rq) }),
          el("div", { "class": "reply-text sent", text: rq.text })
        ]);
        if (rq.reply) {
          li.appendChild(el("div", { "class": "reply-text", "data-testid": "reply-text", text: rq.reply.text }));
          var play = el("button", { type: "button", "class": "btn quiet", "data-testid": "play",
            "data-spoken": JSON.stringify(rq.reply.spoken), text: "Play" });
          play.disabled = conv.holds() || dictating();
          play.addEventListener("click", function () { playReply(rq, t); });
          var row = el("div", { "class": "row" }, [play]);
          if (dictating()) row.appendChild(el("span", { "class": "note", text: "Play is unavailable: Dictate is listening." }));
          if (!voiceAvailable()) row.appendChild(el("span", { "class": "note", text: "No speech voice on this device" }));
          li.appendChild(row);
        }
        list.appendChild(li);
      });
      Stable.replaceIfChanged($("replies"), list);
    }

    function playReply(rq, target) {
      if (dictating()) { opts.note("Play is unavailable: Dictate is listening."); return; }
      play(rq, target.label || target.session_id, rq.reply.spoken, false);
    }

    function describeState(rq) {
      return Logic.describeRequestState(rq.state) + " - " + Logic.formatTime(rq.created);
    }

    function dictating() { return !!recognition; }

    // Why one-shot Dictate may not open the mic now, or null. The mic opens
    // only when no desk sound may still be playing (the completion rule's
    // guard and quiet period, conv.soundClear()) and no conversation holds
    // the voice; the controller's onChange re-renders when that changes.
    function dictateBlocker() {
      if (listener.blocker()) return listener.blocker();
      if (!conv.soundClear()) return L.BLOCKER.NOT_QUIET;
      if (conv.holds()) return L.BLOCKER.IN_PROGRESS;
      return null;
    }

    // Ends the running dictation without telling the page; callers do.
    function halt() {
      var r = recognition;
      recognition = null;
      r.onresult = r.onerror = null;
      try { r.abort(); } catch (e) { /* already stopped */ }
      $("interim").textContent = "";
      $("dictate").textContent = "Dictate";
    }

    function stopDictation() {
      if (!recognition) return;
      halt();
      opts.changed();
    }

    // A late end or error of the page's own speech while dictating (the
    // controller's deps.lateSound): the mic may have heard the desk, so the
    // dictation stops and the words it added go. Restoring the draft as it
    // was at the start removes only dictated words: the page keeps the draft
    // and Test disabled while dictation runs, so nothing else can change it.
    // True when one was running.
    function lateSound() {
      if (!recognition) return false;
      halt();
      $("draft").value = dictatedFrom;
      opts.note("Dictation stopped: " + L.REASON.ECHO + ". Its words were discarded.");
      opts.changed();
      return true;
    }

    // One recognizer, its final words appended to the draft as they come.
    // True once its start() returned without throwing: the tap's commit
    // point, where it may end the listening pause (listen_pause.js).
    function startDictation() {
      dictatedFrom = $("draft").value;
      var Ctor = win.SpeechRecognition || win.webkitSpeechRecognition, rec, started = false;
      try { rec = new Ctor(); } catch (e) {
        opts.note("Dictation could not start. You can type instead.");
        opts.changed();
        return false;
      }
      rec.lang = "en-US";
      rec.interimResults = true;
      rec.continuous = false;
      rec.onresult = function (e) {
        if (rec !== recognition) return;
        var finalText = "";
        var interim = "";
        for (var i = e.resultIndex; i < e.results.length; i++) {
          var piece = e.results[i][0].transcript;
          if (e.results[i].isFinal) finalText += piece; else interim += piece;
        }
        if (finalText) {
          var draft = $("draft");
          var sep = draft.value && !/\s$/.test(draft.value) ? " " : "";
          draft.value += sep + finalText.trim();
        }
        $("interim").textContent = interim;
      };
      // Every error ends a one-shot recognizer, and some browsers send no
      // `end` after one: the dictation ends here, so the draft and Test come
      // back, and a later `end` of this recognizer finds nothing to stop.
      rec.onerror = function (e) {
        if (rec !== recognition) return;
        opts.note("Dictation stopped (" + (e && e.error ? e.error : "error") + "). You can type instead.");
        stopDictation();
      };
      var release = ownership.acquire();
      rec.onend = function () {
        if (!release()) return;
        if (rec === recognition) {
          recognition = null;
          $("interim").textContent = "";
          $("dictate").textContent = "Dictate";
          opts.changed();
        }
        listener.draftingReleased();
      };
      recognition = rec;
      try {
        rec.start();
        started = true;
      } catch (e) {
        release();
        recognition = null;
        opts.note("Dictation could not start. You can type instead.");
      }
      $("dictate").textContent = "Stop";
      opts.changed();
      return started;
    }

    return {
      micOwned: ownership.held, voiceAvailable: voiceAvailable, speechInputAvailable: speechInputAvailable, stopSpeaking: stopSpeaking,
      play: play, playback: function () { return playback; }, stopPlayback: stopPlayback, cancelled: cancelled,
      renderPlayback: renderPlayback, fence: fence, replyKey: replyKey, repliesArrived: repliesArrived, forgetReplies: forgetReplies, pruneReplies: pruneReplies,
      dictating: dictating, dictateBlocker: dictateBlocker, startDictation: startDictation, stopDictation: stopDictation,
      renderReplies: renderReplies, lateSound: lateSound, submitted: submitted, unheard: function (rq) { return replies.get(replyKey(rq)) === true; }
    };
  }

  var exported = { create: create };
  root.DeskPageAudio = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
