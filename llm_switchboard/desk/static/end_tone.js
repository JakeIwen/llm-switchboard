// Drive's local closing sound. Keep the nodes fenced even if the engine
// suspends after scheduling (and might otherwise resume an old tone later).
(function (root) {
  "use strict";
  var NOTE_SECONDS = 0.15, FREQUENCIES = [530, 390], GAIN = 0.08, FALLBACK_MS = 2000;

  function create(win, reserve) {
    var context = null, ready = false, tone = null;

    function unlock() {
      if (ready && context.state === "running") return;
      try {
        if (!context) context = new win.AudioContext();
        ready = false;
        context.resume().then(function () { ready = true; }, function () {});
      } catch (e) { /* The reason remains on screen. */ }
    }

    function stop() {
      var current = tone;
      if (!current) return;
      tone = null;
      win.clearTimeout(current.timer);
      current.notes.forEach(function (note) {
        try { note.onended = null; note.stop(); } catch (e) { /* Already stopped. */ }
        try { note.disconnect(); } catch (e) { /* Already disconnected. */ }
      });
      try { if (current.gain) current.gain.disconnect(); } catch (e) { /* Already disconnected. */ }
      current.release();
    }

    function play() {
      if (!ready || context.state !== "running" || tone) return;
      var current = { release: reserve(), notes: [], gain: null, timer: null };
      tone = current;
      try {
        var start = context.currentTime;
        current.gain = context.createGain();
        current.gain.gain.value = GAIN;
        current.gain.connect(context.destination);
        FREQUENCIES.forEach(function (hz, i) {
          var note = context.createOscillator();
          current.notes.push(note);
          note.frequency.value = hz;
          note.connect(current.gain);
          if (i === FREQUENCIES.length - 1) note.onended = function () { if (tone === current) stop(); };
          note.start(start + i * NOTE_SECONDS);
          note.stop(start + (i + 1) * NOTE_SECONDS);
        });
        current.timer = win.setTimeout(function () { if (tone === current) stop(); }, FALLBACK_MS);
      } catch (e) { stop(); }
    }
    return { unlock: unlock, play: play, stop: stop };
  }

  var exported = { create: create };
  root.DeskEndTone = exported;
  if (typeof module !== "undefined" && module.exports) module.exports = exported;
})(typeof window !== "undefined" ? window : globalThis);
