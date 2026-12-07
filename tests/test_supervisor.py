from dataclasses import replace
import json
import os
import shlex
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from llm_switchboard.desk.config import PORT_ENV, DeskConfig
from llm_switchboard.desk.enrollment import Enrollment
from llm_switchboard.desk.model import MAX_DESK_FILE_BYTES

from llm_switchboard.live_registry import LiveProcess
from llm_switchboard.paths import MANAGED_ENV_VAR
from llm_switchboard.store import Store
from llm_switchboard.supervisor import RC_GRACE_S, State, Supervisor
from llm_switchboard.supervisor_state import NO_RC_RESTART_S

from fakes import SID, SID2, Clock, FakeConnectivity, FakeIndex, FakeTmux, transcript, isolated_home


class SupervisorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(isolated_home(Path(tmp.name)))
        self.store = Store(Path(tmp.name) / "sessions.json")
        self.tmux = FakeTmux()
        self.net = FakeConnectivity()
        self.clock = Clock()
        self.live: list[LiveProcess] = []
        self.sup = Supervisor(self.store, FakeIndex(transcript(), transcript(SID2, "other")), self.tmux,
                              self.net, registry=lambda: self.live, clock=self.clock)

    def state(self, sid=SID):
        return self.sup.snapshot()[sid].state

    def test_launches_enabled_session_through_claudepd_with_remote_control(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.assertEqual(self.state(), State.STARTING)
        [(sid, command, env)] = self.tmux.started
        self.assertEqual(sid, SID)
        self.assertEqual(env, {MANAGED_ENV_VAR: SID})
        argv = shlex.split(command)
        self.assertEqual(argv[:3], ["exec", "bash", "-lic"])
        inner = shlex.split(argv[3])
        self.assertIn("claudepd", inner)
        self.assertEqual(inner[inner.index("--resume") + 1], SID)
        self.assertEqual(inner[inner.index("--remote-control") + 1], "Telemetrics app changes")
        self.assertEqual(inner[:3], ["cd", "--", "/home/pi/dev/obd-things"])

    def test_enrollment_edits_only_affect_subsequent_launches_of_that_session(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        _, plain, _ = self.tmux.started[-1]
        first = self.tmux.window_for(SID).window_id
        config = DeskConfig.from_env()
        enrollment = Enrollment(config.enrolled_file)
        enrollment.enroll(SID, self.clock())
        self.store.set_enabled(SID2, True)
        self.sup.reconcile()
        [(other, other_command, _)] = self.tmux.started[1:]
        self.assertEqual(other, SID2)
        self.assertNotIn("--mcp-config", other_command)
        self.assertEqual(self.tmux.killed, [])

        self.sup.request_restart(SID)
        self.sup.reconcile()
        self.assertEqual(self.tmux.killed, [first])
        args = shlex.split(shlex.split(self.tmux.started[-1][1])[3])
        flags = config.launch_flags + config.mod_flags
        self.assertEqual(args[-len(flags):], list(flags))
        enrollment.unenroll(SID)
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 3)
        self.assertEqual(self.tmux.killed, [first])
        self.sup.request_restart(SID)
        self.sup.reconcile()
        self.assertEqual(self.tmux.started[-1][1], plain)

    def test_bad_hub_port_and_unreadable_or_malformed_enrollment_do_not_block_launch(self):
        config = DeskConfig.from_env()
        Enrollment(config.enrolled_file).enroll(SID, self.clock())
        self.store.set_enabled(SID, True)
        with patch.dict("os.environ", {PORT_ENV: "not-a-port"}):
            sup = Supervisor(self.store, self.sup.index, self.tmux, self.net, registry=lambda: [], clock=self.clock)
            sup.reconcile()
        self.assertIn("--mcp-config", self.tmux.started[-1][1])

        # The read itself refused, as a file without read permission is.
        with patch("llm_switchboard.desk.enrollment.read_bounded", side_effect=PermissionError):
            sup.request_restart(SID)
            sup.reconcile()
        self.assertNotIn("--mcp-config", self.tmux.started[-1][1])
        invalid_record = json.dumps({"sessions": {SID: {"since": 1}, SID2: None}})
        for malformed in ("{", invalid_record, "[" * 2000 + "]" * 2000):
            with self.subTest(prefix=malformed[:20]):
                config.enrolled_file.write_text(malformed)
                before = len(self.tmux.started)
                sup.request_restart(SID)
                sup.reconcile()
                self.assertEqual(len(self.tmux.started), before + 1)
                self.assertNotIn("--mcp-config", self.tmux.started[-1][1])

    def test_an_enrollment_fifo_or_oversize_file_never_stalls_a_launch(self):
        config = DeskConfig.from_env()
        Enrollment(config.enrolled_file).enroll(SID, self.clock())
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.assertIn("--mcp-config", self.tmux.started[-1][1])
        # A valid enrollment, padded past the cap with JSON whitespace.
        oversize = json.dumps({"sessions": {SID: {"since": 1}}}) + " " * MAX_DESK_FILE_BYTES
        for name, replace_file in (("FIFO with no writer", lambda: os.mkfifo(config.enrolled_file)),
                                   ("oversize", lambda: config.enrolled_file.write_text(oversize))):
            with self.subTest(name):
                config.enrolled_file.unlink()
                replace_file()
                before = len(self.tmux.started)
                self.sup.request_restart(SID)
                self._reconcile_within(5)
                self.assertEqual(len(self.tmux.started), before + 1)
                self.assertNotIn("--mcp-config", self.tmux.started[-1][1])

    def _reconcile_within(self, seconds):
        """One pass on its own thread; a pass still blocked after `seconds` fails."""
        done = threading.Event()
        threading.Thread(target=lambda: (self.sup.reconcile(), done.set()), daemon=True).start()
        if not done.wait(seconds):
            path = DeskConfig.from_env().enrolled_file
            # Release a reader stuck opening the FIFO, so the thread ends.
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            self.fail(f"the launch pass was still blocked after {seconds} s")

    def test_custom_name_is_used_for_remote_control(self):
        self.store.set_enabled(SID, True)
        self.store.set_name(SID, "van telemetrics")
        self.sup.reconcile()
        inner = shlex.split(shlex.split(self.tmux.started[0][1])[3])
        self.assertEqual(inner[inner.index("--remote-control") + 1], "van telemetrics")

    def test_running_once_rc_marker_shows(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.tmux.screens[self.tmux.window_for(SID).window_id] = "… /rc active"
        self.sup.reconcile()
        self.assertEqual(self.state(), State.RUNNING)
        self.assertEqual(len(self.tmux.started), 1)

    def test_attention_when_rc_never_shows_or_prompt_waits(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.clock.t += RC_GRACE_S + 1
        self.sup.reconcile()
        self.assertEqual(self.state(), State.ATTENTION)
        self.tmux.screens[self.tmux.window_for(SID).window_id] = "Yes, I trust this folder\nEnter to confirm"
        self.sup.reconcile()
        self.assertIn("trust", self.sup.snapshot()[SID].detail)

    def idle(self, status="idle"):
        self.live = [LiveProcess(pid=7, session_id=SID, cwd="", status=status, managed_for=SID, rss_kb=1)]

    def lose_rc(self):
        """Launch SID, idle, and let it run past the grace period with no Remote Control."""
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.tmux.screens[self.tmux.window_for(SID).window_id] = "❯ \n  ~/dev · Opus"
        self.idle()
        self.clock.t += RC_GRACE_S + 1
        self.sup.reconcile()
        self.assertEqual(self.state(), State.ATTENTION)

    def set_screen(self, text):
        self.tmux.screens[self.tmux.window_for(SID).window_id] = text

    def test_idle_session_without_rc_is_restarted_then_less_often(self):
        self.lose_rc()
        self.assertIn("automatically in 10 min", self.sup.snapshot()[SID].detail)
        self.clock.t += NO_RC_RESTART_S - 1
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 1)
        self.clock.t += 1
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 2)
        self.assertEqual(self.state(), State.STARTING)
        # Still no Remote Control after the restart: the next one waits twice as long.
        self.set_screen("❯ ")
        self.clock.t += RC_GRACE_S + 1
        self.sup.reconcile()
        self.clock.t += NO_RC_RESTART_S
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 2)
        self.clock.t += NO_RC_RESTART_S
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 3)
        # Once Remote Control comes back, the delay starts over.
        self.set_screen("… /rc active")
        self.sup.reconcile()
        self.assertEqual(self.sup.snapshot()[SID].auto_restarts, 0)

    def test_no_automatic_restart_while_busy_unknown_or_watched(self):
        self.lose_rc()
        self.clock.t += NO_RC_RESTART_S
        for status in ("busy", ""):
            self.idle(status)
            self.sup.reconcile()
        self.live = []
        self.sup.reconcile()
        self.idle()
        window = self.tmux.window_for(SID)
        self.tmux.wins[window.window_id] = replace(window, viewers=1)
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 1)
        self.tmux.wins[window.window_id] = replace(window, viewers=0)
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 2)

    def test_registry_bridge_keeps_a_session_running_without_the_indicator(self):
        self.lose_rc()
        self.live = [LiveProcess(pid=7, session_id=SID, cwd="", status="idle", managed_for=SID, rss_kb=1,
                                 remote_control=True)]
        self.clock.t += NO_RC_RESTART_S * 2
        self.sup.reconcile()
        self.assertEqual(self.state(), State.RUNNING)
        self.assertEqual(len(self.tmux.started), 1)

    def test_restart_rechecks_the_window_after_the_pass_snapshot(self):
        self.lose_rc()
        self.clock.t += NO_RC_RESTART_S
        window = self.tmux.window_for(SID)
        windows = self.tmux.windows
        reads = []

        def attach_after_first_read():
            reads.append(1)
            listed = windows()
            # Someone attaches while the pass is under way.
            self.tmux.wins[window.window_id] = replace(window, viewers=1)
            return listed
        self.tmux.windows = attach_after_first_read
        self.sup.reconcile()
        self.assertEqual(len(reads), 2)
        self.assertEqual(len(self.tmux.started), 1)

    def test_blank_capture_is_not_lost_rc(self):
        self.lose_rc()
        self.set_screen("")
        self.clock.t += NO_RC_RESTART_S * 2
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 1)

    def test_quick_exit_backs_off_then_relaunches(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.tmux.exit(SID, 1)
        self.sup.reconcile()
        status = self.sup.snapshot()[SID]
        self.assertEqual(status.state, State.BACKOFF)
        self.assertEqual(status.last_exit.status, 1)
        self.assertEqual(self.tmux.wins, {})
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 1)
        self.clock.t = status.next_attempt
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 2)

    def test_repeated_failures_grow_the_backoff(self):
        self.store.set_enabled(SID, True)
        delays = []
        for _ in range(3):
            self.sup.reconcile()
            self.tmux.exit(SID, 1)
            self.sup.reconcile()
            status = self.sup.snapshot()[SID]
            delays.append(status.next_attempt - self.clock.t)
            self.clock.t = status.next_attempt
        self.assertEqual(delays, sorted(delays))
        self.assertLess(delays[0], delays[2])

    def test_disabling_closes_the_window(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.store.set_enabled(SID, False)
        self.sup.reconcile()
        self.assertEqual(self.tmux.wins, {})
        self.assertNotIn(SID, self.sup.snapshot())

    def test_waits_while_open_in_another_process(self):
        self.live = [LiveProcess(pid=42, session_id=SID, cwd="", status="idle", managed_for=None, rss_kb=1)]
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.assertEqual(self.state(), State.ELSEWHERE)
        self.assertEqual(self.tmux.started, [])
        self.live = []
        self.sup.reconcile()
        self.assertEqual(len(self.tmux.started), 1)

    def test_own_process_is_not_mistaken_for_another(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.live = [LiveProcess(pid=7, session_id=SID, cwd="", status="busy", managed_for=SID, rss_kb=2048)]
        self.sup.reconcile()
        status = self.sup.snapshot()[SID]
        self.assertFalse(status.duplicate)
        self.assertTrue(status.busy)
        self.assertEqual(status.pid, 7)

    def test_waits_for_network(self):
        self.net.up = False
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        self.assertEqual(self.state(), State.OFFLINE)
        self.assertEqual(self.tmux.started, [])

    def test_restart_request_relaunches_in_one_pass(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        first = self.tmux.window_for(SID).window_id
        self.sup.request_restart(SID)
        self.sup.reconcile()
        self.assertIn(first, self.tmux.killed)
        self.assertEqual(len(self.tmux.started), 2)

    def test_missing_transcript(self):
        self.store.set_enabled("11111111-2222-3333-4444-555555555555", True)
        self.sup.reconcile()
        self.assertEqual(self.state("11111111-2222-3333-4444-555555555555"), State.MISSING)

    def test_adopts_windows_left_by_a_previous_run(self):
        self.store.set_enabled(SID, True)
        self.sup.reconcile()
        fresh = Supervisor(self.store, self.sup.index, self.tmux, self.net, registry=lambda: [], clock=self.clock)
        fresh.reconcile()
        self.assertEqual(len(self.tmux.started), 1)


if __name__ == "__main__":
    unittest.main()
