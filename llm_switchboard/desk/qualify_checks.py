"""The qualification run's checks: the terminal driver, screen predicates and each fact's probe."""

from contextlib import contextmanager
from dataclasses import dataclass, field
import re
import uuid
from .bounded_read import read_bounded
from .command_protocol import CommandReason, CommandStepStatus, ModelSwitch
from .command_rule import CommandName
from .durable_write import write_durably
from .qualify_channel import BARRIER_FILE, DECLINE_PROMPT, EVIDENCE_FILE, EVIDENCE_LIMIT, FAULT_FILE, REQUEST_FILE, OWN_RUNNER, OWN_PROMPT, QUEUE_PROMPT, write_probe_json
from .shallow_json import loads_shallow
from .terminal_status import status_rows
from .qualify_runtime import Budget, POLL_SECONDS, DeadlineReached, HAIKU, Launch, PANE, QualifyFailure, SONNET, Scope, WIDTH


# The screen while the desk step's PreModelSwitch hooks run (2.1.337): a
# modal strip replaces the composer and the "Switch model?" dialog waits
# behind it, so the 3 s delay is observable only as this text.
HOOKS_HELD = "Running PreModelSwitch hooks"
WARM_HAIKU = "Reply only QUA44, no tools."
APPLIED_HOLD_SECONDS = 0.4
# The final pinned-binary recheck and the scope cleanup (CLEANUP_SECONDS) follow.
OPTIONAL_RESERVE_SECONDS = 45
SUBMIT_RETRIES = 3
SUBMIT_SETTLE_SECONDS = 0.5
_FAST = frozenset({"fast", "fast-mode"})


class Terminal:
    def __init__(self, scope: Scope, launch: Launch, budget: Budget):
        self.scope, self.launch, self.budget = scope, launch, budget

    @contextmanager
    def optional_window(self, reserve: float):
        full = self.budget
        self.budget = full.reserving(reserve)
        try:
            yield
        finally:
            self.budget = full

    def settle(self, seconds: float) -> None:
        stop = self.budget.runtime.clock() + seconds
        while self.budget.runtime.clock() < stop:
            self.budget.remaining()
            self.budget.runtime.sleep(POLL_SECONDS)

    def tmux(self, *args: str) -> str:
        result = self.budget.command((*self.scope.tmux, *args), self.launch.env, maximum=1)
        if result.code != 0:
            raise QualifyFailure("private tmux call failed")
        return result.text

    def capture(self) -> str:
        return self.tmux("capture-pane", "-p", "-t", PANE)

    def keys(self, *keys: str) -> None:
        self.tmux("send-keys", "-t", PANE, *keys)

    def type(self, text: str, *, submit=True, resend=False) -> None:
        self.tmux("send-keys", "-l", "-t", PANE, "--", text)
        if not submit:
            return
        self.keys("Enter")
        # An Enter sent while Claude is still redrawing after a command can be
        # lost (seen on 2.1.337), leaving the text in the composer. Only a plain
        # prompt that is meant to reach the model asks for a resend: a hook-dropped
        # prompt comes back into the composer on purpose, and a slash command's
        # picker or dialog may simply not have drawn yet.
        if not resend:
            return
        for _ in range(SUBMIT_RETRIES):
            self.budget.runtime.sleep(SUBMIT_SETTLE_SECONDS)
            if not _composer_holds(self.capture(), text):
                return
            self.keys("Enter")

    def clear_composer(self) -> None:
        # A prompt a hook drops comes back as text in the composer, where the
        # next typed prompt would be appended to it.
        self.keys("C-u")
        self.screen(_idle, "the dropped prompt stayed in the composer", 3)

    def wait(self, test, failure: str, seconds=10):
        return self.budget.wait(test, failure, seconds)

    def screen(self, match, failure: str, seconds=10, hold=0.0) -> str:
        def check():
            capture = self.capture()
            if not match(capture):
                return None
            if hold:
                self.budget.runtime.sleep(hold)
                capture = self.capture()
            return capture if match(capture) else None
        return self.wait(check, failure, seconds)

    def events(self) -> list[dict]:
        raw = read_bounded(self.scope.folder / EVIDENCE_FILE, EVIDENCE_LIMIT)
        data = loads_shallow(raw, 6) if raw else []
        if not isinstance(data, list) or any(not isinstance(event, dict) for event in data):
            raise QualifyFailure("invalid disposable probe evidence")
        return data

    def find(self, kind: str, start=0, **fields):
        return next((event for event in self.events()[start:] if event.get("event") == kind
                     and all(event.get(k) == v for k, v in fields.items())), None)

    def step(self, session, name, arg="", model_switch=ModelSwitch.TERMINAL, *, stale=False) -> str:
        ticket = uuid.uuid4().hex
        write_probe_json(self.scope.folder / REQUEST_FILE, {"ticket": ticket, "session": session, "name": name,
                         "arg": arg, "model_switch": model_switch, "stale": stale})
        return ticket


class OverlapUnsettled(QualifyFailure):
    """A failed optional case did not leave a proved idle editor."""


@dataclass
class Checks:
    report: object
    failed: bool = False
    optional_failures: bool = False
    overlap_unsettled: bool = False
    labels: list[str] = field(default_factory=list)

    def check(self, label, test, *, optional=False):
        self.labels.append(label)
        try:
            evidence = test()
        except DeadlineReached:
            raise
        except QualifyFailure as exc:
            self.report(f"FAIL {label}: {exc}")
            if optional:
                self.optional_failures = True
                self.overlap_unsettled |= isinstance(exc, OverlapUnsettled)
            else:
                self.failed = True
            return None
        self.report(f"PASS {label}: {evidence}")
        return evidence

    def skip(self, label, reason):
        self.report(f"SKIP {label}: {reason}")


def _idle(screen: str) -> bool:
    prompts = re.findall(r"^❯([^\n]*)$", screen, re.MULTILINE)
    return bool(prompts) and not prompts[-1].strip() and status_rows(screen, WIDTH) is not None


def _composer_holds(screen: str, text: str) -> bool:
    # The composer is the last "❯" row; earlier ones are echoes of history.
    rows = re.findall(r"^❯ ?(.*)$", screen, re.MULTILINE)
    return bool(rows) and bool(rows[-1].strip()) and rows[-1].strip().startswith(text.strip()[:40])


def _switched(screen: str, target: str) -> bool:
    # The command's own result row, after the newest echo of the typed command.
    echoes = list(re.finditer(rf"^❯ /model {target}\s*$", screen, re.IGNORECASE | re.MULTILINE))
    return bool(echoes) and bool(re.search(rf"\bSet model to {target}\b", screen[echoes[-1].end():], re.IGNORECASE))


def _saved_model(term: Terminal):
    # Claude saves every applied "/model X" to the user settings. Unlike a result
    # row on screen, that file can't be an earlier identical command's leftover
    # (the new echo only appears once the confirmation dialog is answered).
    raw = read_bounded(term.scope.folder / "home" / ".claude" / "settings.json", 64 * 1024)
    current = loads_shallow(raw, 10) if raw else {}
    return current.get("model") if isinstance(current, dict) else None


def _model(screen: str, expected: str) -> bool:
    # Only the idle footer or current switched-model banner counts, never
    # a historical command echo. Use /model picker for the final proof below.
    return _idle(screen) and any(re.search(rf"\b{expected}\b", row, re.IGNORECASE)
                                 for row in status_rows(screen, WIDTH) or ())


def _own_runs(term: Terminal) -> str:
    mark = len(term.events())
    term.type(OWN_PROMPT)
    term.wait(lambda: term.find("own-done", mark), "caller did not finish its own run")
    if (not term.find("command-run", mark, origin="plugin", plugin=OWN_RUNNER, command="effort")
            or term.find("own-hook", mark)):
        raise QualifyFailure("hook origin or self re-entry differed")
    # The dropped prompt comes back into the composer together with the engine's
    # notice, up to a couple of seconds after the caller's own run is done.
    term.screen(lambda s: "Prompt dropped by a hook: qualification caller" in s, "the caller's prompt drop never showed", 6)
    term.clear_composer()
    return "second plugin observed caller-origin effort; caller's own hook was skipped"


def _finished(term: Terminal, ticket: str, outcome: str = CommandStepStatus.FINISHED):
    term.wait(lambda: term.find("result", ticket=ticket), "runner result missing")
    result = term.find("step-done", ticket=ticket, outcome=outcome)
    if not result:
        raise QualifyFailure("guard completion did not match the expected status")
    if outcome == CommandStepStatus.FINISHED and not term.find("result", ticket=ticket, outcome="done"):
        raise QualifyFailure("runner did not report done for a finished step")
    return result


def _saved_effort(term: Terminal):
    # 2.1.337 saves `/effort X` per model under modelSettings (the top-level
    # effortLevel is only the launch default and never moves), so read Haiku's.
    raw = read_bounded(term.scope.folder / "home" / ".claude" / "settings.json", 64 * 1024)
    current = loads_shallow(raw, 10) if raw else {}
    models = current.get("modelSettings") if isinstance(current, dict) else None
    if not isinstance(models, dict):
        return None
    entries = [v.get("effortLevel") for k, v in models.items() if isinstance(v, dict) and HAIKU in k]
    return entries[0] if len(entries) == 1 else None


def _decline(term: Terminal) -> str:
    session = term.launch.session
    # Positive control: an in-window declaration does change the live setting, so
    # an unchanged setting after the stale one means a decline, not a no-op.
    _finished(term, term.step(session, CommandName.EFFORT, "low"))
    if _saved_effort(term) != "low":
        raise QualifyFailure("a guarded effort change did not apply, so a decline would prove nothing")
    ticket = term.step(session, CommandName.EFFORT, "medium", stale=True)
    if _finished(term, ticket, CommandStepStatus.DECLINED)["reason"] != CommandReason.EXECUTION_TIMING:
        raise QualifyFailure("guard did not decline the stale declaration for execution timing")
    if not term.find("result", ticket=ticket, outcome="declined"):
        raise QualifyFailure("the runner did not report the stale declaration as declined")
    # This is the live built-in's setting, not the tool receipt.
    if _saved_effort(term) != "low":
        raise QualifyFailure("declined effort changed or could not verify the setting")
    mark = len(term.events())
    term.type(DECLINE_PROMPT)
    observed = term.wait(lambda: term.find("decline-return", mark), "the real command.run caller did not return")
    if observed.get("matched") is not True:
        raise QualifyFailure("the real command.run caller did not receive the decline text")
    term.screen(lambda s: "Prompt dropped by a hook: qualification decline caller" in s,
                "the disposable decline caller did not drop its prompt", 6)
    term.clear_composer()
    if _saved_effort(term) != "low":
        raise QualifyFailure("the disposable caller's declined effort changed the setting")
    mark = len(term.events())
    term.type(QUEUE_PROMPT, resend=True)
    term.wait(lambda: term.find("own-done", mark), "no queued call completed after a live turn", 30)
    events = term.events()[mark:]
    order = [e["event"] for e in events if e["event"] in {"queue-attempt", "turn-complete"}
             or (e["event"] == "command-run" and e.get("plugin") == OWN_RUNNER and e.get("command") == "effort")]
    if order != ["queue-attempt", "turn-complete", "command-run"] or term.find("queue-raced", mark):
        raise QualifyFailure("a run from an active turn did not queue to execution after turn completion")
    term.screen(_idle, "queued command did not return to the idle editor")
    return ("an in-window effort change applied and a stale one was declined and left it unchanged; "
            "the disposable caller received the actual decline text; "
            "a mid-turn call reached its hook after turn completion")


def _inject(term: Terminal, kind: str) -> int:
    """Send one synthetic desk event and prove the probe channel delivered it, so a
    later miss is the hook's or the model's, never an injection that didn't happen."""
    mark = len(term.events())
    write_durably(term.scope.folder / FAULT_FILE, kind.encode("ascii"))
    term.wait(lambda: term.find("injected", mark, fault=kind), "the probe channel did not inject the synthetic event")
    return mark


def _reply(term: Terminal, marker: str) -> None:
    term.screen(lambda s: _idle(s) and re.search(rf"^\s*[●•]\s+{marker}\s*$", s, re.MULTILINE),
                f"the event reached the model but Haiku did not render {marker}")


def _fail_open(term: Terminal) -> str:
    mark = _inject(term, "catch")
    term.wait(lambda: term.find("catch", mark), "the hook never saw the injected event, so its catch could not run")
    term.screen(lambda s: _idle(s) and "Prompt dropped by a hook: qualification caught failure" in s,
                "the catch ran but the engine did not report the drop")
    if term.find("turn-start", mark):
        raise QualifyFailure("a caught hook failure reached the model")
    mark = _inject(term, "throw")
    term.wait(lambda: term.find("throw", mark), "the throwing hook never saw the injected event")
    term.wait(lambda: term.find("turn-start", mark), "the hook threw but the event was not forwarded to the model", 35)
    term.wait(lambda: term.find("turn-complete", mark), "the forwarded event never completed a Haiku turn", 35)
    _reply(term, "QUA42")
    mark = _inject(term, "timeout")
    term.wait(lambda: term.find("timeout-start", mark), "the over-budget hook never saw the injected event")
    term.wait(lambda: term.find("turn-start", mark),
              "the hook overran its budget but the event was not forwarded to the model", 40)
    term.wait(lambda: term.find("turn-complete", mark), "the forwarded event never completed a Haiku turn", 40)
    _reply(term, "QUA45")
    return "caught failure dropped; uncaught throw and hook overrun reached Haiku"


def _clear(term: Terminal, pid: int) -> str:
    old = term.launch.session
    start = term.find("session-start", session=old)
    if (not start or not isinstance(start.get("instance"), str) or not start["instance"]
            or type(start.get("entered")) is not int or start["entered"] != 1):
        raise QualifyFailure("the original observer's single session.start entry was not proved")
    mark = len(term.events())
    done = _finished(term, term.step(old, CommandName.CLEAR))
    new = done["session"]
    if not new or new == old or not term.find("session-end", mark, session=old, reason="clear"):
        raise QualifyFailure("clear had no changed session id or matching session.end")
    term.wait(lambda: term.budget.runtime.session(term.scope.folder, pid) == new, "new session id not in registry")
    term.screen(_idle, "the cleared session did not return to an idle editor", 10)
    nonce = uuid.uuid4().hex
    write_durably(term.scope.folder / BARRIER_FILE, nonce.encode("ascii"))
    witness = term.wait(lambda: term.find("observer-barrier", mark, nonce=nonce),
                        "no positive post-clear response from the original observer")
    if witness.get("instance") != start["instance"] or witness.get("session") != new:
        raise QualifyFailure("the post-clear observer instance or session did not match")
    if type(witness.get("entered")) is not int or witness["entered"] != 1:
        raise QualifyFailure("the post-clear entry count did not prove no new session.start")
    return "guard and registry agree on the successor; the same observer counted one session.start across clear"


def _confirm(term: Terminal, capture: str | None = None) -> None:
    capture = term.capture() if capture is None else capture
    if "Switch model?" in capture:
        if not re.search(r"^\s*❯\s*1\.\s*Yes\b", capture, re.MULTILINE):
            raise QualifyFailure("unrecognized model confirmation selector")
        term.keys("Enter")


def _current_model(term: Terminal, target: str) -> None:
    # The selected model in an idle picker is independent of `to_model` in
    # PreModelSwitch (an attempted switch) and of scrollback messages.
    term.screen(_idle, "model switch left no idle editor")
    if _model(term.capture(), target):
        return
    term.type("/model")
    def selected(screen):
        return bool(re.search(rf"^\s*[^\n]*\b{target}\b[^\n]*(?:✔|✓|current(?:ly)? selected)",
                              screen, re.IGNORECASE | re.MULTILINE))
    try:
        term.screen(selected, f"could not verify selected {target} in the model picker", 3)
    finally:
        term.keys("Escape")
    # Anything typed while the picker is still closing would be read as its keys.
    term.screen(lambda s: _idle(s) and "Select model" not in s, "the model picker did not close", 5)


def _typed_model(term: Terminal, target: str) -> None:
    mark = len(term.events())
    term.type(f"/model {target}")
    # First wait for the runtime to run this command. An idle-looking editor
    # right after Enter also precedes the confirmation dialog, so only the
    # dialog or the applied (saved) model settles it.
    term.wait(lambda: term.find("command-run", mark, command="model", origin="composer"),
              "typed model command never ran", 5)
    # Keys sent while Claude is still finishing the command are lost, so the
    # applied state (idle, saved, result row shown) must hold across two reads.
    applied = lambda s: (_idle(s) and "Switch model?" not in s and _saved_model(term) == target
                         and _switched(s, target))
    term.screen(lambda s: "Switch model?" in s or applied(s), "typed model switch did not settle", hold=APPLIED_HOLD_SECONDS)
    if "Switch model?" in term.capture():
        _confirm(term)
        term.screen(applied, "confirmed model switch did not complete", hold=APPLIED_HOLD_SECONDS)
    _current_model(term, target)


def _pre_event(event, target: str, session: str) -> bool:
    def matches(value):
        return isinstance(value, str) and re.search(rf"(?:^|[- ]){target}(?:$|[- ])", value, re.IGNORECASE)
    return (event.get("event") == "pre-model" and event.get("source") == "command"
            and event.get("session") == session and bool(matches(event.get("target")))
            and type(event.get("warm")) is bool and type(event.get("observed_ms")) is int)


def _warm(term: Terminal, prompt: str) -> None:
    # "Switch model?" asks only when the current model holds a cached turn: right
    # after a switch that has had no turn, a further switch opens no dialog even
    # though PreModelSwitch reports prompt_cache_warm. One tiny turn warms it.
    mark = len(term.events())
    term.type(prompt, resend=True)
    term.wait(lambda: term.find("turn-complete", mark), "warming turn did not complete", 25)
    term.screen(_idle, "warming turn did not return to the editor")


def _terminal_model(term: Terminal) -> str:
    session = term.launch.session
    # Every turn stays on Haiku. The desk switches away from the warmed Haiku;
    # the typed switch back is the other side of fact 17 and ends on Haiku.
    _warm(term, WARM_HAIKU)
    mark = len(term.events())
    ticket = term.step(session, CommandName.MODEL, SONNET)
    term.wait(lambda: term.find("checked", ticket=ticket), "guard did not check the model declaration")
    def observed():
        return next((e for e in term.events()[mark:] if _pre_event(e, SONNET, session)
                     and e.get("requested") == SONNET), None)
    pre = term.wait(observed, "matching command PreModelSwitch without required fields")
    if pre["warm"]:
        term.screen(lambda s: "Switch model?" in s, "terminal evidence did not leave the warm dialog for the operator")
        if term.find("step-done", ticket=ticket):
            raise QualifyFailure("terminal evidence incorrectly allowed the warm model switch")
        _confirm(term)
    done = _finished(term, ticket)
    opened, closed = done.get("opened_ms"), done.get("closed_ms")
    if type(opened) is not int or type(closed) is not int or not opened <= pre["observed_ms"] < closed:
        raise QualifyFailure("PreModelSwitch was not inside the open desk step")
    _current_model(term, SONNET)
    # A typed switch reports the same `source: command` with its own model and session.
    mark = len(term.events())
    _typed_model(term, HAIKU)
    typed = [e for e in term.events()[mark:] if _pre_event(e, HAIKU, session) and e.get("requested") == HAIKU]
    if not typed:
        raise QualifyFailure("a typed model switch reported no matching command PreModelSwitch")
    return ("desk and typed command PreModelSwitch matched their model and session, the desk one inside "
            "its open step; Haiku selected")


_QUEUED_COMMAND = re.compile(rf"^\s*(?:[❯›⏵]\s*)?/model {HAIKU}\b[^\n]*\bqueued\b|"
                             rf"\bqueued\b[^\n]*/model {HAIKU}\b", re.IGNORECASE | re.MULTILINE)
_QUEUED_SELECTION = re.compile(r"\bHaiku\b[^\n]*\bqueued\b|\bqueued\b[^\n]*\bHaiku\b",
                               re.IGNORECASE)


def _acceptance(term: Terminal, queued, failure: str) -> tuple[int, int]:
    if queued(term.capture()):
        raise QualifyFailure("competitor acceptance was already visible before submission")
    before = term.budget.runtime.wall_ms()
    term.keys("Enter")
    term.screen(queued, failure, 1)
    return before, term.budget.runtime.wall_ms()


def _queued_command(term: Terminal) -> tuple[int, int]:
    command = f"/model {HAIKU}"
    term.type(command, submit=False)
    # Only the composer row counts, not an earlier "/model haiku" echo.
    term.screen(lambda s: _composer_holds(s, command), "the composer never showed the typed competitor", 1)
    return _acceptance(term, _QUEUED_COMMAND.search, "submitted competitor was not visibly queued")


def _config_model(term: Terminal) -> tuple[int, int]:
    def panel(screen):
        return (re.search(r"^\s*❯?\s*Model\s{2,}", screen, re.MULTILINE)
                and re.search(r"\b(?:Config|Settings)\b", screen))

    if panel(term.capture()):
        raise QualifyFailure("a /config Model row was already visible before the probe")
    term.type("/config")
    screen = term.screen(panel, "listed /config did not open with a visible Model row", 1)
    for _ in range(16):
        if re.search(r"^\s*❯\s*Model\s{2,}", screen, re.MULTILINE):
            break
        term.keys("Down")
        screen = term.capture()
    else:
        raise QualifyFailure("listed /config Model row could not be selected")
    term.keys("Enter")
    for _ in range(12):
        screen = term.capture()
        if re.search(r"^\s*❯(?!\s*Model\s{2,})[^\n]*\bHaiku\b", screen, re.IGNORECASE | re.MULTILINE):
            break
        term.keys("Down")
    else:
        raise QualifyFailure("listed /config Model row did not offer a selectable Haiku")
    # A plain `Model  Haiku` row was already true before any input. Require
    # fresh positive evidence of accepting this selection for later execution.
    return _acceptance(term, _QUEUED_SELECTION.search,
                       "listed /config Model row did not show a newly queued selection")


def _overlap(term: Terminal, session: str, competitor, *, prepare=lambda: None) -> str:
    ticket = None
    try:
        # Warm Haiku, switch away to Sonnet, then let the competitor switch
        # back. No prompt is sent on the competing model.
        _typed_model(term, HAIKU)
        _warm(term, WARM_HAIKU)
        prepare()
        mark = len(term.events())
        ticket = term.step(session, CommandName.MODEL, SONNET, ModelSwitch.ALLOWED)
        return _overlap_open(term, session, competitor, ticket, mark)
    except DeadlineReached:
        raise
    except QualifyFailure as original:
        if not _settle(term, ticket):
            raise OverlapUnsettled(f"{original}; could not prove an idle editor after recovery") from original
        raise


def _settle(term: Terminal, ticket: str | None) -> bool:
    """Poll the modal and settlement together; the modal can prevent completion."""
    confirming = escaped = False

    def settled():
        nonlocal confirming, escaped
        screen = term.capture()
        if "Switch model?" in screen:
            if not confirming:
                _confirm(term, screen)
                confirming = True
            return False
        confirming = False
        if ticket and (not term.find("result", ticket=ticket) or
                       (term.find("checked", ticket=ticket) and not term.find("step-done", ticket=ticket))):
            return False
        if _idle(screen) and not (_QUEUED_COMMAND.search(screen) or _QUEUED_SELECTION.search(screen)):
            return True
        if not escaped:
            term.keys("Escape")
            term.keys("C-u")
            escaped = True
        return False

    try:
        def stable():
            if not settled():
                return False
            term.settle(APPLIED_HOLD_SECONDS)
            return settled()
        return bool(term.wait(stable, "recovery did not settle", 8))
    except DeadlineReached:
        raise
    except QualifyFailure:
        return False


def _overlap_open(term: Terminal, session: str, competitor, ticket: str, mark: int) -> str:
    term.wait(lambda: term.find("checked", ticket=ticket), "the desk model step never opened")
    term.screen(lambda s: HOOKS_HELD in s, "the delayed desk model step was not held in its PreModelSwitch hooks", 2)
    submitted, seen = competitor(term)
    # If confirmation prevents completion, don't confirm it as part of a
    # passing test. Only recovery may intervene in the desk switch.
    done = _finished(term, ticket)
    opened, closed = done.get("opened_ms"), done.get("closed_ms")
    if (type(opened) is not int or type(closed) is not int or
            not opened < submitted <= seen < closed):
        raise QualifyFailure("terminal acceptance was not proved while the desk step was open")

    def competitor_hook():
        events = term.events()[mark:]
        desk = [e for e in events if _pre_event(e, SONNET, session) and e.get("requested") == SONNET
                and e.get("warm") is True and opened <= e["observed_ms"] < closed]
        rivals = [e for e in events if _pre_event(e, HAIKU, session)]
        if any(e["observed_ms"] <= closed for e in rivals):
            raise QualifyFailure("the competing PreModelSwitch overlapped the desk step")
        return desk and rivals

    term.wait(competitor_hook, "matching warm desk and later competitor hooks were not both observed", 5)
    _confirm(term)
    # /config can remain open after a queued Model selection finishes.
    if "Switch model?" not in term.capture() and not _idle(term.capture()):
        term.keys("Escape")
    _current_model(term, HAIKU)
    return "accepted on screen inside the guard window; competitor hook followed closure; Haiku selected"


def _switch_fast(term: Terminal, command: str) -> None:
    term.type(f"/{command} on")
    term.screen(lambda s: bool(re.search(r"\bfast mode\b[^\n]*\b(?:enabled|on)\b", s, re.IGNORECASE)),
                "listed fast-mode command did not show promotion turned on", 4)


def _checks(term: Terminal, pid: int, checks: Checks) -> tuple[bool, bool]:
    checks.check("fact 12 / own-run re-entry", lambda: _own_runs(term))
    checks.check("fact 13 / execution-time decline", lambda: _decline(term))
    checks.check("fact 14 / hook failure and catch", lambda: _fail_open(term))
    checks.check("fact 17 / command PreModelSwitch", lambda: _terminal_model(term))
    # Do the clear check before the overlap driving so a stuck optional modal
    # doesn't contaminate mandatory evidence (or the next test turns).
    clear = checks.check("fact 20 / session identity on clear", lambda: _clear(term, pid))
    if checks.failed or not clear:
        checks.skip("model overlap", "required runtime facts did not pass")
        return False, False
    # An optional probe that hangs must not cost the general pass: it gets a
    # budget that ends early, leaving time for the binary recheck and teardown.
    with term.optional_window(OPTIONAL_RESERVE_SECONDS):
        _optional_checks(term, pid, checks)
    return True, not checks.optional_failures


def _optional_checks(term: Terminal, pid: int, checks: Checks) -> None:
    session = term.budget.runtime.session(term.scope.folder, pid)
    listed = term.find("command-list")
    commands = listed and listed.get("commands")
    checks.check("model overlap / composer", lambda: _overlap(term, session, _queued_command), optional=True)
    for label, names, drive in (("/config Model row", {"config"}, _config_model), ("fast mode", _FAST, _queued_command)):
        if isinstance(commands, list) and not names.intersection(commands):
            checks.skip(f"model overlap / {label}", "not listed by command.list()")
        elif checks.overlap_unsettled:
            checks.report(f"FAIL model overlap / {label}: unproved; previous probe did not return to a proved idle editor")
        elif not isinstance(commands, list):
            checks.optional_failures = True
            checks.report(f"FAIL model overlap / {label}: command inventory unproved")
        else:
            fast = next(iter(sorted(names.intersection(commands))))
            prepare = (lambda: _switch_fast(term, fast)) if names == _FAST else (lambda: None)
            checks.check(f"model overlap / {label}", lambda: _overlap(term, session, drive, prepare=prepare),
                         optional=True)
