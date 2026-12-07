"""The qualification run's edges: scope and cgroup ownership, the budget and the runtime adapter.

The user scope, not a process name or socket scan, owns cleanup. The runtime
adapter is injectable; no fake can turn missing evidence into a passing check.
"""

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import time
from .bounded_read import read_bounded
from .child_process import TERM_GRACE_SECONDS, run_bounded
from .config import DeskConfig
from .durable_write import write_durably
from .linux_process import read_process
from .qualification import VERSION_PATTERN
from .session_identity import installed_claude_path, read_session_file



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
    wall_ms = staticmethod(lambda: time.time_ns() // 1_000_000)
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
    optional: bool = False

    def reserving(self, seconds: float) -> "Budget":
        """An optional probe's budget: it ends `seconds` early with a plain
        failure, leaving the run time for the pinned-binary recheck and teardown."""
        return Budget(self.runtime, self.until - seconds, self.interrupted, optional=True)

    def remaining(self) -> float:
        if self.interrupted():
            raise DeadlineReached("interrupted")
        remaining = self.until - self.runtime.clock()
        if remaining <= 0:
            if self.optional:
                raise QualifyFailure("the optional probe ran out of its time budget")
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
