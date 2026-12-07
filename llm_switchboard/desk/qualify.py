"""Run the desk's disposable, process-pinned qualification on Pi systemd.

The user scope, not a process name or socket scan, owns cleanup. The runtime
adapter is injectable; no fake can turn missing evidence into a passing check.
"""

from contextlib import ExitStack
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import sys
import tempfile
import uuid
from ..screen import DESK_WARNING_ACCEPT_OPTION, desk_startup_selection
from .bounded_read import read_bounded
from .config import DeskConfig
from .qualification import QualificationError, VersionQualification, read_qualifications, record_qualification
from .qualify_channel import OBSERVER_KEY_ENV, instrumented_guard, probe_plugins, write_probe_json
from .qualify_cli import qualification_lock
from .run_lock import RunLockHeld, probe
from .qualify_runtime import Budget, DELAY_ENV, HAIKU, HEIGHT, Launch, LaunchUnsettled, MODEL_DELAY_MS, PANE, QualifyFailure, RUN_SECONDS, Runtime, SCOPE_SECONDS, Scope, Scopes, WIDTH, _runtime_root, installed_binary
from .qualify_checks import Checks, Terminal, _checks, _idle
# Names the tests and install_probe.py import from this module's former home.
from .qualify_checks import HOOKS_HELD, WARM_HAIKU  # noqa: F401
from .qualify_runtime import Answer, CLEANUP_SECONDS, RUN_FILE, RUN_ROOT, SCOPE_PREFIX, SCOPE_SUFFIX  # noqa: F401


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
    guard = instrumented_guard(scope.folder, config.repo / "desk-mod" / "guard")
    plugins = (observer, config.repo / "desk-mod" / "runner", guard, caller)
    session = str(uuid.uuid4())
    argv = (str(binary), "--session-id", session, "--model", HAIKU, "--mcp-config", str(mcp), "--strict-mcp-config",
            "--dangerously-load-development-channels", "server:desk", "--setting-sources", "user",
            *(word for plugin in plugins for word in ("--plugin-dir", str(plugin))))
    return Launch(session, argv, child_env)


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
        with probe(qualification_lock(config)):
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
                    detail = ("already qualified" if current.model else
                              "general commands qualified; model switching remains unqualified")
                    report(f"SKIP qualification: Claude Code {binary.name}: {detail}")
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
