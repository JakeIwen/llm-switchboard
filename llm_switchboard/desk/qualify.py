"""Run the desk's disposable, process-pinned qualification on Pi systemd.

The user scope, not a process name or socket scan, owns cleanup. The runtime
adapter is injectable; no fake can turn missing evidence into a passing check.
"""

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid

from ..screen import DESK_WARNING_ACCEPT_OPTION, desk_startup_selection
from .bounded_read import read_bounded
from .child_process import TERM_GRACE_SECONDS, run_bounded
from .command_protocol import CommandStepStatus, ModelSwitch
from .command_rule import CommandName
from .config import DeskConfig
from .durable_write import write_durably
from .linux_process import read_process
from .qualification import QualificationError, VERSION_PATTERN, VersionQualification, read_qualifications, record_qualification
from .qualify_channel import (
    EVIDENCE_FILE, EVIDENCE_LIMIT, FAULT_FILE, OBSERVER_KEY_ENV, REQUEST_FILE, OWN_RUNNER,
    OWN_PROMPT, QUEUE_PROMPT, probe_plugins, write_probe_json,
)
from .run_lock import RunLockHeld, probe
from .session_identity import installed_claude_path, read_session_file
from .shallow_json import loads_shallow
from .terminal_status import status_rows

RUN_SECONDS = 300
SCOPE_SECONDS = 360
CLEANUP_SECONDS = 10
TERM_SECONDS = 2
POLL_SECONDS = 0.08
SCOPE_PREFIX = "llm-switchboard-qualify-"
SCOPE_SUFFIX = ".scope"
RUN_ROOT = "llm-switchboard-qualify"
RUN_FILE = "scope"
_RUN_ID = re.compile(r"[a-z0-9_]{8}")  # tempfile.mkdtemp's random suffix
CGROUP_ROOT = Path("/sys/fs/cgroup")
PANE = "probe:0.0"
WIDTH = 160
HEIGHT = 45
DELAY_ENV = "LLM_SWITCHBOARD_DESK_GUARD_SWITCH_DELAY_MS"
MODEL_DELAY_MS = 3000
HAIKU = "haiku"
SONNET = "sonnet"
# The screen while the desk step's PreModelSwitch hooks run (2.1.337): a
# modal strip replaces the composer and the "Switch model?" dialog waits
# behind it, so the 3 s delay is observable only as this text.
HOOKS_HELD = "Running PreModelSwitch hooks"
WARM_HAIKU = "Reply only QUA44, no tools."
WARM_SONNET = "Reply only QUA46, no tools."
APPLIED_HOLD_SECONDS = 0.4
SUBMIT_RETRIES = 3
SUBMIT_SETTLE_SECONDS = 0.5
_FAST = frozenset({"fast", "fast-mode"})


class QualifyFailure(Exception):
    """A fixed explanation; never includes Claude output or a credential."""


class DeadlineReached(QualifyFailure):
    pass


class LaunchUnsettled(QualifyFailure):
    """The scope-creating child has not yet been reaped."""


@dataclass(frozen=True)
class Answer:
    code: int | None
    text: str = ""


class Runtime:
    """The sole systemd, tmux, cgroup and process adapter for the controller."""

    clock = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)

    @staticmethod
    def command(argv, env, timeout) -> Answer:
        result = run_bounded(argv, env=env, deadline_seconds=timeout, stdout_limit=64 * 1024, stderr_limit=4096)
        if (argv[0] == "systemd-run" and result.timed_out
                and not result.child.reaped.wait(TERM_GRACE_SECONDS + 0.25)):
            # A still-running systemd-run must not race a proof that the
            # scope has not appeared yet.
            raise LaunchUnsettled("scope launch did not settle")
        return Answer(None if result.timed_out or result.stdout_overflow else result.returncode,
                      result.stdout.decode("utf-8", errors="replace"))

    @staticmethod
    def process(config: DeskConfig, pid: int):
        return read_process(config.proc_dir, pid)

    @staticmethod
    def session(folder: Path, pid: int):
        record = read_session_file(folder / "home" / ".claude" / "sessions", pid)
        return record.get("sessionId") if record else None

    @staticmethod
    def members(path: Path) -> set[int] | None:
        try:
            raw = read_bounded(path / "cgroup.procs", 64 * 1024)
        except OSError as exc:
            raise QualifyFailure("could not read the scope cgroup") from exc
        if raw is None:
            # A present cgroup with an unreadable/missing interface isn't gone.
            try:
                path.lstat()
            except FileNotFoundError:
                return None
            raise QualifyFailure("the scope cgroup has no readable cgroup.procs")
        if any(not pid.isdigit() or len(pid) > 12 for pid in raw.split()):
            raise QualifyFailure("invalid scope membership")
        return {int(pid) for pid in raw.split()}


@dataclass
class Budget:
    runtime: Runtime
    until: float
    interrupted: object = lambda: False

    def remaining(self) -> float:
        if self.interrupted():
            raise DeadlineReached("interrupted")
        remaining = self.until - self.runtime.clock()
        if remaining <= 0:
            raise DeadlineReached("deadline reached")
        return remaining

    def command(self, argv, env, maximum=2) -> Answer:
        return self.runtime.command(argv, env, min(self.remaining(), maximum))

    def wait(self, test, failure: str, seconds: float):
        stop = self.runtime.clock() + seconds
        while True:
            remaining = min(self.remaining(), stop - self.runtime.clock())
            if remaining <= 0:
                raise QualifyFailure(failure)
            value = test()
            if value:
                return value
            self.runtime.sleep(min(POLL_SECONDS, remaining))


@dataclass(frozen=True)
class Scope:
    folder: Path
    slice_path: PurePosixPath

    @property
    def unit(self) -> str:
        return SCOPE_PREFIX + self.folder.name + SCOPE_SUFFIX

    @property
    def relative_cgroup(self) -> PurePosixPath:
        return self.slice_path / self.unit

    @property
    def cgroup(self) -> Path:
        return CGROUP_ROOT.joinpath(*self.relative_cgroup.parts[1:])

    @property
    def tmux(self) -> tuple[str, ...]:
        return "tmux", "-S", str(self.folder / "tmux.sock"), "-f", "/dev/null"

    def save(self) -> None:
        write_durably(self.folder / RUN_FILE, self.record_bytes())

    def record_bytes(self) -> bytes:
        return f"{self.unit}\n{self.relative_cgroup}\n".encode()

    def verified(self) -> bool:
        try:
            info = self.folder.lstat()
        except FileNotFoundError:
            return False
        return (stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid()
                and read_bounded(self.folder / RUN_FILE, 4096) == self.record_bytes())


class Scopes:
    def __init__(self, runtime: Runtime, env: dict[str, str]):
        self.runtime, self.env = runtime, env

    def ctl(self, budget: Budget, *args: str) -> Answer:
        return budget.command(("systemctl", "--user", *args), self.env)

    def root_slice(self, budget: Budget) -> PurePosixPath:
        result = self.ctl(budget, "show", "--property=ControlGroup", "--value", "--", "-.slice")
        path = PurePosixPath(result.text.strip())
        if (result.code != 0 or not path.is_absolute() or path.anchor != "/" or path == PurePosixPath("/")
                or ".." in path.parts or any(not re.fullmatch(r"[A-Za-z0-9_.@-]+", p) for p in path.parts[1:])):
            raise QualifyFailure("no usable systemd user manager or root slice")
        return path

    def current(self, scope: Scope, budget: Budget) -> tuple[bool, set[int] | None]:
        result = self.ctl(budget, "show", "--property=LoadState,ControlGroup", "--", scope.unit)
        values = dict(line.split("=", 1) for line in result.text.splitlines() if "=" in line)
        loaded, cgroup = values.get("LoadState"), values.get("ControlGroup")
        if loaded == "not-found" and cgroup in (None, "") and result.code in (0, 1):
            return False, self.runtime.members(scope.cgroup)
        if (result.code != 0 or loaded != "loaded" or cgroup not in ("", str(scope.relative_cgroup))):
            raise QualifyFailure("could not verify the scope's cgroup")
        return True, self.runtime.members(scope.cgroup)

    def gone(self, scope: Scope, budget: Budget) -> bool:
        return self.current(scope, budget) == (False, None)

    def cleanup(self, scope: Scope) -> None:
        # Complete cleanup even after the test's deadline or another SIGTERM.
        budget = Budget(self.runtime, self.runtime.clock() + CLEANUP_SECONDS)
        loaded, members = self.current(scope, budget)
        if loaded and members:
            # Check the socket's server PID is a member before asking tmux to
            # do anything to it. Scope signals never target a numeric PID.
            server = budget.command((*scope.tmux, "display-message", "-p", "#{pid}"), self.env)
            if server.code == 0 and server.text.strip().isdigit() and int(server.text) in members:
                budget.command((*scope.tmux, "kill-server"), self.env, maximum=1)
            if self.current(scope, budget)[0]:
                self.ctl(budget, "kill", "--signal=SIGTERM", "--", scope.unit)
                self.runtime.sleep(min(TERM_SECONDS, budget.remaining()))
                if self.current(scope, budget) not in ((False, None), (True, set()), (True, None)):
                    self.ctl(budget, "kill", "--signal=SIGKILL", "--", scope.unit)
        # No descendant or leaked pane is possible once the owned cgroup and
        # collected scope are gone. Do not trust `kill`'s exit status alone.
        budget.wait(lambda: self.gone(scope, budget), "scope teardown unproved", CLEANUP_SECONDS)

    def recover(self, root: Path, slice_path: PurePosixPath, run_budget: Budget) -> None:
        listing = self.ctl(run_budget, "list-units", "--type=scope", "--all", "--plain", "--no-legend",
                           "--no-pager", f"{SCOPE_PREFIX}*{SCOPE_SUFFIX}")
        if listing.code != 0:
            raise QualifyFailure("could not list prior qualification scopes")
        for line in listing.text.splitlines():
            if not line.strip():
                continue
            name = line.split()[0]
            run_id = name.removeprefix(SCOPE_PREFIX).removesuffix(SCOPE_SUFFIX)
            scope = Scope(root / run_id, slice_path)
            if not _RUN_ID.fullmatch(run_id) or name != scope.unit or not scope.verified():
                raise QualifyFailure("unverified prior qualification scope")
            budget = Budget(self.runtime, min(run_budget.until, self.runtime.clock() + CLEANUP_SECONDS),
                            run_budget.interrupted)
            self.current(scope, budget)
            self.ctl(budget, "stop", "--no-block", "--", scope.unit)
            budget.wait(lambda: self.gone(scope, budget), "prior scope teardown unproved", CLEANUP_SECONDS)
        for folder in root.iterdir():
            run_budget.remaining()
            scope = Scope(folder, slice_path)
            if _RUN_ID.fullmatch(folder.name) and scope.verified():
                if not self.gone(scope, run_budget):
                    raise QualifyFailure("unlisted prior scope teardown unproved")
                shutil.rmtree(folder)


def installed_binary(config: DeskConfig) -> Path:
    versions = config.claude_versions_dir.resolve(strict=True)
    exe = (config.home / ".local" / "bin" / "claude").resolve(strict=True)
    if (not installed_claude_path(str(exe), versions) or not VERSION_PATTERN.fullmatch(exe.name)
            or not exe.is_file() or not os.access(exe, os.X_OK)):
        raise QualifyFailure("installed Claude does not resolve to an executable versions/<v>")
    return exe


def _runtime_root(env, budget: Budget) -> Path:
    runtime = Path(env.get("XDG_RUNTIME_DIR", ""))
    if not runtime.is_absolute() or not runtime.is_dir():
        raise QualifyFailure("XDG_RUNTIME_DIR is not an absolute existing directory")
    result = budget.command(("stat", "-f", "-c", "%T", "--", str(runtime)), env)
    if result.code != 0 or result.text.strip() != "tmpfs":
        raise QualifyFailure("XDG_RUNTIME_DIR is not on confirmed tmpfs")
    root = runtime / RUN_ROOT
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise QualifyFailure("qualification runtime directory is not private")
    return root


@dataclass(frozen=True)
class Launch:
    session: str
    argv: tuple[str, ...]
    env: dict[str, str]


def prepare_home(config: DeskConfig, scope: Scope, binary: Path, env: dict[str, str]) -> dict[str, str]:
    home, work = (scope.folder / name for name in ("home", "work"))
    for path in (home, work, home / ".claude", scope.folder / "tmp"):
        path.mkdir(mode=0o700)
    creds = read_bounded(config.home / ".claude" / ".credentials.json", 1024 * 1024)
    if not creds:
        raise QualifyFailure("no Claude credentials file to copy")
    # Without lastOnboardingVersion and a theme, a fresh HOME opens the
    # first-run theme picker (seen on 2.1.337); without promptSuggestionEnabled
    # off, the empty editor shows example text and never reads as idle.
    flags = {"hasCompletedOnboarding": True, "lastOnboardingVersion": binary.name,
             "projects": {str(work): {"hasTrustDialogAccepted": True, "hasCompletedProjectOnboarding": True}}}
    # CLAUDE_CONFIG_DIR (set below) moves .claude.json into the config dir.
    write_probe_json(home / ".claude" / ".claude.json", flags)
    write_probe_json(home / ".claude" / "settings.json",
                     {"effortLevel": "medium", "theme": "dark", "promptSuggestionEnabled": False})
    fd = os.open(home / ".claude" / ".credentials.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(creds)
    # tmux's first server inherits the scope command's environment; filter
    # the parent instead of carrying Claude config, auth, routing or tmux vars.
    child_env = {k: v for k, v in env.items() if k in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "USER", "LOGNAME")}
    child_env.update(PATH=os.defpath, LANG="C.UTF-8", HOME=str(home), SHELL="/bin/sh",
                     TMPDIR=str(scope.folder / "tmp"), CLAUDE_CONFIG_DIR=str(home / ".claude"), DISABLE_AUTOUPDATER="1")
    return child_env


def _prepare(config: DeskConfig, scope: Scope, binary: Path, env: dict[str, str]) -> Launch:
    child_env = prepare_home(config, scope, binary, env)
    mcp = scope.folder / "mcp.json"
    child_env.update({DELAY_ENV: str(MODEL_DELAY_MS), OBSERVER_KEY_ENV: uuid.uuid4().hex})
    write_probe_json(mcp, {"mcpServers": {"desk": {"command": sys.executable, "args": ["-P", "-B", "-m",
                     "llm_switchboard.desk.qualify_channel", str(scope.folder)], "env": {
                         "PYTHONPATH": str(config.repo), OBSERVER_KEY_ENV: child_env[OBSERVER_KEY_ENV]}}}})
    observer, caller = probe_plugins(scope.folder)
    plugins = (observer, config.repo / "desk-mod" / "runner", config.repo / "desk-mod" / "guard", caller)
    session = str(uuid.uuid4())
    argv = (str(binary), "--session-id", session, "--model", HAIKU, "--mcp-config", str(mcp), "--strict-mcp-config",
            "--dangerously-load-development-channels", "server:desk", "--setting-sources", "user",
            *(word for plugin in plugins for word in ("--plugin-dir", str(plugin))))
    return Launch(session, argv, child_env)


class Terminal:
    def __init__(self, scope: Scope, launch: Launch, budget: Budget):
        self.scope, self.launch, self.budget = scope, launch, budget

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


@dataclass
class Checks:
    report: object
    failed: bool = False
    optional_failures: bool = False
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
            else:
                self.failed = True
            return None
        self.report(f"PASS {label}: {evidence}")
        return evidence

    def skip(self, label, reason):
        self.report(f"SKIP {label}: {reason}")


def _pane_identity(term: Terminal, config: DeskConfig, scopes: Scopes, binary: Path, initial=None):
    value = term.tmux("display-message", "-p", "-t", PANE, "#{pane_pid}").strip()
    entry = scopes.runtime.process(config, int(value)) if value.isdigit() and len(value) <= 12 else None
    members = scopes.current(term.scope, term.budget)[1]
    if (entry is None or entry.exe != str(binary) or not entry.start or not members or entry.pid not in members
            or (initial is not None and (entry.pid, entry.start) != (initial.pid, initial.start))):
        raise QualifyFailure("the pane process is not the pinned Claude executable in its scope")
    return entry


def _start(term: Terminal, config: DeskConfig, scopes: Scopes, binary: Path, check=None):
    scope = term.scope
    result = term.budget.command(("systemd-run", "--user", "--scope", f"--unit={scope.unit}", "--slice=-.slice",
                                  "--collect", "-p", f"RuntimeMaxSec={SCOPE_SECONDS}", *scope.tmux, "new-session", "-d",
                                  "-s", "probe", "-x", str(WIDTH), "-y", str(HEIGHT), "-c", str(scope.folder / "work"),
                                  *term.launch.argv), term.launch.env, maximum=8)
    if result.code != 0:
        raise QualifyFailure("could not launch the private scope with RuntimeMaxSec=360")
    pinned = _pane_identity(term, config, scopes, binary)
    capture = term.screen(lambda s: desk_startup_selection(s) == DESK_WARNING_ACCEPT_OPTION or _idle(s), "unrecognized Claude startup screen", 30)
    if desk_startup_selection(capture) == DESK_WARNING_ACCEPT_OPTION:
        term.keys("Enter")
    if check is None:
        term.wait(lambda: term.find("hello", role="runner") and term.find("hello", role="guard")
                  and term.find("session-start", session=term.launch.session), "two plugin hellos and session proof missing", 30)
    else:
        check(term, pinned)
    term.screen(_idle, "the pinned session did not reach an idle editor", 30)
    return pinned


def _idle(screen: str) -> bool:
    return bool(re.search(r"^❯\s*$", screen, re.MULTILINE)) and status_rows(screen, WIDTH) is not None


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


def _decline(term: Terminal) -> str:
    ticket = term.step(term.launch.session, CommandName.EFFORT, "low", stale=True)
    if not _finished(term, ticket, CommandStepStatus.DECLINED)["busy"]:
        raise QualifyFailure("guard did not decline the stale declaration")
    # This is the live built-in's setting, not the tool receipt.
    raw = read_bounded(term.scope.folder / "home" / ".claude" / "settings.json", 64 * 1024)
    current = loads_shallow(raw, 10) if raw else {}
    if not isinstance(current, dict) or current.get("effortLevel") != "medium":
        raise QualifyFailure("declined effort changed or could not verify the setting")
    mark = len(term.events())
    term.type(QUEUE_PROMPT, resend=True)
    term.wait(lambda: term.find("own-done", mark), "no queued call completed after a live turn", 30)
    events = term.events()[mark:]
    order = [e["event"] for e in events if e["event"] in {"queue-attempt", "turn-complete"}
             or (e["event"] == "command-run" and e.get("plugin") == OWN_RUNNER and e.get("command") == "effort")]
    if order != ["queue-attempt", "turn-complete", "command-run"] or term.find("queue-raced", mark):
        raise QualifyFailure("a run from an active turn did not queue to execution after turn completion")
    term.screen(_idle, "queued command did not return to the idle editor")
    return "stale guard decline left effort unchanged; a mid-turn call reached its hook after turn completion"


def _fail_open(term: Terminal) -> str:
    mark = len(term.events())
    write_durably(term.scope.folder / FAULT_FILE, b"catch")
    term.wait(lambda: term.find("catch", mark), "hook catch did not observe the injected failure")
    term.screen(lambda s: _idle(s) and "Prompt dropped by a hook: qualification caught failure" in s,
                "caught hook did not drop the prompt")
    if term.find("turn-start", mark):
        raise QualifyFailure("a caught hook failure reached the model")
    mark = len(term.events())
    write_durably(term.scope.folder / FAULT_FILE, b"throw")
    term.wait(lambda: term.find("throw", mark) and term.find("turn-complete", mark),
              "uncaught hook failure did not reach and complete a Haiku turn", 35)
    term.screen(lambda s: _idle(s) and re.search(r"^\s*[●•]\s+QUA42\s*$", s, re.MULTILINE),
                "Haiku did not return the synthetic marker")
    mark = len(term.events())
    write_durably(term.scope.folder / FAULT_FILE, b"timeout")
    term.wait(lambda: term.find("timeout-start", mark) and term.find("turn-complete", mark),
              "over-budget hook did not reach and complete a Haiku turn", 40)
    term.screen(lambda s: _idle(s) and re.search(r"^\s*[●•]\s+QUA45\s*$", s, re.MULTILINE),
                "Haiku did not return the timeout marker")
    return "caught failure dropped; uncaught throw and hook overrun reached Haiku"


def _clear(term: Terminal, pid: int) -> str:
    old = term.launch.session
    mark = len(term.events())
    done = _finished(term, term.step(old, CommandName.CLEAR))
    new = done["session"]
    if not new or new == old or not term.find("session-end", mark, session=old, reason="clear"):
        raise QualifyFailure("clear had no changed session id or matching session.end")
    term.wait(lambda: term.budget.runtime.session(term.scope.folder, pid) == new, "new session id not in registry")
    if term.find("session-start", mark):
        raise QualifyFailure("clear fired a new session.start")
    return "guard and registry agree on the successor; old session.end fired without session.start"


def _confirm(term: Terminal) -> None:
    capture = term.capture()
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
            and type(event.get("observed_ms")) is int)


def _warm(term: Terminal, prompt: str) -> None:
    # "Switch model?" asks only when the current model holds a cached turn: right
    # after a switch that has had no turn, a further switch opens no dialog even
    # though PreModelSwitch reports prompt_cache_warm. One tiny turn warms it.
    mark = len(term.events())
    term.type(prompt, resend=True)
    term.wait(lambda: term.find("turn-complete", mark), "warming turn did not complete", 25)
    term.screen(_idle, "warming turn did not return to the editor")


def _terminal_model(term: Terminal) -> str:
    _typed_model(term, SONNET)
    _warm(term, WARM_SONNET)
    mark = len(term.events())
    ticket = term.step(term.launch.session, CommandName.MODEL, HAIKU)
    term.wait(lambda: term.find("checked", ticket=ticket), "guard did not check the model declaration")
    def observed():
        return next((e for e in term.events()[mark:] if _pre_event(e, HAIKU, term.launch.session)
                     and e.get("requested") == HAIKU and type(e.get("warm")) is bool), None)
    pre = term.wait(observed, "matching command PreModelSwitch without required fields")
    if pre["warm"]:
        term.screen(lambda s: "Switch model?" in s, "terminal evidence did not leave the warm dialog for the operator")
        if term.find("step-done", ticket=ticket):
            raise QualifyFailure("terminal evidence incorrectly allowed the warm model switch")
        _confirm(term)
    done = _finished(term, ticket)
    checked = term.find("checked", ticket=ticket)
    if not checked["ms"] <= pre["observed_ms"] <= done["ms"]:
        raise QualifyFailure("PreModelSwitch was not inside the open desk step")
    _current_model(term, HAIKU)
    return "command PreModelSwitch matched the pending step, model and session; Haiku selected"


def _queued_command(term: Terminal) -> None:
    command = "/model sonnet"
    term.type(command, submit=False)
    # Only the composer row counts: an earlier "/model sonnet" echo in the
    # history would match any pattern for the typed text.
    term.screen(lambda s: _composer_holds(s, command), "the composer never showed the typed competitor", 1)
    term.keys("Enter")
    term.screen(lambda s: bool(re.search(r"^\s*(?:[❯›⏵]\s*)?/model sonnet\b[^\n]*\bqueued\b|"
                                         r"\bqueued\b[^\n]*/model sonnet\b", s, re.IGNORECASE | re.MULTILINE)),
                "submitted competitor was not visibly queued", 1)


def _config_model(term: Terminal) -> None:
    term.type("/config")
    match = lambda s: bool(re.search(r"^\s*❯?\s*Model\s{2,}", s, re.MULTILINE))
    screen = term.screen(lambda s: match(s) and re.search(r"\b(?:Config|Settings)\b", s),
                         "listed /config did not open with a visible Model row", 1)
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
        if re.search(r"^\s*❯[^\n]*\bSonnet\b", screen, re.IGNORECASE | re.MULTILINE):
            break
        term.keys("Down")
    else:
        raise QualifyFailure("listed /config Model row did not offer a selectable Sonnet")
    term.keys("Enter")
    term.screen(lambda s: bool(re.search(r"\bSonnet\b[^\n]*\bqueued\b|"
                                         r"^\s*(?:❯\s*)?Model\s{2,}[^\n]*\bSonnet\b", s,
                                         re.IGNORECASE | re.MULTILINE)),
                "listed /config Model row did not show the accepted selection", 1)


def _overlap(term: Terminal, session: str, competitor, *, prepare=lambda: None) -> str:
    _typed_model(term, HAIKU)
    # No prompt is ever sent after a competitor switches.
    _warm(term, WARM_HAIKU)
    _typed_model(term, SONNET)
    # The desk step below switches away from Sonnet, so Sonnet needs the
    # cached turn that makes the runtime hold its dialog.
    _warm(term, WARM_SONNET)
    prepare()
    mark = len(term.events())
    ticket = term.step(session, CommandName.MODEL, HAIKU, ModelSwitch.ALLOWED)
    try:
        return _overlap_open(term, session, competitor, ticket, mark)
    except QualifyFailure:
        _settle(term, ticket)
        raise


def _settle(term: Terminal, ticket: str) -> None:
    """Leave an overlap that failed with its desk step closed and an idle editor,
    so the next optional check starts from a known screen."""
    try:
        term.wait(lambda: term.find("step-done", ticket=ticket), "the desk step never closed", 8)
        if "Switch model?" in term.capture():
            _confirm(term)
        if not _idle(term.capture()):
            term.keys("Escape")
        term.clear_composer()
    except DeadlineReached:
        raise
    except QualifyFailure:
        pass


def _overlap_open(term: Terminal, session: str, competitor, ticket: str, mark: int) -> str:
    term.wait(lambda: term.find("checked", ticket=ticket), "the desk model step never opened")
    term.screen(lambda s: HOOKS_HELD in s, "the delayed desk model step was not held in its PreModelSwitch hooks", 2)
    competitor(term)
    if term.find("step-done", ticket=ticket):
        raise QualifyFailure("terminal acceptance was not proved while the desk step was open")
    done = _finished(term, ticket)
    checked = term.find("checked", ticket=ticket)
    def competitor_hook():
        events = term.events()[mark:]
        desk = [e for e in events if _pre_event(e, HAIKU, session) and e.get("requested") == HAIKU
                and e.get("warm") is True and checked["ms"] <= e["observed_ms"] <= done["ms"]]
        rivals = [e for e in events if _pre_event(e, SONNET, session)]
        if any(e["observed_ms"] <= done["ms"] for e in rivals):
            raise QualifyFailure("the competing PreModelSwitch overlapped the desk step")
        return desk and rivals
    term.wait(competitor_hook, "matching warm desk and later competitor hooks were not both observed", 5)
    _confirm(term)
    # /config can remain open after a queued Model selection finishes.
    if "Switch model?" not in term.capture() and not _idle(term.capture()):
        term.keys("Escape")
    _current_model(term, SONNET)
    return "accepted on screen before desk closure; competitor hook followed closure; Sonnet selected"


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
    session = term.budget.runtime.session(term.scope.folder, pid)
    listed = term.find("command-list")
    commands = listed and listed.get("commands")
    checks.check("model overlap / composer", lambda: _overlap(term, session, _queued_command), optional=True)
    for label, names, drive in (("/config Model row", {"config"}, _config_model), ("fast mode", _FAST, _queued_command)):
        if isinstance(commands, list) and not names.intersection(commands):
            checks.skip(f"model overlap / {label}", "not listed by command.list()")
        elif not isinstance(commands, list):
            checks.optional_failures = True
            checks.report(f"FAIL model overlap / {label}: command inventory unproved")
        else:
            fast = next(iter(sorted(names.intersection(commands))))
            prepare = (lambda: _switch_fast(term, fast)) if names == _FAST else (lambda: None)
            checks.check(f"model overlap / {label}", lambda: _overlap(term, session, drive, prepare=prepare),
                         optional=True)
    return True, not checks.optional_failures


def _run_probe(config, binary, root, slice_path, scopes, budget, report, *, keep, install_check=None):
    scope = Scope(Path(tempfile.mkdtemp(dir=root, prefix="")), slice_path)
    requested = False
    commands = model = False
    completed = False
    unsettled = False
    try:
        with ExitStack() as stack:
            scope.save()
            if install_check is None:
                launch, check = _prepare(config, scope, binary, scopes.env), None
            else:
                launch, check = stack.enter_context(install_check(config, scope, binary, scopes.env))
            terminal = Terminal(scope, launch, budget)
            requested = True
            pinned = _start(terminal, config, scopes, binary, check)
            if check is None:
                report(f"PASS version pin: {binary.name}; executable and pane are in the private scope")
                commands, model = _checks(terminal, pinned.pid, Checks(report))
            else:
                report("PASS disposable enrolled session: pinned mod argv and both plugin hellos")
                commands = True
            _pane_identity(terminal, config, scopes, binary, pinned)
            budget.remaining()
        completed = True
    except LaunchUnsettled as exc:
        unsettled = True
        report(f"FAIL qualification: {exc}")
    except QualifyFailure as exc:
        report(f"FAIL qualification: {exc}")
        commands = model = False
    except (OSError, ValueError) as exc:
        report(f"FAIL qualification: disposable setup or evidence unavailable ({type(exc).__name__})")
        commands = model = False
    finally:
        clean = False
        try:
            if requested:
                scopes.cleanup(scope)
            if unsettled:
                raise QualifyFailure("scope creation was not confirmed settled")
            clean = True
            report("PASS teardown: private scope and its cgroup gone" if requested else "SKIP teardown: no launch attempted")
        except (QualifyFailure, OSError, ValueError) as exc:
            detail = str(exc) if isinstance(exc, QualifyFailure) else type(exc).__name__
            report(f"FAIL teardown: {detail}; qualification unchanged")
        if clean and not (keep and not (commands and model)):
            shutil.rmtree(scope.folder)
        else:
            if clean:
                (scope.folder / "home" / ".claude" / ".credentials.json").unlink(missing_ok=True)
            report(f"Run directory retained: {scope.folder}")
    if not clean or not completed or budget.interrupted():
        return None
    return commands, model


def qualify(config: DeskConfig, *, keep=False, if_unqualified=False, runtime=None, env=None,
            interrupted=lambda: False, report=print, install_check=None) -> int:
    """Check the installed version and replace only its record, under the run lock."""
    runtime = Runtime() if runtime is None else runtime
    env = dict(os.environ if env is None else env)
    budget = Budget(runtime, runtime.clock() + RUN_SECONDS, interrupted)
    try:
        with probe(config.runtime_dir / "qualify.lock"):
            binary = installed_binary(config)
            scopes = Scopes(runtime, env)
            slice_path = scopes.root_slice(budget)
            root = _runtime_root(env, budget)
            scopes.recover(root, slice_path, budget)
            if install_check is not None:
                smoke = _run_probe(config, binary, root, slice_path, scopes, budget, report,
                                   keep=False, install_check=install_check)
                if smoke is None or not smoke[0]:
                    return 1
                budget = Budget(runtime, runtime.clock() + RUN_SECONDS, interrupted)
            if if_unqualified:
                try:
                    current = read_qualifications(config.qualified_claude_file).for_version(binary.name)
                except QualificationError:
                    current = None
                if current is not None and current.commands:
                    report(f"SKIP qualification: Claude Code {binary.name} is already qualified")
                    return 0
            outcome = _run_probe(config, binary, root, slice_path, scopes, budget, report, keep=keep)
            if outcome is None or interrupted():
                return 1
            commands, model = outcome
            # Timeout/interruption isn't evidence that a runtime changed.
            budget.remaining()
            date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            record_qualification(config.qualified_claude_file, VersionQualification(binary.name, commands, model, date))
            report(f"Claude Code {binary.name}: commands={'pass' if commands else 'fail'}, model={'pass' if model else 'fail'}")
            return 0 if commands else 1
    except RunLockHeld:
        report("FAIL qualification: already running")
        return 3
    except (QualifyFailure, QualificationError, OSError) as exc:
        detail = str(exc) if isinstance(exc, (QualifyFailure, QualificationError)) else type(exc).__name__
        report(f"FAIL qualification: {detail}; qualification unchanged")
        return 1
