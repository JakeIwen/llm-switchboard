"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const { harness, listening, flush, snap } = require("./controller_harness.js");
const L = require("../../llm_switchboard/desk/static/conversation_logic.js");
const { PATH } = require("../../llm_switchboard/desk/static/conversation.js");
const { COMMAND, EV, PHASE, LIMITS, CUE } = L;

for (const [cmd, spoken, draft] of [[COMMAND.SEND, "send it", "hello"], [COMMAND.SEND, "send it", ""],
  [COMMAND.SEND, "send it", "/unsafe"], [COMMAND.SCRATCH, "scratch that", "hello"],
  [COMMAND.READBACK, "read it back", "hello"], [COMMAND.READBACK, "read it back", ""]]) {
  test(`tapped ${cmd} follows the spoken branch for ${JSON.stringify(draft)}`, () => {
    const c = Object.assign(L.initial(), { phase: PHASE.LISTENING, draft, freshUntil: 15000, turnAt: 12000,
      snap: snap(), dest: { session_id: "s1", generation: 3, epoch: "e1" } });
    const facts = { now: 1000, voice: true };
    const tapped = L.reduce(c, { ...facts, type: EV.COMMAND, command: cmd });
    const heard = L.reduce(c, { ...facts, type: EV.RESULT, final: true, text: spoken });
    assert.deepEqual(tapped, heard);
    assert.notEqual(tapped.c.phase, PHASE.LISTENING);
    if (cmd !== COMMAND.SEND) {
      assert.equal(tapped.c.idleAt, facts.now + LIMITS.IDLE_MS);
      assert.equal(tapped.c.turnAt, c.turnAt);
    }
  });
}

test("commands outside listening are ignored, even when the active grant is stale", () => {
  for (const phase of Object.values(PHASE).filter((p) => p !== PHASE.LISTENING)) {
    const c = { ...L.initial(), phase, freshUntil: 100 };
    assert.deepEqual(L.reduce(c, { type: EV.COMMAND, command: COMMAND.SCRATCH, now: 1000 }), { c, fx: [] });
  }
});

test("interim and stale draft taps do not arm a send; final words need a new tap", async () => {
  const h = await listening(harness());
  await h.hear("first");
  h.rec().result("second", false);
  h.ctl.command(COMMAND.SEND, "first");
  assert.equal(h.phase(), PHASE.LISTENING);
  assert.equal(h.pending(PATH.TICKET).length, 0);
  await h.hear("second");
  h.ctl.command(COMMAND.SEND, "first");
  assert.equal(h.pending(PATH.TICKET).length, 0);
  h.ctl.command(COMMAND.SEND, "first second");
  assert.equal(h.pending(PATH.TICKET).length, 1);
});

for (const tapFirst of [true, false]) {
  test(`only one voice POST when ${tapFirst ? "tap" : "spoken command"} wins`, async () => {
    const h = await listening(harness());
    await h.hear("hello");
    const mic = h.rec();
    const press = () => h.ctl.command(COMMAND.SEND, "hello");
    const speak = () => mic.result("send it");
    if (tapFirst) { press(); speak(); } else { speak(); press(); }
    mic.result("late words");
    mic.fire("end");
    await flush();
    assert.equal(mic.aborts, 1);
    assert.equal(h.recs.length, 1);
    assert.equal(h.view().draft, "hello");
    assert.equal(h.all(PATH.TICKET).length, 1);
    await h.answer(PATH.TICKET, 200, { ticket: "t" });
    assert.equal(h.all(PATH.SEND).length, 1);
    assert.equal(h.pending(PATH.SEND)[0].body.confirm, "voice");
  });
}

test("tap Scratch closes the old mic and only the cue completion and guard reopen it", async () => {
  const h = await listening(harness());
  await h.hear("hello");
  h.ctl.command(COMMAND.SCRATCH);
  assert.equal(h.utt().text, CUE.CLEARED);
  h.rec().result("late");
  h.rec().fire("end");
  assert.equal(h.view().draft, "");
  await h.finish();
  await h.advance(LIMITS.GUARD_MS - 1);
  assert.equal(h.recs.length, 1);
  await h.advance(1);
  assert.equal(h.recs.length, 2);
});

for (const text of ["Scratch that.", "  SCRATCH\tTHAT! ", "Last thought, scratch that.", "Last thought—scratch that!"]) {
  test(`a final ${JSON.stringify(text)} clears both the old draft and any same-result prefix`, async () => {
    const h = await listening(harness());
    await h.hear("previous words");
    h.rec().result(text, false);
    assert.equal(h.view().draft, "previous words");
    assert.equal(h.view().interim, text);
    await h.hear(text);
    assert.equal(h.view().draft, "");
    assert.equal(h.view().interim, "");
    assert.equal(h.utt().text, CUE.CLEARED);
    assert.equal(h.all(PATH.TICKET).length, 0);
  });
}

test("nonterminal scratch and a suffix of a different word remain draft text", async () => {
  const h = await listening(harness());
  await h.hear("Scratch that idea.");
  await h.hear("Don't underscratch that.");
  await h.hear("Prefixed send it.");
  assert.equal(h.view().draft, "Scratch that idea. Don't underscratch that. Prefixed send it.");
  assert.equal(h.all(PATH.TICKET).length, 0);
});
