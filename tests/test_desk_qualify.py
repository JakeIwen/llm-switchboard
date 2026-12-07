"""Drive the real qualification controller and MCP tool surface with fake Linux/UI edges."""

from functools import lru_cache
import json
import multiprocessing
from pathlib import Path
import stat
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from llm_switchboard.desk.command_protocol import CommandReason
from llm_switchboard.desk.config import DeskConfig
from llm_switchboard.desk.qualification import MAX_VERSIONS, VersionQualification, read_qualifications, record_qualification
from llm_switchboard.desk.qualify import (
    Answer, DELAY_ENV, HOOKS_HELD, RUN_SECONDS, RUN_FILE, RUN_ROOT, SCOPE_PREFIX, SCOPE_SUFFIX, WARM_HAIKU, qualify,
)
from llm_switchboard.desk.qualify_channel import (
    CATCH_PROMPT, DECLINE_PROMPT, OBSERVER_KEY_ENV, OWN_PROMPT, QUEUE_PROMPT, THROW_PROMPT, TIMEOUT_PROMPT, QualificationChannel,
)

ROOT_SLICE = "/user.slice/user-1234.slice/user@1234.service"
PANE_PID, SERVER_PID, OBSERVER_PID = 101, 102, 999
RULE = "─" * 160
DATE = "2026-12-07T00:00:00Z"


@lru_cache(maxsize=1)
def guard_refusals():
    """Execute the shipped guard predicate; the fake runtime owns no refusal text."""
    root = Path(__file__).resolve().parents[1]
    script = """
const fs = require('node:fs');
const ts = require('./web/node_modules/typescript');
require.extensions['.ts'] = (module, file) => {
  const {outputText} = ts.transpileModule(fs.readFileSync(file, 'utf8'), {
    compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022}
  });
  module._compile(outputText, file);
};
const {executionRefusal} = require('./desk-mod/guard/hooks/guard.ts');
console.log(JSON.stringify([executionRefusal(false, 1000, 4000), executionRefusal(true, 1000, 1000)]));
"""
    return json.loads(subprocess.check_output(["node", "-e", script], cwd=root, text=True, timeout=10))


class FakeLinux:
    def __init__(self, inventory=(), *, behavior="normal"):
        self.now = 0.
        self.calls = []
        self.scopes = {}
        self.inventory = list(inventory)
        self.behavior = behavior
        self.model = "haiku"
        self.channel = None
        self.busy = False
        self.draft = ""
        self.mode = "idle"
        self.ticket = None
        self.config_step = 0
        self.after_close = None
        self.launches = []
        self.unrelated = {OBSERVER_PID}
        self.cancelled = False
        self.before_launch = lambda: None
        self.held_at = 0.
        self.pending = ""
        self.late_polls = 0
        self.desk_model = "sonnet"
        self.restore_at = None
        self.start_at = None
        self.lost_enter = False
        self.now_ms = 100
        self.opened_ms = self.closed_ms = None
        self.start_count = 1
        self.failed_preparation = False
        self.barrier = None
        self.observer_instance = uuid4().hex

    def wall_ms(self):
        self.now_ms += 1
        return self.now_ms

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.channel is not None and self.scopes:
            self.channel.poll_request()
            if self.start_at is not None and self.now >= self.start_at:
                self.start_at = None
                self.start_count += 1
            if self.behavior != "observer-silent" and self.start_at is None:
                nonce = self.tool("command_probe", event="observer-poll", key=self.channel.observer_key)["nonce"]
                if nonce and nonce != self.barrier:
                    self.barrier = nonce
                    instance = uuid4().hex if self.behavior == "observer-replaced" else self.observer_instance
                    self.observe("observer-barrier", nonce=nonce, instance=instance, entered=self.start_count,
                                 session=self.current_session)
            if self.restore_at is not None and self.now >= self.restore_at:
                self.restore_at = None
                self.draft = OWN_PROMPT
                self.marker = "∷ Prompt dropped by a hook: qualification caller"
            if self.mode == "resolve":
                self.resolve_overlap()
            elif self.behavior in ("modal", "confirm-recovery", "bad-confirmation") and self.mode == "held" and self.now - self.held_at >= 3:
                if self.behavior == "modal":
                    self.finish()
                    self.model = "haiku"
                else:
                    self.mode = "terminal"

    def command(self, argv, env, timeout):
        self.calls.append(tuple(argv))
        if argv[0] == "stat":
            return Answer(0, "tmpfs\n")
        if argv[0] == "systemctl":
            return self.systemctl(argv[2:])
        if argv[0] == "systemd-run":
            return self.launch(argv[1:], env)
        if argv[0] == "tmux":
            return self.tmux(argv[5:])
        raise AssertionError(argv)

    def systemctl(self, argv):
        verb, unit = argv[0], argv[-1]
        if unit == "-.slice":
            return Answer(1) if self.behavior == "no-manager" else Answer(0, ROOT_SLICE + "\n")
        if verb == "list-units":
            return Answer(1) if self.behavior == "no-list" else Answer(0, "\n".join(self.scopes))
        if verb == "show":
            if unit in self.scopes:
                return Answer(0, f"LoadState=loaded\nControlGroup={ROOT_SLICE}/{unit}\n")
            return Answer(1, "LoadState=not-found\nControlGroup=\n")
        if verb == "kill" and "--signal=SIGKILL" in argv and self.behavior != "cannot-kill":
            self.scopes.pop(unit, None)
        elif verb == "stop" and self.behavior != "cannot-stop":
            self.scopes.pop(unit, None)
        return Answer(0)

    def members(self, path):
        return self.scopes.get(path.name)

    def process(self, _config, pid):
        exe = self.binary if self.behavior != "wrong-exe" else self.binary + ".other"
        return SimpleNamespace(exe=exe, start="42", pid=pid)

    def session(self, _folder, _pid):
        return self.current_session

    def launch(self, argv, env):
        unit = next(x.split("=", 1)[1] for x in argv if x.startswith("--unit="))
        folder = Path(argv[argv.index("-c") + 1]).parent
        self.binary = argv[argv.index("-c") + 2]
        self.initial_session = self.current_session = argv[argv.index("--session-id") + 1]
        self.folder = folder
        self.launches.append((argv, env, (folder / RUN_FILE).read_text()))
        self.scopes[unit] = {SERVER_PID, PANE_PID}
        self.before_launch()
        if self.behavior == "timeout":
            self.now += 301
        if self.behavior == "interrupt":
            self.cancelled = True
        self.channel = QualificationChannel(folder, env[OBSERVER_KEY_ENV], self.notice)
        self.rpc("initialize", {})
        self.channel.receive(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        self.runner = self.tool("mod_hello", role="runner", version=1, instance="a" * 32, running="")["key"]
        self.guard = self.tool("mod_hello", role="guard", version=1, instance="b" * 32, running="")["key"]
        self.observe("command-list", commands=self.inventory)
        self.observe("session-start", session=self.current_session, instance=self.observer_instance, entered=1)
        return Answer(0)

    def rpc(self, method, params):
        # The fake mods speak the real server protocol; the server returns the
        # same text blocks the hook engine exposes to the real plugin parser.
        self.answer = None
        self.channel.receive(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
        return self.answer["result"]

    def tool(self, name, **args):
        return json.loads(self.rpc("tools/call", {"name": name, "arguments": args})["content"][0]["text"])

    def observe(self, event, **fields):
        self.tool("command_probe", event=event, key=self.channel.observer_key, **fields)

    def pre(self, model):
        warm = None if self.behavior == "typed-warm-missing" and self.model == "sonnet" else True
        self.observe("pre-model", source="command", requested=model, target=f"claude-{model}-4-5",
                     warm=warm, session=self.current_session, observed_ms=self.wall_ms())

    def notice(self, msg):
        if "method" not in msg:
            self.answer = msg
            return
        if "ticket" not in msg["params"]["meta"]:
            self.draft = msg["params"]["content"]
            self.keys("Enter")
            return
        ticket = msg["params"]["meta"]["ticket"]
        self.ticket = ticket
        args = self.tool("command_take", ticket=ticket, key=self.runner)
        name, arg = args["name"], args["arg"]
        self.tool("command_step", ticket=ticket, key=self.runner, command=name, args=arg, index=0)
        self.tool("command_status", ticket=ticket, key=self.runner)
        grant = self.tool("command_check", key=self.guard, command=name, args=arg)
        if name == "effort":
            stale = self.channel.op.stale
            if stale and self.behavior != "stale-applies":
                timing, open_turn = guard_refusals()
                self.finish("declined", reason=open_turn if self.behavior == "stale-wrong-reason" else timing)
            else:
                if self.behavior != "inert-effort":
                    self.save_effort(arg)
                self.finish()
        elif name == "clear":
            self.observe("session-end", session=self.current_session, reason="clear")
            self.current_session = str(uuid4())
            if self.behavior == "late-start":
                self.start_at = self.now + 1.0
            self.finish()
        elif name == "model":
            self.opened_ms, self.closed_ms = self.wall_ms(), None
            if self.behavior == "terminal-late-event" and grant["model_switch"] == "terminal":
                self.closed_ms = self.wall_ms()  # close before the event, but send the receipt later
            self.pre(arg)
            self.desk_model = arg
            if self.behavior == "burn" and grant["model_switch"] == "allowed":
                self.now += RUN_SECONDS - 20  # the optional overlap probe hangs
            self.mode = "terminal" if grant["model_switch"] == "terminal" else "held"
            self.held_at = self.now
        else:
            raise AssertionError(name)

    def finish(self, outcome="finished", **fields):
        if self.opened_ms is not None and self.closed_ms is None:
            self.closed_ms = self.wall_ms()
        self.tool("command_step_done", opened_ms=self.opened_ms, closed_ms=self.closed_ms, ticket=self.ticket, key=self.guard, index=0, outcome=outcome,
                  session_after=self.current_session, **fields)
        self.tool("command_result", ticket=self.ticket, key=self.runner,
                  outcome="done" if outcome == "finished" else "declined")
        self.ticket = None
        self.mode = "idle"

    def tmux(self, argv):
        if argv[0] == "display-message":
            if argv[-1] == "#{pid}":
                return Answer(0, str(OBSERVER_PID if self.behavior == "false-socket" else SERVER_PID))
            return Answer(0, str(PANE_PID))
        if argv[0] == "kill-server":
            # The fixture leaves the scoped process alive until SIGKILL.
            return Answer(0)
        self.channel.poll_request()
        if argv[0] == "capture-pane":
            return Answer(0, self.screen())
        if "-l" in argv:
            # The real hooks strip takes no keystrokes while the desk step is held.
            if not (self.behavior == "modal" and self.mode == "held"):
                self.draft += argv[-1]
        elif argv[-1] == "C-u":
            self.draft = ""
        elif argv[-1] in ("Down", "Enter", "Escape"):
            self.keys(argv[-1])
        return Answer(0)

    def resolve_overlap(self):
        self.finish()
        if self.behavior != "swallowed":
            self.pre(self.after_close)
        self.opened_ms = self.closed_ms = None
        self.model = "sonnet" if self.behavior == "wrong-final" else self.after_close

    def screen(self):
        if self.mode == "terminal":
            bad = self.behavior == "bad-confirmation" and self.channel.op.model_switch == "allowed"
            return "Switch model?\n❯ 2. No\n" if bad else "Switch model?\n❯ 1. Yes\n"
        if self.mode == "held" and not self.draft:
            return f"{HOOKS_HELD}… (Esc to cancel)\n"
        if self.mode == "late":
            # Right after Enter the editor looks idle; the dialog comes a moment later.
            self.late_polls += 1
            self.mode = "dialog" if self.late_polls >= 3 else "late"
            return f"\n{RULE}\n❯ \n{RULE}\n{self.model}\n"
        if self.mode == "dialog":
            return "Switch model?\n❯ 1. Yes\n"
        if self.mode == "queued":
            self.after_close = "haiku"
            self.mode = "resolve"
            return "/model haiku · queued\n"
        if self.mode == "config":
            return "Settings\n❯ Model  Haiku\n"
        if self.mode == "choose":
            return "❯ Haiku\n"
        if self.mode == "accepted":
            self.after_close = "haiku"
            self.mode = "resolve"
            return ("Settings\n❯ Model  Haiku\n" if self.behavior == "old-config-row" else
                    "Settings\n❯ Model  Haiku · queued\n")
        return f"{getattr(self, 'marker', '')}\n{RULE}\n❯ {self.draft}\n{RULE}\n{self.model}\n"

    def set_marker(self, model):
        self.marker = f"❯ /model {model}\n  ⎿  Set model to {model.title()} 5.5 and saved as your default for new sessions"

    def keys(self, key):
        if key == "Escape" and self.mode in ("config", "choose"):
            self.mode = "idle"
        if key != "Enter":
            return
        draft, self.draft = self.draft, ""
        if self.mode == "dialog":
            self.model = self.pending
            self.save_model(self.pending)
            self.set_marker(self.pending)
            self.mode = "idle"
        elif self.behavior == "lost-enter" and draft == QUEUE_PROMPT and not self.lost_enter:
            self.lost_enter = True
            self.draft = draft
        elif self.mode == "terminal":
            self.model = self.desk_model
            self.finish()
            self.opened_ms = self.closed_ms = None
        elif self.mode == "config":
            self.mode = "choose"
        elif self.mode == "choose":
            self.mode = "accepted"
        elif self.mode == "held":
            if draft == "/model haiku" and self.behavior not in ("confirm-recovery", "bad-confirmation"):
                if self.behavior == "late-receipt":
                    self.closed_ms = self.now_ms - 1  # guard closed; the receipt still has not arrived
                if self.behavior == "overlap":
                    self.pre("haiku")
                self.mode = "idle" if self.behavior == "no-queue" else "queued"
            elif draft == "/config" and self.behavior not in ("no-config", "confirm-recovery", "bad-confirmation"):
                self.mode = "config"
        elif draft == DECLINE_PROMPT:
            if self.behavior != "caller-silent":
                self.observe("decline-return", matched=self.behavior != "caller-wrong")
            self.marker = "Prompt dropped by a hook: qualification decline caller"
        elif draft == OWN_PROMPT:
            self.observe("command-run", command="effort", origin="plugin", plugin="desk-qualification-caller")
            self.observe("own-done")
            if self.behavior == "restored-drop":
                # The engine hands the dropped text back a moment after the run.
                self.restore_at = self.now + 1.5
            else:
                self.marker = "∷ Prompt dropped by a hook: qualification caller"
        elif draft == CATCH_PROMPT:
            if self.behavior != "hook-blind":
                self.observe("catch")
            self.marker = "Prompt dropped by a hook: qualification caught failure"
        elif draft == QUEUE_PROMPT:
            assert self.model == "haiku", self.model
            self.observe("turn-start")
            self.observe("queue-attempt")
            self.observe("turn-complete")
            self.observe("command-run", command="effort", origin="plugin", plugin="desk-qualification-caller")
            self.observe("own-done")
        elif draft in (THROW_PROMPT, TIMEOUT_PROMPT, WARM_HAIKU):
            assert self.model == "haiku", self.model
            if draft == THROW_PROMPT:
                self.observe("throw")
                if self.behavior == "no-forward":
                    return
            elif draft == TIMEOUT_PROMPT:
                self.observe("timeout-start")
            self.observe("turn-start")
            if (self.behavior == "preparation-failed" and draft == WARM_HAIKU
                    and self.current_session != self.initial_session and not self.failed_preparation):
                self.failed_preparation = True  # Composer is idle, but no warming turn evidence.
                return
            self.observe("turn-complete")
            self.marker = "● QUA45" if draft == TIMEOUT_PROMPT else "● QUA42"
        elif draft.startswith("/model "):
            self.observe("command-run", command="model", origin="composer", plugin=None)
            self.typed_model(draft.split()[-1])
        elif draft.startswith("/fast") and self.behavior != "no-fast":
            self.marker = "Fast mode enabled"

    def typed_model(self, model):
        if model != self.model and self.behavior != "typed-silent":
            self.pre(model)  # a real switch always reports its PreModelSwitch
        if self.behavior == "late-dialog":
            self.pending = model
            self.mode, self.late_polls = "late", 0
        else:
            self.model = model
            self.save_model(model)
            self.set_marker(model)

    def save_model(self, model):
        self.save_setting("model", model)

    def save_effort(self, level):
        # Like the real runtime: per model, never the top-level launch default.
        path = self.folder / "home" / ".claude" / "settings.json"
        data = json.loads(path.read_text())
        data.setdefault("modelSettings", {}).setdefault("claude-haiku-5-5", {})["effortLevel"] = level
        path.write_text(json.dumps(data))

    def save_setting(self, key, value):
        path = self.folder / "home" / ".claude" / "settings.json"
        data = json.loads(path.read_text())
        data[key] = value
        path.write_text(json.dumps(data))



def hold_scoped_run(config, env, pipe):
    """A real controller process, stopped at a simulated live-scope boundary."""
    linux = FakeLinux()

    def hold():
        pipe.send((str(linux.folder), linux.scopes))
        pipe.recv()

    linux.before_launch = hold
    qualify(config, runtime=linux, env=env, report=lambda _: None)


class QualificationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = DeskConfig.from_env(home=self.root / "real")
        self.env = {"XDG_RUNTIME_DIR": str(self.root), "ANTHROPIC_API_KEY": "not inherited",
                    "CLAUDE_CONFIG_DIR": "/do-not-inherit", "TMUX": "do-not-inherit"}
        self.config.claude_sessions_dir.mkdir(parents=True)
        self.credentials = self.config.home / ".claude" / ".credentials.json"
        self.credentials.write_text("fixture only")
        self.version("2.1.337")
        self.report = []

    def version(self, name):
        versions = self.config.claude_versions_dir
        versions.mkdir(parents=True, exist_ok=True)
        binary = versions / name
        binary.write_text("fixture only")
        binary.chmod(0o700)
        link = self.config.home / ".local" / "bin" / "claude"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(binary)

    def run_qualification(self, runtime, **kwargs):
        clock = SimpleNamespace(monotonic=time.monotonic, time_ns=lambda: runtime.wall_ms() * 1_000_000)
        with patch("llm_switchboard.desk.qualify_channel.time", clock):
            return qualify(self.config, env=self.env, runtime=runtime, interrupted=lambda: runtime.cancelled,
                           report=self.report.append, **kwargs)

    def entry(self, name="2.1.337"):
        return read_qualifications(self.config.qualified_claude_file).for_version(name)

    def test_success_private_home_and_version_pin_for_manual_and_timer(self):
        for scheduled, version in ((False, "2.1.337"), (True, "2.1.338")):
            with self.subTest(scheduled=scheduled):
                self.version(version)
                run = FakeLinux(["config", "fast"])
                def inspect_launch():
                    argv, env, run_file = run.launches[-1]
                    self.assertIn("--scope", argv)
                    self.assertIn("--collect", argv)
                    self.assertIn("RuntimeMaxSec=360", argv)
                    self.assertIn(version, Path(run.binary).name)
                    unit = next(a.split("=", 1)[1] for a in argv if a.startswith("--unit="))
                    self.assertEqual(run_file, f"{unit}\n{ROOT_SLICE}/{unit}\n")
                    home = Path(env["HOME"])
                    credential = home / ".claude" / ".credentials.json"
                    self.assertEqual(credential.read_bytes(), self.credentials.read_bytes())
                    self.assertEqual(stat.S_IMODE(credential.stat().st_mode), 0o600)
                    self.assertNotIn("hooks", json.loads((home / ".claude/settings.json").read_text()))
                    # Claude reads .claude.json from CLAUDE_CONFIG_DIR; onboarding must read as done.
                    self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(home / ".claude"))
                    flags = json.loads((home / ".claude/.claude.json").read_text())
                    self.assertEqual(list(flags["projects"]), [str(run.folder / "work")])
                    self.assertTrue(flags["hasCompletedOnboarding"])
                    self.assertTrue(flags["lastOnboardingVersion"])
                    self.assertNotIn("ANTHROPIC_API_KEY", env)
                    self.assertNotIn("TMUX", env)
                    self.assertEqual(env[DELAY_ENV], "3000")
                run.before_launch = inspect_launch
                self.assertEqual(self.run_qualification(run, if_unqualified=scheduled), 0, self.report)
                self.assertTrue(self.entry(version).model, self.report)
                self.assertFalse(run.folder.exists())
                self.assertFalse(run.scopes)
                self.assertEqual(self.run_qualification(run, if_unqualified=True), 0)
                self.assertEqual(len(run.launches), 1)

    def test_optional_overlap_refusals_do_not_erase_other_commands(self):
        for behavior, inventory in (("overlap", []), ("swallowed", []), ("no-queue", []), ("wrong-final", []),
                                    ("no-config", ["config"]), ("no-fast", ["fast"])):
            with self.subTest(behavior=behavior):
                self.report.clear()
                run = FakeLinux(inventory, behavior=behavior)
                self.assertEqual(self.run_qualification(run, keep=True), 0, self.report)
                self.assertTrue(self.entry().commands)
                self.assertFalse(self.entry().model)
                self.assertTrue(run.folder.is_dir())
                self.assertFalse((run.folder / "home/.claude/.credentials.json").exists())
                self.assertTrue(any(line.startswith("FAIL model overlap") for line in self.report))
                for name in inventory:
                    self.assertFalse(any(line.startswith(f"SKIP model overlap / {name}") for line in self.report))

    def test_an_optional_probe_that_exhausts_its_time_does_not_cost_the_general_pass(self):
        run = FakeLinux(["config", "fast"], behavior="burn")
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertTrue(self.entry().commands, self.report)
        self.assertFalse(self.entry().model)
        self.assertTrue(any("ran out of its time budget" in line and line.startswith("FAIL model overlap")
                            for line in self.report), self.report)
        self.assertFalse(run.scopes)

    def test_guard_open_turn_refusal_is_distinct_from_execution_timing(self):
        timing, open_turn = guard_refusals()
        self.assertEqual(timing, CommandReason.EXECUTION_TIMING)
        self.assertEqual(open_turn, CommandReason.CLAUDE_WORKING)
        self.assertNotEqual(timing, open_turn)

    def test_later_overlap_runs_when_preparation_failed_before_submission_but_idle_was_restored(self):
        self.assertEqual(self.run_qualification(FakeLinux(["config"], behavior="preparation-failed")), 0, self.report)
        self.assertFalse(self.entry().model)
        self.assertIn("FAIL model overlap / composer: warming turn did not complete", self.report)
        self.assertTrue(any(line.startswith("PASS model overlap / /config Model row") for line in self.report),
                        self.report)

    def test_delayed_completion_does_not_extend_the_guard_window(self):
        self.assertEqual(self.run_qualification(FakeLinux(behavior="late-receipt")), 0, self.report)
        self.assertFalse(self.entry().model)
        self.assertIn("FAIL model overlap / composer: terminal acceptance was not proved while the desk step was open",
                      self.report)

    def test_preexisting_config_model_row_is_not_acceptance(self):
        self.assertEqual(self.run_qualification(FakeLinux(["config"], behavior="old-config-row")), 0, self.report)
        self.assertFalse(self.entry().model)
        self.assertIn("FAIL model overlap / /config Model row: listed /config Model row did not show a newly queued selection",
                      self.report)

    def test_failed_overlap_recovers_dialog_before_result_or_declares_later_cases_unproved(self):
        for behavior in ("confirm-recovery", "bad-confirmation"):
            with self.subTest(behavior=behavior):
                self.report.clear()
                runtime = FakeLinux(["config", "fast"], behavior=behavior)
                self.assertEqual(self.run_qualification(runtime), 0, self.report)
                self.assertFalse(self.entry().model)
                failed = [line for line in self.report if line.startswith("FAIL model overlap")]
                self.assertEqual(len(failed), 3, self.report)
                if behavior == "confirm-recovery":
                    self.assertIn("listed /config did not open", failed[1])
                else:
                    self.assertTrue(all("previous probe did not return to a proved idle editor" in line
                                        for line in failed[1:]), self.report)

    def test_a_session_start_reported_after_the_clear_still_fails_fact_20(self):
        run = FakeLinux(behavior="late-start")
        self.assertEqual(self.run_qualification(run), 1, self.report)
        self.assertTrue(any(l.startswith("FAIL fact 20") and "new session.start" in l for l in self.report), self.report)

    def test_each_mandatory_probe_names_which_side_of_its_fact_failed(self):
        cases = (
            ("inert-effort", "fact 13", "did not apply, so a decline would prove nothing"),
            ("stale-applies", "fact 13", "guard completion did not match"),
            ("stale-wrong-reason", "fact 13", "guard did not decline the stale declaration for execution timing"),
            ("terminal-late-event", "fact 17", "PreModelSwitch was not inside the open desk step"),
            ("hook-blind", "fact 14", "never saw the injected event"),
            ("no-forward", "fact 14", "not forwarded to the model"),
            ("typed-silent", "fact 17", "typed model switch reported no matching command PreModelSwitch"),
            ("typed-warm-missing", "fact 17", "typed model switch reported no matching command PreModelSwitch"),
            ("caller-silent", "fact 13", "real command.run caller did not return"),
            ("caller-wrong", "fact 13", "real command.run caller did not receive the decline text"),
            ("observer-silent", "fact 20", "no positive post-clear response"),
            ("observer-replaced", "fact 20", "observer instance or session did not match"),
        )
        for behavior, fact, message in cases:
            with self.subTest(behavior=behavior):
                self.report.clear()
                run = FakeLinux(behavior=behavior)
                self.assertEqual(self.run_qualification(run), 1, self.report)
                fails = [line for line in self.report if line.startswith(f"FAIL {fact}")]
                self.assertEqual(len(fails), 1, self.report)
                self.assertIn(message, fails[0])
                self.assertFalse(self.entry().commands)

    def test_daily_skip_says_what_is_and_is_not_qualified(self):
        for model, phrase in ((True, "already qualified"),
                              (False, "general commands qualified; model switching remains unqualified")):
            with self.subTest(model=model):
                self.report.clear()
                record_qualification(self.config.qualified_claude_file, VersionQualification("2.1.337", True, model, DATE))
                run = FakeLinux()
                self.assertEqual(self.run_qualification(run, if_unqualified=True), 0)
                self.assertFalse(run.launches)
                self.assertTrue(any(phrase in line and line.startswith("SKIP") for line in self.report), self.report)

    def test_a_hooks_strip_that_takes_no_keys_fails_overlap_and_leaves_the_session_usable(self):
        # 2.1.337: while the delayed PreModelSwitch hook runs, the composer is
        # gone and typed keys are lost, so no competitor can be accepted.
        run = FakeLinux(["config", "fast"], behavior="modal")
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertTrue(self.entry().commands)
        self.assertFalse(self.entry().model)
        failures = [line for line in self.report if line.startswith("FAIL model overlap")]
        self.assertEqual(len(failures), 3, self.report)
        self.assertIn("composer never showed the typed competitor", failures[0])
        # Each later check starts from a settled editor and fails for its own reason.
        self.assertIn("listed /config did not open", failures[1])
        self.assertIn("composer never showed the typed competitor", failures[2])

    def test_a_model_switch_dialog_that_appears_after_an_idle_looking_editor_is_confirmed(self):
        run = FakeLinux(["config", "fast"], behavior="late-dialog")
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertTrue(self.entry().commands, self.report)

    def test_an_enter_lost_after_a_command_is_sent_again_for_prompts(self):
        run = FakeLinux(behavior="lost-enter")
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertTrue(run.lost_enter)
        self.assertTrue(self.entry().commands, self.report)

    def test_a_dropped_prompt_restored_to_the_composer_is_cleared_before_the_next_prompt(self):
        run = FakeLinux(behavior="restored-drop")
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertTrue(self.entry().commands, self.report)

    def test_no_manager_failed_listing_or_wrong_process_never_qualifies(self):
        for behavior in ("no-manager", "no-list", "wrong-exe"):
            with self.subTest(behavior=behavior):
                run = FakeLinux(behavior=behavior)
                self.assertEqual(self.run_qualification(run), 1, self.report)
                self.assertIsNone(self.entry())
                self.assertEqual(bool(run.launches), behavior == "wrong-exe")
                self.assertFalse(run.scopes)

    def test_timeout_and_interrupt_prove_scoped_teardown_before_removal(self):
        for behavior in ("timeout", "interrupt", "false-socket", "cannot-kill"):
            with self.subTest(behavior=behavior):
                run = FakeLinux(behavior=behavior)
                code = self.run_qualification(run)
                self.assertEqual(run.unrelated, {OBSERVER_PID})
                if behavior == "false-socket":
                    self.assertEqual(code, 0, self.report)
                    self.assertFalse(any("kill-server" in call for call in run.calls))
                else:
                    self.assertEqual(code, 1, self.report)
                    self.assertTrue(any("kill-server" in call for call in run.calls))
                self.assertTrue(any("--signal=SIGTERM" in call for call in run.calls))
                self.assertTrue(any("--signal=SIGKILL" in call for call in run.calls))
                self.assertEqual(bool(run.scopes), behavior == "cannot-kill")
                self.assertEqual(run.folder.exists(), behavior == "cannot-kill")
                if behavior in ("timeout", "interrupt"):
                    self.assertIsNone(self.entry())

    def stale(self, run, ident, *, live=True, recorded=True):
        folder = self.root / RUN_ROOT / ident
        folder.parent.mkdir(exist_ok=True, mode=0o700)
        folder.mkdir(mode=0o700)
        unit = SCOPE_PREFIX + ident + SCOPE_SUFFIX
        if recorded:
            (folder / RUN_FILE).write_text(f"{unit}\n{ROOT_SLICE}/{unit}\n")
        if live:
            run.scopes[unit] = {PANE_PID, SERVER_PID}
        return folder, unit

    def test_stale_controller_death_and_collected_scope(self):
        run = FakeLinux()
        stopped, unit = self.stale(run, "aaaaaaaa")
        collected, _ = self.stale(run, "bbbbbbbb", live=False)
        unrelated, _ = self.stale(run, "cccccccc", live=False, recorded=False)
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertIn(("systemctl", "--user", "stop", "--no-block", "--", unit), run.calls)
        self.assertFalse(stopped.exists())
        self.assertFalse(collected.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(run.unrelated, {OBSERVER_PID})

    def test_sigkill_controller_leaves_a_recoverable_scope_under_the_lock(self):
        ctx = multiprocessing.get_context("spawn")
        observer, controller = ctx.Pipe()
        child = ctx.Process(target=hold_scoped_run, args=(self.config, self.env, controller))
        child.start()
        controller.close()
        try:
            self.assertTrue(observer.poll(8), "controller failed to reach a live fake scope")
            folder, members = observer.recv()
            self.assertEqual(self.run_qualification(FakeLinux(), if_unqualified=True), 3)
            self.assertIsNone(self.entry())
        finally:
            if child.is_alive():
                child.kill()
            child.join(8)
            observer.close()
        self.assertEqual(child.exitcode, -9)
        run = FakeLinux()
        run.scopes.update(members)
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertFalse(Path(folder).exists())
        self.assertFalse(run.scopes)
        self.assertEqual(run.unrelated, {OBSERVER_PID})

    def test_unverified_or_unconfirmed_prior_scope_prevents_launch(self):
        for behavior, recorded, ident in (("normal", False, "aaaaaaaa"), ("cannot-stop", True, "bbbbbbbb")):
            with self.subTest(behavior=behavior):
                run = FakeLinux(behavior=behavior)
                folder, _ = self.stale(run, ident, recorded=recorded)
                self.assertEqual(self.run_qualification(run), 1, self.report)
                self.assertFalse(run.launches)
                self.assertTrue(folder.exists())
                self.assertIsNone(self.entry())

    def test_timer_refuses_concurrent_manual_run_without_touching_its_files(self):
        run = FakeLinux()
        other = FakeLinux()
        def overlap():
            same_files = sorted(p.name for p in (self.root / RUN_ROOT).iterdir())
            self.assertEqual(self.run_qualification(other, if_unqualified=True), 3)
            self.assertFalse(other.calls)
            self.assertIsNone(self.entry())
            self.assertEqual(sorted(p.name for p in (self.root / RUN_ROOT).iterdir()), same_files)
        run.before_launch = overlap
        self.assertEqual(self.run_qualification(run), 0, self.report)
        self.assertTrue(self.entry().commands)

    def test_only_last_ten_exact_versions_are_retained(self):
        for i in range(MAX_VERSIONS):
            record_qualification(self.config.qualified_claude_file,
                                 VersionQualification(f"2.0.{i}", True, True, DATE))
        self.assertEqual(self.run_qualification(FakeLinux()), 0, self.report)
        self.assertEqual(len(read_qualifications(self.config.qualified_claude_file).entries), MAX_VERSIONS)
        self.assertIsNone(self.entry("2.0.0"))
        self.assertTrue(self.entry().commands)


class QualificationInstallTest(unittest.TestCase):
    def test_reconcile_daily_timer_and_remove_both_units_without_tls(self):
        import configparser
        import test_desk_install

        fixture = test_desk_install.DeskInstallTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        service, timer = (f"llm-switchboard-desk-qualify.{suffix}" for suffix in ("service", "timer"))
        unit_dir = fixture.home / ".config/systemd/user"
        result = fixture.desk_units()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--user enable --now {timer}", fixture.calls())
        self.assertNotIn(f"--user enable --now {service}", fixture.calls())
        config = configparser.ConfigParser()
        config.read(unit_dir / timer)
        self.assertEqual(config["Timer"]["OnCalendar"], "daily")
        self.assertEqual(config["Timer"]["Unit"], service)
        config = configparser.ConfigParser()
        config.read(unit_dir / service)
        self.assertEqual(config["Service"]["Type"], "oneshot")
        self.assertEqual(config["Service"]["ExecStart"],
                         f"{fixture.repo}/bin/llm-switchboard desk qualify-claude --if-unqualified")
        self.assertLess(int(config["Service"]["TimeoutStartSec"]), 360)
        fixture.clear_calls()
        self.assertEqual(fixture.desk_units().returncode, 0)
        self.assertNotIn(f"--user restart {timer}", fixture.calls())
        leaf = Path(fixture.env["XDG_CONFIG_HOME"]) / "llm-switchboard/desk/tls/leaf.key"
        leaf.unlink()
        (fixture.fake / "active" / service).touch()
        result = fixture.desk_units()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--user disable --now {timer}", fixture.calls())
        self.assertIn(f"--user stop {service}", fixture.calls())
        self.assertFalse((unit_dir / timer).exists())
        self.assertFalse((unit_dir / service).exists())
