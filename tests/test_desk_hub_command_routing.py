"""Hub command enrollment, timer ordering and lookup retention over HTTPS and Unix sockets."""

import json
import threading
from unittest import mock

from desk_fixtures import SESSION_A as A, SESSION_B as B, SESSION_C as C, enroll_file
from llm_switchboard.desk.command_ops import COMPACT_SECONDS
from llm_switchboard.desk.protocol import MessageType as M
from llm_switchboard.desk.refusals import Refusal
from llm_switchboard.paths import MANAGED_ENV_VAR
from test_desk_terminal_commands import (COMMAND, OUTPUT, OP, NEXT_OP, PANE, PARENT, CHILD, VERSION, CommandCase)


class CommandHubRoutingTest(CommandCase):
    def test_timer_arm_while_page_unenrolls_managed_successor(self):
        self.registry(B)
        successor = self.report_socket(M.MANAGED_HELLO, session_id=B, launch_id=A)
        self.assertEqual(successor[0], M.WELCOME)
        enroll_file(self.config, A, B, C)
        self.hub.refresh_files()
        parent, child = PARENT + 1, CHILD + 1
        self.peer.socket_peer_pid = lambda _: child
        exe = self.config.claude_versions_dir / VERSION
        self.write_process(parent, PANE, "21", ("claude", *self.config.launch_flags, "--resume", C),
                           pgrp=parent, tpgid=parent, environ={MANAGED_ENV_VAR: C}, exe=exe)
        self.write_process(child, parent, "22", self.config.channel_argv, pgrp=parent, tpgid=parent,
                           exe=self.config.channel_argv[0])
        (self.config.claude_sessions_dir / f"{parent}.json").write_text(
            json.dumps({"sessionId": C, "pid": parent, "procStart": "21"}))
        # Both routes reach this barrier: the successor is dropped by the page
        # with its authorization hold live, while an ordinary hello arms a timer.
        barrier = threading.Barrier(2, timeout=3)
        arm, drop = self.hub._arm_command_state_timeout, self.hub._drop_connection
        reg, = self.hub.state.registrations()
        lock = self.hub._command_timers_lock
        armed, inversion = threading.Event(), threading.Event()
        arming = threading.local()

        class TimersLock:
            def __enter__(self):
                if getattr(arming, "active", False) and not state._mutex._is_owned():
                    # Flag and abort the inversion instead of leaving the test's
                    # worker threads wedged for the rest of the suite.
                    inversion.set()
                    raise RuntimeError("arming took timers before state")
                if not lock.acquire(timeout=3):
                    raise TimeoutError("timers lock")

            def __exit__(self, *_):
                lock.release()

        def rendezvous_arm(conn_id):
            if conn_id != reg.conn_id:
                arming.active = True
                barrier.wait()
            try:
                arm(conn_id)
                if conn_id != reg.conn_id:
                    armed.set()
            finally:
                arming.active = False

        def rendezvous_drop(conn_id, reason):
            if conn_id == reg.conn_id and reason == "unenrolled":
                barrier.wait()
            drop(conn_id, reason)

        state = self.hub.state
        with (mock.patch.object(self.hub, "_command_timers_lock", TimersLock()),
              mock.patch.object(self.hub, "_arm_command_state_timeout", side_effect=rendezvous_arm),
              mock.patch.object(self.hub, "_drop_connection", side_effect=rendezvous_drop)):
            ordinary = self.channel(C)
            self.assertEqual(ordinary.first[0], M.WELCOME, ordinary.first[1])
            result = self.post("/desk/api/unenroll", {"session_id": B})
            self.assertEqual(result[0], 200, result)
            self.assertFalse(inversion.is_set())
            self.assertTrue(armed.wait(3))
            self.channel_state(ordinary)

    def test_expired_result_stays_seen_without_retaining_details(self):
        ch = self.connect()
        job, _ = self.start_command(ch)
        self.result(ch, steps=[{"command": "effort", "args": "low", "status": "finished", "text": OUTPUT}])
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["steps"][0]["text"], OUTPUT)
        self.clock_offset += COMPACT_SECONDS + 1
        self.assertEqual(self.lookup(), {"op_id": OP, "run_id": self.hub.epoch, "state": "unknown"})
        body = self.command_body()
        self.assertEqual(self.post(COMMAND, body), (409, {"error": "command already seen"}))
        with mock.patch("llm_switchboard.desk.command_ops.MAX_SEEN_COMMAND_IDS", 1):
            self.assertEqual(self.post(COMMAND, body | {"op_id": NEXT_OP}), (503, {"error": "busy, retry"}))
        self.assertEqual(self.lookup(NEXT_OP)["state"], "no record")

    def test_ordinary_command_requires_both_enrollment_files_at_admission(self):
        ch = self.connect()
        self.config.remote_enrolled_file.write_text("{")
        self.hub.refresh_files()
        for text in ("/effort low", "/status"):
            with self.subTest(text=text):
                self.assertEqual(self.post(COMMAND, self.command_body(text)),
                                 (503, {"error": Refusal.ENROLLMENT_FILES_UNREADABLE}))
        self.assertEqual(self.lookup()["state"], "no record")
        self.assert_prompt(ch)

    def test_ordinary_command_rechecks_both_enrollment_files_at_handoff(self):
        ch = self.connect()
        original = self.hub.state.begin_command

        def admit(*args, **kwargs):
            op = original(*args, **kwargs)
            self.config.remote_enrolled_file.write_text("{")
            return op

        with mock.patch.object(self.hub.state, "begin_command", side_effect=admit):
            status, answer = self.post(COMMAND, self.command_body())
        self.assertEqual((status, answer["state"], answer["reason"]),
                         (200, "refused", Refusal.ENROLLMENT_FILES_UNREADABLE))
        self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
        self.assert_prompt(ch)
