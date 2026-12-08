// Presses on the listening pause's controls: a held key and an older press on another control never authorize a newer action.
// Run by tests/test_desk_conversation_js.py with `node --test`.
"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { paired, snap, rq, playFor, PATH, L, settle } = require("./page_harness.js");
const { DRIVE, control, tile, tap, pairedPaused, pauseNow, listening, cueEnds } = require("./pause_fixture.js");

// ---- A held key ------------------------------------------------------------

for (const key of [" ", "Enter"]) {
  test(`holding ${JSON.stringify(key)} on Dictate's Stop: autorepeat never authorizes the Dictate that replaced it`, async () => {
    const h = await paired();
    h.$("dictate").click();
    await h.answer(PATH.TICKET, 200, { ticket: "t" });
    const dictation = h.rec();
    h.$("dictate").dispatch("keydown", { key, repeat: false });
    dictation.end();
    h.pause.set(true);
    assert.equal(h.$("dictate").textContent, "Dictate");
    h.$("dictate").dispatch("keydown", { key, repeat: true });
    h.$("dictate").dispatch("keyup", { key });
    h.$("dictate").click();
    await settle();
    assert.equal(h.recs.length, 1, "no second recognizer");
    assert.equal(h.pause.on(), true, "the pause stands");
  });
}

test("a second keydown of the held key without a repeat flag is a repeat too", async () => {
  const h = await paired();
  h.$("dictate").click();
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  const dictation = h.rec();
  h.$("dictate").dispatch("keydown", { key: " " });
  dictation.end();
  h.pause.set(true);
  h.$("dictate").dispatch("keydown", { key: " " });
  h.$("dictate").dispatch("keyup", { key: " " });
  h.$("dictate").click();
  assert.equal(h.recs.length, 1);
  assert.equal(h.pause.on(), true);
});

test("a fresh key press after the release still works", async () => {
  const h = await paired();
  h.$("dictate").dispatch("keydown", { key: " " });
  h.$("dictate").dispatch("keyup", { key: " " });
  h.$("dictate").click();
  assert.equal(h.recs.length, 1, "Dictate started");
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  h.$("dictate").dispatch("keydown", { key: " " });
  h.$("dictate").dispatch("keyup", { key: " " });
  h.$("dictate").click();
  assert.equal(h.rec().aborts, 1, "the second press stopped it");
});

// ---- One press for the whole document ---------------------------------------

test("a press on a Drive tile, then a pause, then a plain click on Resume does not resume", async () => {
  const h = await paired(undefined, DRIVE);
  h.touch(tile(h), "pointerdown");
  h.pause.set(true);
  assert.equal(control.page(h).textContent, "Unmute the mic");
  control.page(h).click();
  assert.equal(h.pause.on(), true);
});

test("a press on Resume, then a plain click on a Drive tile starts nothing", async () => {
  const h = await paired(undefined, DRIVE);
  pauseNow(h);
  h.touch(control.page(h), "pointerdown");
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 0);
  assert.equal(h.pause.on(), true);
});

test("a press on Dictate, then a plain click on a Drive tile starts nothing", async () => {
  const h = await paired(undefined, DRIVE);
  h.touch(h.$("dictate"), "pointerdown");
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 0);
});

test("a click with no press anywhere still acts on a control, and so does the next one", async () => {
  const h = await paired(undefined, DRIVE);
  tap(h, control.page(h));
  assert.equal(h.pause.on(), true);
  control.page(h).click();
  assert.equal(h.pause.on(), false);
  tile(h).click();
  await settle();
  assert.equal(h.pending(PATH.STATE).length, 1, "the tile started");
});


// ---- A press anywhere on the document -----------------------------------------

// A press that starts on something no control owns: another button, a plain
// element, the page background.
const STRAY = {
  End: (h) => h.$("conv-end"),
  "a plain div": (h) => h.document.createElement("div"),
  "the body": (h) => h.document.body
};
function down(h, node) {
  h.document.dispatchCapture("pointerdown", { target: node, detail: 0, button: 0, pointerId: 2, pointerType: "touch" });
}
function plainClick(h, node) {
  if (node === h.document.body) h.document.dispatchCapture("click", { target: node, detail: 0 });
  else node.dispatch("click", { detail: 0 });
}
// The conversation parked by the overlay's Pause, in Desk or Drive.
async function parked(drive) {
  const h = await listening(await paired(undefined, drive ? DRIVE : {}), drive);
  (drive ? control.drive(h) : control.overlay(h)).click();
  await settle();
  await cueEnds(h);
  assert.equal(h.state(), "The mic is muted. Tap Unmute the mic to talk.");
  return h;
}
const CONTROLS = {
  "Resume on the page": { make: () => pairedPaused(), node: (h) => control.page(h), end: false },
  "Resume on the Desk overlay": { make: () => parked(false), node: (h) => control.overlay(h), end: true },
  "Resume on the Drive overlay": { make: () => parked(true), node: (h) => control.drive(h), end: true },
  "a tile's Tap to talk": { make: () => pairedPaused(undefined, DRIVE), node: (h) => tile(h), end: false },
  "Start conversation": { make: () => pairedPaused(), node: (h) => h.$("conv-start"), end: false },
  "Dictate": { make: () => pairedPaused(), node: (h) => h.$("dictate"), end: false }
};

for (const [name, spec] of Object.entries(CONTROLS)) {
  for (const [stray, pick] of Object.entries(STRAY)) {
    if (stray === "End" && !spec.end) continue;
    test(`a press on ${stray}, then a plain click on ${name}, changes nothing`, async () => {
      const h = await spec.make();
      const recs = h.recs.length, states = h.all(PATH.STATE).length;
      down(h, pick(h));
      plainClick(h, spec.node(h));
      await settle();
      assert.equal(h.pause.on(), true, "the pause stands");
      assert.equal(h.recs.length, recs, "no recognizer");
      assert.equal(h.all(PATH.STATE).length, states, "nothing started");
    });
  }
}

test("an unbound element's own pointer click clears its press, so a later press-free Resume works", async () => {
  const h = await parked(false);
  const element = h.$("conv-draft");
  h.touch(element, "pointerdown");
  h.touch(element, "pointerup");
  h.touch(element, "click");
  plainClick(h, control.overlay(h));
  assert.equal(h.pause.on(), false, "press-free after the stray press ended");
});

test("pointercancel forgets the stray press before a press-free Resume", async () => {
  const h = await parked(false);
  h.touch(h.$("conv-end"), "pointerdown");
  h.touch(h.$("conv-end"), "pointercancel");
  plainClick(h, control.overlay(h));
  assert.equal(h.pause.on(), false);
});

function micEffects(h) {
  const { recs, starts } = h.counts();
  return { recs, starts, calls: h.calls.filter((c) => c.method && c.method !== "GET"), states: h.all(PATH.STATE).length };
}

async function staysPaused(h, before) {
  await settle();
  assert.equal(h.pause.on(), true, "the pause stands");
  assert.deepEqual(micEffects(h), before, "no recognizer created or started, no action sent");
}

// The page-level button is also rendered while parked; the real overlay
// makes it inert, but the harness can deliver the stray click to its handler.
const END_DESTINATIONS = [
  ["Resume on the page", () => parked(false), control.page],
  ...Object.entries(CONTROLS).filter(([, spec]) => spec.end).map(([name, spec]) => [name, spec.make, spec.node])
];
for (const [name, make, pick] of END_DESTINATIONS) {
  test(`Space down on End, then a plain click on ${name}, changes nothing`, async () => {
    const h = await make();
    const before = micEffects(h);
    h.$("conv-end").dispatch("keydown", { key: " ", repeat: false });
    plainClick(h, pick(h));
    await staysPaused(h, before);
  });

  test(`pointer down on End, up over ${name}, then a plain click there, changes nothing`, async () => {
    const h = await make();
    const before = micEffects(h);
    h.touch(h.$("conv-end"), "pointerdown");
    h.touch(pick(h), "pointerup");
    plainClick(h, pick(h));
    await staysPaused(h, before);
  });
}

for (const [name, spec] of Object.entries(CONTROLS).filter(([, spec]) => !spec.end)) {
  // End is absent in these states. A focusable, unbound non-text element
  // must fence the same fallback without borrowing a hidden End control.
  for (const kind of ["Space down", "pointer down and up across controls"]) {
    test(`${kind} from a plain element, then a plain click on ${name}, changes nothing`, async () => {
      const h = await spec.make();
      const before = micEffects(h);
      const origin = h.$("page");
      if (kind === "Space down") origin.dispatch("keydown", { key: " ", repeat: false });
      else {
        h.touch(origin, "pointerdown");
        h.touch(spec.node(h), "pointerup");
      }
      plainClick(h, spec.node(h));
      await staysPaused(h, before);
    });
  }
}

// Separate attempts: the first click consumes its gesture even if refused.
async function checkReleaseExpiry(make, release, pick) {
  for (const delay of [999, 1000]) {
    const h = await make();
    release(h);
    await h.advance(delay);
    const before = micEffects(h);
    plainClick(h, pick(h));
    if (delay < 1000) await staysPaused(h, before);
    else assert.equal(h.pause.on(), false, "an independent press-free click works after expiry");
  }
}

const KEY_ORIGINS = [
  ["End", () => parked(false), (h) => h.$("conv-end"), control.overlay],
  ["a tile", () => pairedPaused(undefined, DRIVE), tile, control.page],
  ["Dictate", () => pairedPaused(), (h) => h.$("dictate"), control.page],
  ["a plain element", () => pairedPaused(undefined, DRIVE), (h) => h.$("drive-title"), control.page]
];
for (const [name, make, origin, pick] of KEY_ORIGINS) {
  for (const key of [" ", "Enter"]) {
    test(`${JSON.stringify(key)} released on ${name} fences a plain click until expiry`, async () => {
      await checkReleaseExpiry(make, (h) => {
        origin(h).dispatch("keydown", { key, repeat: false });
        origin(h).dispatch("keyup", { key });
      }, pick);
    });
  }
}

test("pointer released on End without a click fences a plain click until expiry", async () => {
  await checkReleaseExpiry(() => parked(false), (h) => {
    h.touch(h.$("conv-end"), "pointerdown");
    h.touch(h.$("conv-end"), "pointerup");
  }, control.overlay);
});

test("pointer down on End, up over Resume, then a touch click on Resume, changes nothing", async () => {
  const h = await parked(false);
  const before = micEffects(h);
  h.touch(h.$("conv-end"), "pointerdown");
  h.touch(control.overlay(h), "pointerup");
  h.touch(control.overlay(h), "click");
  await staysPaused(h, before);
});

for (const how of ["delayed touch", "released key", "press-free click"]) {
  test(`an unchanged Resume works with a ${how}`, async () => {
    const h = await parked(false);
    const resume = control.overlay(h);
    if (how === "delayed touch") {
      h.touch(resume, "pointerdown");
      h.touch(resume, "pointerup");
      await h.advance(999);
      h.touch(resume, "click");
    } else {
      if (how === "released key") {
        resume.dispatch("keydown", { key: " ", repeat: false });
        resume.dispatch("keyup", { key: " " });
      }
      plainClick(h, resume);
    }
    assert.equal(h.pause.on(), false);
    assert.equal(h.recs.length, 2, "the parked conversation resumed drafting");
  });
}

for (const kind of ["pointer", "key"]) {
  test(`a released ${kind} cannot resume against a changed pause revision`, async () => {
    const h = await pairedPaused();
    const resume = control.page(h);
    if (kind === "pointer") h.touch(resume, "pointerdown");
    else resume.dispatch("keydown", { key: " ", repeat: false });
    h.pause.set(false);
    h.pause.set(true);
    const before = micEffects(h);
    if (kind === "pointer") {
      h.touch(control.page(h), "pointerup");
      h.touch(control.page(h), "click");
    } else {
      control.page(h).dispatch("keyup", { key: " " });
      plainClick(h, control.page(h));
    }
    await staysPaused(h, before);
  });
}

for (const key of [" ", "Enter"]) {
  for (const repeat of [true, undefined]) {
    test(`typing ${JSON.stringify(key)} in the draft (repeat flag ${repeat}) leaves Resume press-free`, async () => {
      const h = await pairedPaused();
      h.$("draft").dispatch("keydown", { key });
      h.$("draft").dispatch("keydown", { key, repeat });
      h.$("draft").dispatch("keyup", { key });
      plainClick(h, control.page(h));
      assert.equal(h.pause.on(), false);
    });
  }
}

test("Enter autorepeat does not activate the next binding after its first click", async () => {
  const h = await paired();
  control.page(h).dispatch("keydown", { key: "Enter", repeat: false });
  plainClick(h, control.page(h)); // Enter activates on keydown, before keyup.
  assert.equal(h.pause.on(), true);
  const before = micEffects(h);
  let prevented = false;
  control.page(h).dispatch("keydown", { key: "Enter", repeat: true, preventDefault() { prevented = true; } });
  if (!prevented) plainClick(h, control.page(h)); // The harness does not synthesize browser defaults.
  await staysPaused(h, before);
  assert.equal(prevented, true, "no repeated native activation");
});

test("window blur forgets a lost keyup before the next press-free click", async () => {
  const h = await pairedPaused();
  h.$("dictate").dispatch("keydown", { key: " ", repeat: false });
  h.document.dispatchCapture("window:blur", {});
  plainClick(h, control.page(h));
  assert.equal(h.pause.on(), false);
});

// ---- Eligibility and independent pointers ---------------------------------

function contact(node, event, id = 2) {
  node.dispatch(event, { pointerId: id, pointerType: "touch", detail: event === "click" ? 1 : 0, button: 0 });
}

test("a press on Dictate while reply playback disables it cannot dictate after the guard", async () => {
  const h = await pairedPaused(snap({ requests: [rq("r", "answered", "A reply.")] }));
  playFor(h, "r").click();
  h.utt().fire("start");
  const dictate = h.$("dictate");
  assert.equal(dictate.disabled, true, "reply playback disables Dictate");
  contact(dictate, "pointerdown");
  h.utt().fire("end");
  await h.advance(L.LIMITS.GUARD_MS);
  assert.equal(dictate.disabled, false, "the guard has ended");
  const before = micEffects(h);
  contact(dictate, "pointerup");
  contact(dictate, "click");
  await staysPaused(h, before);
});

// Natural disabling of a tile changes its render identity; toggling the real
// DOM property in place isolates eligibility from replacement and revision.
// Resume has no application-disabled state; exercise aria-disabled in place.
for (const [name, make, pick, aria] of [
  ["Tap to talk", () => pairedPaused(undefined, DRIVE), tile, false],
  ["Start conversation", () => pairedPaused(), (h) => h.$("conv-start"), false],
  ["overlay Resume (aria-disabled)", () => parked(false), control.overlay, true]
]) {
  test(`a press on disabled ${name} cannot act after it becomes enabled`, async () => {
    const h = await make(), node = pick(h);
    if (aria) node.setAttribute("aria-disabled", "true");
    else node.disabled = true;
    contact(node, "pointerdown");
    if (aria) node.removeAttribute("aria-disabled");
    else node.disabled = false;
    const before = micEffects(h);
    contact(node, "pointerup");
    contact(node, "click");
    await staysPaused(h, before);
  });
}

async function dictating() {
  const h = await paired();
  h.$("dictate").click();
  await h.answer(PATH.TICKET, 200, { ticket: "t" });
  assert.equal(h.$("dictate").textContent, "Stop");
  return h;
}

test("cancelling a second contact cannot forget the first contact's stale Dictate press", async () => {
  const h = await dictating();
  const dictate = h.$("dictate");
  contact(dictate, "pointerdown", 2);
  h.pause.set(true);
  assert.equal(dictate.textContent, "Dictate");
  contact(control.page(h), "pointerdown", 3);
  contact(control.page(h), "pointercancel", 3);
  const before = micEffects(h);
  contact(dictate, "pointerup", 2);
  contact(dictate, "click", 2);
  await staysPaused(h, before);
});

test("the second contact can tap Pause without authorizing the first contact's stale Dictate press", async () => {
  const h = await dictating();
  const dictate = h.$("dictate"), pause = control.page(h);
  contact(dictate, "pointerdown", 2);
  contact(pause, "pointerdown", 3);
  contact(pause, "pointerup", 3);
  contact(pause, "click", 3);
  assert.equal(h.pause.on(), true, "only the second contact's Pause acted");
  assert.equal(dictate.textContent, "Dictate");
  const before = micEffects(h);
  contact(dictate, "pointerup", 2);
  contact(dictate, "click", 2);
  await staysPaused(h, before);
});

for (const count of [0, 1, 2]) {
  test(`a pointer click with an unmatched id and ${count} pointer gestures is refused`, async () => {
    const h = await parked(false), resume = control.overlay(h);
    if (count >= 1) contact(resume, "pointerdown", 2);
    if (count >= 2) contact(h.$("conv-end"), "pointerdown", 3);
    if (count >= 1) contact(resume, "pointerup", 2);
    const before = micEffects(h);
    await h.advance(25);
    contact(resume, "click", 42);
    await staysPaused(h, before);
  });
}

for (const staleHasId of [true, false]) {
  test(`an expired Dictate click ${staleHasId ? "with a contradictory id cannot" : "without an id can"} use a new press on Dictate`, async () => {
    const h = await dictating(), dictate = h.$("dictate");
    contact(dictate, "pointerdown", 2);
    h.pause.set(true);
    contact(dictate, "pointerup", 2);
    await h.advance(1000);
    contact(dictate, "pointerdown", 3);
    const before = micEffects(h);
    if (staleHasId) {
      contact(dictate, "click", 2);
      await staysPaused(h, before);
    } else {
      plainClick(h, dictate);
      assert.equal(h.pause.on(), false);
      assert.equal(h.counts().starts, before.starts + 1);
    }
    contact(dictate, "pointerup", 3);
    const after = micEffects(h), active = h.rec();
    contact(dictate, "click", 3);
    if (staleHasId) assert.equal(h.counts().starts, before.starts + 1, "the real contact can still dictate");
    else {
      assert.deepEqual(micEffects(h), after);
      assert.equal(active.aborts, 0, "the later click did not Stop the Dictate it already started");
    }
  });
}

for (const key of [" ", "Enter"]) {
  for (const onBound of [false, true]) {
    for (const changed of [false, true]) {
      test(`${JSON.stringify(key)} on Dictate's Stop survives a plain click on ${onBound ? "another bound control" : "an unbound element"} (${changed ? "changed" : "unchanged"} binding)`, async () => {
        const h = await dictating(), dictate = h.$("dictate"), original = h.rec();
        dictate.dispatch("keydown", { key, repeat: false });
        plainClick(h, onBound ? control.page(h) : h.$("compose-note"));
        assert.equal(h.pause.on(), false, "the unrelated click did nothing");
        if (changed) h.pause.set(true);
        const before = micEffects(h);
        dictate.dispatch("keyup", { key });
        plainClick(h, dictate);
        if (changed) await staysPaused(h, before);
        else assert.equal(original.aborts, 1, "the original Stop still acted");
      });
    }
  }
}

const legacyClick = (node) => node.dispatch("click", { detail: 1 });
const TAP_CLICKS = {
  "matching pointer id": (node) => contact(node, "click"),
  "touch with id -1": (node) => contact(node, "click", -1),
  "only a positive click count": legacyClick
};
for (const [shape, click] of Object.entries(TAP_CLICKS)) {
  for (const changed of [false, true]) {
    test(`a delayed tap with ${shape} ${changed ? "refuses a changed binding" : "activates an unchanged binding once"}`, async () => {
      const h = await pairedPaused(), dictate = h.$("dictate");
      contact(dictate, "pointerdown");
      if (changed) { h.pause.set(false); h.pause.set(true); }
      contact(dictate, "pointerup");
      await h.advance(999);
      const before = micEffects(h);
      click(dictate);
      if (changed) await staysPaused(h, before);
      else {
        assert.equal(h.pause.on(), false);
        assert.equal(h.counts().starts, before.starts + 1);
        contact(dictate, "click");
        assert.equal(h.rec().aborts, 0, "an explicit duplicate did not Stop the new Dictate");
      }
    });
  }
}

test("an expired legacy click on Dictate's former Stop cannot reopen the mic", async () => {
  const h = await dictating(), dictate = h.$("dictate");
  contact(dictate, "pointerdown");
  h.pause.set(true);
  assert.equal(dictate.textContent, "Dictate");
  contact(dictate, "pointerup");
  await h.advance(1001);
  const before = micEffects(h);
  legacyClick(dictate);
  await staysPaused(h, before);
});

for (const [name, spec] of Object.entries(CONTROLS)) {
  if (name === "Dictate") continue;
  test(`an expired legacy click on ${name} cannot act after the pause revision changed`, async () => {
    const h = await spec.make();
    contact(spec.node(h), "pointerdown");
    h.pause.set(false);
    h.pause.set(true);
    contact(spec.node(h), "pointerup");
    await h.advance(1001);
    const before = micEffects(h);
    legacyClick(spec.node(h));
    await staysPaused(h, before);
  });
}

test("a positive click count without a prior press cannot resume listening", async () => {
  const h = await pairedPaused(), before = micEffects(h);
  legacyClick(control.page(h));
  await staysPaused(h, before);
});

test("a zero-count click with nothing outstanding can resume listening", async () => {
  const h = await parked(false), before = h.counts().starts;
  plainClick(h, control.overlay(h));
  assert.equal(h.pause.on(), false);
  assert.equal(h.counts().starts, before + 1);
});

test("an explicit pointer ID for another control is refused and consumes only that pointer", async () => {
  const h = await pairedPaused(), dictate = h.$("dictate"), resume = control.page(h);
  const before = micEffects(h);
  contact(dictate, "pointerdown", 2);
  contact(resume, "pointerdown", 3);
  contact(resume, "click", 2);
  await staysPaused(h, before);
  contact(dictate, "click", 2);
  await staysPaused(h, before);
  contact(resume, "pointerup", 3);
  contact(resume, "click", 3);
  assert.equal(h.pause.on(), false);
});

test("an unbound click with another control's explicit ID leaves that control's press alone", async () => {
  const h = await pairedPaused(), dictate = h.$("dictate");
  contact(dictate, "pointerdown");
  contact(h.$("compose-note"), "click");
  contact(dictate, "pointerup");
  contact(dictate, "click");
  assert.equal(h.pause.on(), false);
  assert.equal(h.counts().starts, 1);
});

test("an id-less click chooses the newest origin match over an older binding on that control", async () => {
  const h = await dictating(), dictate = h.$("dictate");
  contact(dictate, "pointerdown", 2);
  h.pause.set(true);
  contact(dictate, "pointerdown", 3);
  plainClick(h, dictate);
  assert.equal(h.pause.on(), false, "the newer press saw Dictate rather than Stop");
  const started = h.rec();
  contact(dictate, "click", 2);
  assert.equal(started.aborts, 0, "the remaining stale press did not stop the new Dictate");
});

test("a key can activate its own control with a pointer still outstanding", async () => {
  const h = await parked(false), resume = control.overlay(h);
  contact(h.$("conv-end"), "pointerdown");
  resume.dispatch("keydown", { key: " ", repeat: false });
  resume.dispatch("keyup", { key: " " });
  resume.dispatch("click", { pointerId: -1, pointerType: "", detail: 0 });
  assert.equal(h.pause.on(), false, "Chromium's keyboard click used the key gesture");
  plainClick(h, control.overlay(h));
  assert.equal(h.pause.on(), false, "the key click did not consume the pointer");
});

for (const end of ["draft", "dictate"]) {
  test(`a held Start key released on ${end} expires before the next press-free Pause`, async () => {
    const h = await paired();
    h.$("conv-start").focus();
    h.$("conv-start").dispatch("keydown", { key: " ", repeat: false });
    h.$(end).focus();
    h.$(end).dispatch("keyup", { key: " " });
    await h.advance(2000);
    plainClick(h, control.page(h));
    assert.equal(h.pause.on(), true);
  });
}

// Two unchanged controls with no shared action revisions let both fingers
// finish. Use the page's actual document and the same public binder as Drive.
for (const explicit of [true, false]) {
  test(`two fingers on two unchanged controls each activate only their own control (${explicit ? "with IDs" : "without IDs"})`, async () => {
    const h = await pairedPaused(), acts = [];
    const bind = h.win.DeskDriveView.pointerActions(h.document);
    const buttons = ["first", "second"].map((name) => {
      const button = h.document.createElement("button");
      button.setAttribute("data-bound", name);
      h.document.body.appendChild(button);
      bind(button, () => acts.push(name), () => name);
      return button;
    });
    buttons.forEach((btn, index) => contact(btn, "pointerdown", 2 + index));
    buttons.forEach((btn, index) => contact(btn, "pointerup", 2 + index));
    if (explicit) contact(buttons[1], "click", 3);
    else plainClick(h, buttons[1]);
    assert.deepEqual(acts, ["second"]);
    if (explicit) contact(buttons[0], "click", 2);
    else plainClick(h, buttons[0]);
    assert.deepEqual(acts, ["second", "first"]);
  });
}

// ---- A lost keyup -------------------------------------------------------------

test("a keyup lost to another window: the next keydown that says repeat false is a fresh press", async () => {
  const h = await paired();
  h.$("dictate").dispatch("keydown", { key: "Enter", repeat: false });
  h.$("dictate").click();
  assert.equal(h.recs.length, 1);
  // The keyup never arrives; the fresh Enter on the control that now shows Stop.
  h.$("dictate").dispatch("keydown", { key: "Enter", repeat: false });
  h.$("dictate").click();
  assert.equal(h.rec().aborts, 1, "the fresh press stopped it");
});

test("window blur and a hidden page forget the held key", async () => {
  for (const loss of ["window:blur", "visibilitychange"]) {
    const h = await paired();
    control.page(h).dispatch("keydown", { key: "Enter" });
    control.page(h).click();
    assert.equal(h.pause.on(), true);
    if (loss === "visibilitychange") h.document.visibilityState = "hidden";
    h.document.dispatchCapture(loss, {});
    h.document.visibilityState = "visible";
    control.page(h).dispatch("keydown", { key: "Enter" });
    control.page(h).click();
    assert.equal(h.pause.on(), false, loss + ": the fresh Enter resumed");
  }
});
