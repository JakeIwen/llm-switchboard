"""Exercise command admission over HTTPS and the Pi hub's real local channel framing."""

from concurrent.futures import ThreadPoolExecutor
import json
import select
import socket
import threading
import time
from types import SimpleNamespace
from unittest import mock

from desk_fixtures import HubCase, SESSION_A as A, SESSION_B as B, enroll_file, run_desk_cli, wait_until
from llm_switchboard.desk import durable_write, peer
from llm_switchboard.desk.command_fence import FenceEntry, MAX_ENTRIES
from llm_switchboard.desk.command_ops import COMPACT_SECONDS, DELIVERY_SECONDS, INITIAL_STATE_SECONDS
from llm_switchboard.desk.command_rule import CommandName
from llm_switchboard.desk.hub import ChannelConnection
from llm_switchboard.desk.operator import OperatorOp, operator_request
from llm_switchboard.desk.protocol import MessageType as M, decode, encode, read_line
from llm_switchboard.desk.qualification import VersionQualification, record_qualification
from llm_switchboard.paths import MANAGED_ENV_VAR
from llm_switchboard.tmux import Pane
from test_desk_startup_ack import StartupCase

PANE, PARENT, CHILD = 70, 80, 90
VERSION = "2.1.332"
START = "11"
OP = "a" * 32
NEXT_OP = "b" * 32
COMMAND = "/desk/api/command"
LOOKUP = COMMAND + "/op"
TICKET = "/desk/api/ticket"
STATUS = "/desk/api/state"
ARG = "synthetic-private-argument"
OUTPUT = "synthetic-private-output"


class CommandCase(HubCase):
    write_process = StartupCase.write_process

    def start_hub(self, **options):
        def modded(identity):
            return SimpleNamespace(**(vars(identity) | {"mods": True}))

        self.peer = SimpleNamespace(socket_peer_pid=lambda _: CHILD, PeerRefused=peer.PeerRefused,
                                    verify_peer=lambda *args: modded(peer.verify_peer(*args)),
                                    corroborate_peer=lambda *args, **kw: modded(peer.corroborate_peer(*args, **kw)),
                                    recheck_process=peer.recheck_process, recheck=peer.recheck)
        self.pane = Pane("@1", A, "%1", PANE, False, False)
        self.tmux = SimpleNamespace(panes=mock.Mock(return_value=[self.pane]), base_argv=lambda: ["fake-tmux"])
        self.clock_offset = 0
        return super().start_hub(tmux=self.tmux, elapsed=lambda: time.monotonic() + self.clock_offset)

    def setUp(self):
        super().setUp()
        self.config.claude_sessions_dir.mkdir(parents=True)
        exe = self.config.claude_versions_dir / VERSION
        exe.parent.mkdir(parents=True)
        exe.touch()
        self.write_process(PANE, 1, "10", ("bash",), pgrp=PANE, tpgid=PARENT)
        self.write_process(PARENT, PANE, START, ("claude", *self.config.launch_flags, "--resume", A),
                           pgrp=PARENT, tpgid=PARENT, environ={MANAGED_ENV_VAR: A}, exe=exe)
        self.write_process(CHILD, PARENT, "12", self.config.channel_argv, pgrp=PARENT, tpgid=PARENT,
                           exe=self.config.channel_argv[0])
        self.registry(A)
        self.qualify(True)
        self.assertTrue(self.operator(OperatorOp.COMMANDS, enabled=True)["ok"])
        self.bearer = self.token
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.addCleanup(self.pool.shutdown)

    def qualify(self, model):
        record_qualification(self.config.qualified_claude_file,
                             VersionQualification(VERSION, True, model, "2026-12-07T12:00:00Z"))

    def registry(self, session):
        (self.config.claude_sessions_dir / f"{PARENT}.json").write_text(
            json.dumps({"sessionId": session, "pid": PARENT, "procStart": START, "cwd": str(self.home)}))

    def report_socket(self, kind, **fields):
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.settimeout(3)
        sock.connect(str(self.config.channel_socket))
        stream = sock.makefile("rb")
        self.addCleanup(stream.close)
        sock.sendall(encode(kind, **fields))
        line = read_line(stream)
        return decode(line) if line else (None, {})

    def connect(self, ready=True):
        ch = self.channel(A)
        self.assertEqual(ch.first[0], M.WELCOME)
        self.assertEqual(ch.first[1]["commands"], 1)
        if ready:
            self.channel_state(ch)
        return ch

    def channel_state(self, ch, state="ready", ticket="", version=VERSION):
        ch.send(M.COMMAND_STATE, state=state, outstanding=ticket, claude_version=version)
        ch.send(M.PING)
        self.assertEqual(ch.read()[0], M.PONG)

    def operator(self, op=OperatorOp.STATUS, **body):
        return operator_request(self.config.operator_socket, op, **body)

    def post(self, path, data, bearer=None):
        return self.call("POST", path, data, token=self.bearer if bearer is None else bearer)[::2]

    def issue(self, sid=A):
        return self.post(TICKET, {"epoch": self.hub.epoch, "session_id": sid,
                                  "generation": self.target(sid)["generation"]})

    def command_body(self, text="/effort low", op=OP, sid=A):
        status, ticket = self.issue(sid)
        self.assertEqual(status, 200, ticket)
        return {"ticket": ticket["ticket"], "text": text, "op_id": op}

    def start_command(self, ch, text="/effort low", op=OP):
        job = self.pool.submit(self.post, COMMAND, self.command_body(text, op))
        kind, frame = ch.read()
        self.assertEqual(kind, M.COMMAND, frame)
        self.assertEqual((frame["op_id"], frame["expected_session"]), (op, A))
        self.assertEqual(self.lookup(op)["state"], "sent")
        self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
        return job, frame

    def lookup(self, op=OP, bearer=None):
        status, answer = self.post(LOOKUP, {"op_id": op}, bearer)
        self.assertEqual(status, 200, answer)
        return answer

    def result(self, ch, *, op=OP, outcome="ran", steps=None, **fields):
        steps = ([{"command": "effort", "args": "low", "status": "finished"}] if steps is None else steps)
        ch.send(M.COMMAND_RESULT, op_id=op, outcome=outcome, steps=steps,
                required=fields.pop("required", 1), **fields)

    def assert_ack(self, ch, op=OP, known=True):
        kind, ack = ch.read()
        self.assertEqual((kind, ack.get("op_id"), ack.get("known")), (M.COMMAND_ACK, op, known))

    def assert_prompt(self, ch, sid=A):
        _, ticket = self.issue(sid)
        self.assertIn("ticket", ticket)
        self.assertEqual(self.post("/desk/api/send", {"ticket": ticket["ticket"], "text": "accepted prompt"})[0], 200)
        self.assertEqual(ch.read()[0], M.EVENT)


class CommandProtocolTest(CommandCase):
    def test_first_state_gates_routing_and_is_required_by_deadline(self):
        ch = self.connect(False)
        self.assertEqual(self.issue()[0], 409)
        self.clock_offset += INITIAL_STATE_SECONDS
        self.hub.recheck_now()
        self.assertEqual(ch.read(), (None, {}))
        ch = self.connect()
        for state, expected in (("unavailable", 200), ("busy", 409), ("unsafe", 409), ("ready", 200)):
            self.channel_state(ch, state, OP if state == "busy" else "")
            self.assertEqual(self.issue()[0], expected)
        self.channel_state(ch, "unavailable")
        self.assertEqual(self.post(COMMAND, self.command_body())[0], 409)
        self.assert_prompt(ch)

    def test_managed_proof_is_read_only_and_cached(self):
        ch = self.connect()
        self.tmux.panes.return_value = []
        self.assertEqual(self.post(COMMAND, self.command_body())[0], 409)
        self.clock_offset += 3
        self.tmux.panes.return_value = [self.pane]
        for op in (OP, NEXT_OP):
            job, _ = self.start_command(ch, op=op)
            self.result(ch, op=op)
            self.assert_ack(ch, op=op)
            self.assertEqual(job.result(3)[1]["state"], "ran")
        self.assertEqual(self.tmux.panes.call_count, 2)

    def test_successor_hello_claims_both_keys(self):
        self.registry(B)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(str(self.config.channel_socket))
            with sock.makefile("rb") as stream:
                sock.sendall(encode(M.MANAGED_HELLO, session_id=B, launch_id=A))
                self.assertEqual(decode(read_line(stream))[0], M.WELCOME)
                self.assertEqual(self.issue(B)[0], 409)
                sock.sendall(encode(M.COMMAND_STATE, state="ready", outstanding="", claude_version=VERSION))
                sock.sendall(encode(M.PING))
                self.assertEqual(decode(read_line(stream))[0], M.PONG)
                self.clock_offset += 3
                job = self.pool.submit(self.post, COMMAND, self.command_body(sid=B))
                kind, frame = decode(read_line(stream))
                self.assertEqual((kind, frame["expected_session"]), (M.COMMAND, B))
                self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
                entry, = self.hub.command_fence.read().entries
                self.assertEqual((entry.launch_id, entry.expected_session), (A, B))
                sock.sendall(encode(M.COMMAND_UNDELIVERABLE, op_id=OP, reason="command not available"))
                self.assertEqual(job.result(3)[1]["state"], "refused")

    def test_result_only_after_clear_and_restart_requires_verified_parent(self):
        ch = self.connect()
        job, _ = self.start_command(ch, "/clear")
        ch.close()
        old_run = self.hub.epoch
        stored = self.bearer.split(".", 1)[0]
        self.hub.close()
        enroll_file(self.config, A)
        self.registry(B)
        self.hub = self.start_hub()
        self.bearer = self.activate(stored)
        self.assertEqual(self.lookup(), {"state": "no record", "run_id": self.hub.epoch})
        self.assertNotEqual(old_run, self.hub.epoch)
        self.assertEqual(self.operator()["command_unsettled"]["entries"],
                         [{"session_id": A, "launch_id": A, "name": "clear"}])
        payload = {"op_id": OP, "outcome": "ran", "required": 1, "session_after": B, "transition": "observed",
                   "steps": [{"command": "clear", "args": "", "status": "finished"}]}
        kind, _ = self.report_socket(M.COMMAND_REPORT, parent_pid=PARENT, parent_start="99", result=payload)
        self.assertNotEqual(kind, M.COMMAND_ACK)
        self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
        kind, ack = self.report_socket(M.COMMAND_REPORT, parent_pid=PARENT, parent_start=START, result=payload)
        self.assertEqual((kind, ack.get("known")), (M.COMMAND_ACK, False))
        self.assertEqual(self.hub.state.registrations(), [])
        self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
        self.assertEqual(self.lookup()["state"], "no record")
        job.result(10)


class CommandSettlementTest(CommandCase):
    def test_each_positive_clear_refusal_releases_the_fence(self):
        ch = self.connect()
        cases = [
            ("not_taken", {"not_taken": True, "outcome": "declined", "status": "did not run"}),
            ("not_declared", {"proof": "not_declared", "outcome": "declined", "status": "did not run"}),
            ("guard_declined", {"proof": "guard_declined", "outcome": "declined", "status": "declined"}),
            ("undeliverable", {}),
        ]
        for ordinal, (case, evidence) in enumerate(cases, 1):
            with self.subTest(case=case):
                op = f"{ordinal:032x}"
                job, _ = self.start_command(ch, "/clear", op)
                if evidence:
                    step_status = evidence.pop("status")
                    self.result(ch, op=op, reason="Claude was working",
                                steps=[{"command": "clear", "args": "", "status": step_status}], **evidence)
                    self.assert_ack(ch, op=op)
                else:
                    ch.send(M.COMMAND_UNDELIVERABLE, op_id=op, reason="command not available")
                    self.assert_ack(ch, op=op)
                self.assertIn(job.result(3)[1]["state"], ("declined", "refused"))
                self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
                self.assert_prompt(ch)
                # The following case uses the same session: settle the real prompt lock.
                request = self.hub.state_view()["requests"][0]
                ch.send(M.DELIVERED, request_id=request["request_id"])
                ch.send(M.REPLY, request_id=request["request_id"], text="acknowledged", spoken="")
                self.assertEqual(ch.read()[0], M.REPLY_RESULT)

    def test_durable_removal_precedes_ack_publication_and_routing(self):
        ch = self.connect()
        job, _ = self.start_command(ch)
        entered, release = threading.Event(), threading.Event()
        delegate = self.hub.command_fence.settle

        def delay(entry):
            entered.set()
            self.assertTrue(release.wait(3))
            return delegate(entry)

        with mock.patch.object(self.hub.command_fence, "settle", side_effect=delay):
            self.result(ch)
            try:
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.lookup()["state"], "sent")
                self.assertEqual(self.issue()[0], 409)
                self.assertFalse(job.done())
                self.assertFalse(select.select([ch.sock], [], [], 0)[0])
            finally:
                release.set()
            self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["state"], "ran")
        self.assert_prompt(ch)

    def test_session_changed_non_delivery_retries_durable_removal_without_registration(self):
        ch = self.connect()
        job, _ = self.start_command(ch)
        proof = {"op_id": OP, "reason": "session changed"}
        self.registry(B)
        with mock.patch.object(self.hub.command_fence, "settle", side_effect=OSError("synthetic write failure")):
            ch.send(M.COMMAND_UNDELIVERABLE, **proof)
            self.assertEqual(ch.read(), (None, {}))
            self.assertEqual(self.lookup()["state"], "sent")
            self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
        kind, _ = self.report_socket(M.COMMAND_REPORT, parent_pid=PARENT, parent_start="99", undeliverable=proof)
        self.assertNotEqual(kind, M.COMMAND_ACK)
        self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
        kind, ack = self.report_socket(M.COMMAND_REPORT, parent_pid=PARENT, parent_start=START, undeliverable=proof)
        self.assertEqual((kind, ack.get("known")), (M.COMMAND_ACK, True))
        self.assertEqual(self.hub.state.registrations(), [])
        self.assertEqual(job.result(3)[1]["reason"], "session changed")

    def test_finished_step_with_caller_failure_settles_the_fence(self):
        ch = self.connect()
        job, _ = self.start_command(ch)
        steps = [{"command": "effort", "args": "low", "status": "finished", "reason": "command caller failed"}]
        self.result(ch, outcome="failed", steps=steps)
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["steps"], steps)
        self.assert_prompt(ch)

    def test_unproven_result_does_not_settle_and_parent_exit_does(self):
        ch = self.connect()
        job, _ = self.start_command(ch, "/clear")
        self.result(ch, outcome="declined", reason="Claude was working",
                    steps=[{"command": "clear", "args": "", "status": "did not run"}])
        self.clock_offset += DELIVERY_SECONDS + 1
        wait_until(lambda: self.lookup()["state"] == "unknown")
        self.assertEqual(job.result(3)[1]["state"], "unknown")
        self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
        ch.close()
        wait_until(lambda: not self.hub.state.registrations())
        ch = self.connect()
        self.assertEqual(self.issue()[0], 409)
        self.write_process(PARENT, PANE, "22", ("other",), pgrp=PARENT, tpgid=PARENT)
        self.hub.recheck_now()
        self.assertEqual(self.operator()["command_unsettled"]["count"], 0)

    def test_partial_steps_and_token_owned_lookup(self):
        ch = self.connect()
        job, frame = self.start_command(ch, "/m hl")
        self.assertEqual(frame["model_switch"], "allowed")
        ch.send(M.COMMAND_DELIVERED, op_id=OP)
        wait_until(lambda: self.lookup()["state"] == "delivered")
        self.result(ch, outcome="partial", required=2,
                    steps=[{"command": "model", "args": "haiku", "status": "finished", "text": OUTPUT},
                           {"command": "effort", "args": "low", "status": "did not run"}])
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["state"], "partial")
        self.assertEqual(self.lookup(bearer=self.pair()),
                         {"op_id": OP, "run_id": self.hub.epoch, "state": "unknown"})
        replacement = self.activate(self.bearer.split(".", 1)[0])
        self.assertEqual(self.post(LOOKUP, {"op_id": OP})[0], 412)
        self.assertEqual(self.lookup(bearer=replacement)["steps"][0]["text"], OUTPUT)

    def test_lookup_tombstone_stays_until_ticket_lifetime(self):
        ch = self.connect()
        body = self.command_body()
        self.assertEqual(self.lookup()["state"], "no record")
        self.clock_offset += 9 * 60
        self.assertEqual(self.post(COMMAND, body), (409, {"error": "already looked up"}))
        self.clock_offset += 61
        job, _ = self.start_command(ch)
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["state"], "ran")

    def test_lookup_full_does_not_falsely_confirm_no_record(self):
        with mock.patch("llm_switchboard.desk.command_ops.MAX_COMMAND_RECORDS", 1):
            self.assertEqual(self.lookup()["state"], "no record")
            self.assertEqual(self.post(LOOKUP, {"op_id": NEXT_OP}), (503, {"error": "busy, retry"}))


class CommandPolicyTest(CommandCase):
    def test_policy_file_wait_cannot_write_late(self):
        ch = self.connect()
        body = self.command_body()
        with self.hub.enrollment.locked():
            with mock.patch("llm_switchboard.desk.hub_command.COMMAND_REQUEST_SECONDS", 0.25):
                job = self.pool.submit(self.post, COMMAND, body)
                wait_until(lambda: bool(self.operator()["command_ops"]))
                response = job.result(2)
            self.assertEqual(response[1]["state"], "refused")
            self.assertEqual(self.lookup()["reason"], "timed out")
            self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
        self.assert_prompt(ch)

    def test_name_check_and_managed_proof_cannot_admit_late(self):
        self.connect()
        for op, text, method in ((OP, f"/rename {ARG}", "_name_check"),
                                 (NEXT_OP, "/effort low", "_managed_command_pane")):
            entered, release = threading.Event(), threading.Event()

            def delay(*_):
                entered.set()
                self.assertTrue(release.wait(3))

            with (mock.patch.object(self.hub, method, side_effect=delay),
                  mock.patch("llm_switchboard.desk.hub_command.COMMAND_REQUEST_SECONDS", 0.25)):
                job = self.pool.submit(self.post, COMMAND, self.command_body(text, op))
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(job.result(2), (503, {"error": "try again"}))
                finally:
                    release.set()
            self.assertEqual(self.lookup(op)["state"], "no record")
            self.assertEqual(self.operator()["command_unsettled"]["count"], 0)

    def test_reservation_failure_and_cap_prevent_write(self):
        ch = self.connect()
        with mock.patch("llm_switchboard.desk.command_fence.write_durably", side_effect=OSError):
            body = self.command_body()
            job = self.pool.submit(self.post, COMMAND, body)
            wait_until(lambda: self.operator()["command_unsettled"]["count"] == 1)
            self.assertEqual(self.issue()[0], 409)
        self.hub.recheck_now()
        self.assertEqual(job.result(3)[1]["state"], "refused")
        for i in range(MAX_ENTRIES):
            self.hub.command_fence.reserve(FenceEntry(800 + i, "1", B, f"{i:032x}", CommandName.EFFORT, B, 1))
        body = self.command_body(op=NEXT_OP)
        self.assertEqual(self.post(COMMAND, body)[1]["state"], "refused")
        self.assertEqual(self.operator()["command_unsettled"]["count"], MAX_ENTRIES)
        self.assert_prompt(ch)

    def test_revoke_waits_for_the_last_authorized_writer(self):
        ch = self.connect()
        entered, release = threading.Event(), threading.Event()
        original = ChannelConnection.send_command

        def delay(conn, **fields):
            entered.set()
            self.assertTrue(release.wait(3))
            return original(conn, **fields)

        self.hub.state.revoke_wait_seconds = 0.1
        with mock.patch.object(ChannelConnection, "send_command", delay):
            job = self.pool.submit(self.post, COMMAND, self.command_body())
            try:
                self.assertTrue(entered.wait(2))
                revoke = self.operator(OperatorOp.REVOKE)
                self.assertFalse(revoke["settled"])
                self.assertTrue(revoke["in_progress"])
                self.assertIn("terminal command write", revoke["error"])
            finally:
                release.set()
            self.assertEqual(ch.read()[0], M.COMMAND)
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[0], 401)
        self.assertTrue(self.operator(OperatorOp.REVOKE)["ok"])

    def test_activation_after_handoff_retires_response_not_op(self):
        ch = self.connect()
        job, _ = self.start_command(ch)
        replacement = self.activate(self.bearer.split(".", 1)[0])
        self.assertEqual(job.result(3)[0], 412)
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(self.lookup(bearer=replacement)["state"], "ran")

    def test_qualification_version_and_model_gate_only_commands(self):
        ch = self.connect()
        body = self.command_body()
        path = self.config.qualified_claude_file
        path.unlink()
        self.assertEqual(self.post(COMMAND, body)[0], 409)
        path.write_text("malformed")
        self.assertEqual(self.post(COMMAND, body)[0], 409)
        path.unlink()
        self.qualify(False)
        self.channel_state(ch, version="2.1.999")
        self.assertEqual(self.post(COMMAND, body)[0], 409)
        self.channel_state(ch)
        self.assertEqual(self.post(COMMAND, self.command_body("/model haiku"))[0], 409)
        job, frame = self.start_command(ch)
        self.assertEqual(frame["model_switch"], "terminal")
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["state"], "ran")
        self.channel_state(ch, version="2.1.999")
        self.assert_prompt(ch)

    def test_install_drain_blocks_new_admissions_and_survives_restart(self):
        ch = self.connect()
        job, _ = self.start_command(ch)
        draining = self.pool.submit(run_desk_cli, self.home, "install-drain")
        wait_until(lambda: self.operator()["commands_enabled"] is False)
        self.assertFalse(draining.done())
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["state"], "ran")
        completed = draining.result(8)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.post(COMMAND, self.command_body(op=NEXT_OP))[0], 409)
        self.hub.close()
        self.hub = self.start_hub()
        self.assertIs(self.operator()["commands_enabled"], False)

    def test_switch_update_repairs_a_non_boolean_without_dropping_valid_values(self):
        from llm_switchboard.desk.enrollment import DeskSettings

        self.config.settings_file.write_text('{"sends_enabled": 1, "commands_enabled": true}')
        settings = DeskSettings(self.config.settings_file)
        self.assertFalse(settings.commands_enabled())
        settings.set_sends_enabled(True)
        self.assertIs(json.loads(self.config.settings_file.read_text())["sends_enabled"], True)
        self.assertTrue(settings.commands_enabled())

    def test_switches_keep_other_values_and_command_retry_fsyncs_again(self):
        args = ("voice", "on")
        self.assertEqual(run_desk_cli(self.home, *args).returncode, 0)
        self.assertTrue(self.operator()["commands_enabled"])
        with mock.patch.object(durable_write, "_fsync_dir", side_effect=OSError):
            self.assertNotEqual(run_desk_cli(self.home, "commands", "off").returncode, 0)
        self.assertFalse(json.loads(self.config.settings_file.read_text())["commands_enabled"])
        with mock.patch.object(durable_write, "_fsync_dir", wraps=durable_write._fsync_dir) as fsync:
            self.assertEqual(run_desk_cli(self.home, "commands", "off").returncode, 0)
            fsync.assert_called_once()
        self.assertFalse(self.operator()["commands_enabled"])
        self.assertFalse(self.hub.state_view()["commands_enabled"])
        self.assertTrue(self.hub.state_view()["voice_confirm_enabled"])


class CommandStatusTest(CommandCase):
    def test_status_capture_does_not_survive_session_change(self):
        self.connect()
        capture = b"5\n" + ("─────\n❯    \n─────\n" + OUTPUT + "\n").encode()

        def change_session(*_, **__):
            self.registry(B)
            return SimpleNamespace(returncode=0, stdout_overflow=False, stdout=capture)

        with mock.patch("llm_switchboard.desk.hub_command.run_bounded", side_effect=change_session):
            status, result = self.post(COMMAND, self.command_body("/status"))
        self.assertEqual((status, result["state"], result["note"]), (200, "ran", "status line not visible right now"))
        self.assertNotIn(OUTPUT, result["output"])
        self.assertEqual(self.operator()["command_unsettled"]["count"], 0)

    def test_command_exception_logs_no_argument(self):
        self.connect()
        body = self.command_body(f"/rename {ARG}")
        with (mock.patch.object(self.hub, "command", side_effect=RuntimeError(ARG)),
              self.assertLogs("llm_switchboard.desk", level="ERROR") as logged):
            self.assertEqual(self.post(COMMAND, body)[0], 500)
        self.assertNotIn(ARG, "\n".join(logged.output))
        self.assertEqual(self.lookup()["state"], "no record")

    def test_successful_status_capture_is_one_read_only_capture(self):
        self.connect()
        capture = b"5\n" + ("─────\n❯    \n─────\n" + OUTPUT + "\n").encode()
        result = SimpleNamespace(returncode=0, stdout_overflow=False, stdout=capture)
        with mock.patch("llm_switchboard.desk.hub_command.run_bounded", return_value=result) as child:
            status, answer = self.post(COMMAND, self.command_body("/status"))
        self.assertEqual((status, answer["state"], answer["output"][-1]), (200, "ran", OUTPUT))
        self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
        child.assert_called_once()
        argv = child.call_args.args[0]
        self.assertEqual(argv[-4:], ["capture-pane", "-p", "-t", "%1"])
        self.assertNotIn("-e", argv)

    def test_rename_argument_and_result_never_enter_durable_file_or_log(self):
        ch = self.connect()
        name_check = SimpleNamespace(returncode=0, stdout_overflow=False, stderr_overflow=False)
        with (mock.patch("llm_switchboard.desk.hub_command.run_bounded", return_value=name_check) as child,
              self.assertLogs("llm_switchboard.desk", level="INFO") as logged):
            job, frame = self.start_command(ch, f"/rename {ARG}")
            self.assertEqual(frame["arg"], ARG)
            self.assertNotIn(ARG, self.hub.command_fence.path.read_text())
            argv = child.call_args.args[0]
            self.assertNotIn(ARG, argv)
            self.assertEqual(child.call_args.kwargs["input"], ARG.encode())
            self.result(ch, steps=[{"command": "rename", "args": ARG, "status": "finished", "text": OUTPUT}])
            self.assert_ack(ch)
            self.assertEqual(job.result(3)[1]["steps"][0]["text"], OUTPUT)
        for marker in (ARG, OUTPUT):
            self.assertNotIn(marker, "\n".join(logged.output))
            self.assertNotIn(marker, self.hub.command_fence.path.read_text())


class CommandRaceTest(CommandCase):
    def test_reader_expires_claim_while_reservation_is_still_syncing(self):
        ch = self.connect()
        entered, release = threading.Event(), threading.Event()
        delegate = self.hub.command_fence.reserve

        def reserve(entry):
            entered.set()
            self.assertTrue(release.wait(3))
            return delegate(entry)

        with (mock.patch.object(self.hub.command_fence, "reserve", side_effect=reserve),
              mock.patch("llm_switchboard.desk.hub_command.COMMAND_REQUEST_SECONDS", 0.4)):
            job = self.pool.submit(self.post, COMMAND, self.command_body())
            try:
                self.assertTrue(entered.wait(2))
                self.clock_offset += 2
                self.assertEqual(self.lookup()["state"], "pending")
                self.assertEqual(self.issue()[0], 409)
                self.assertEqual(job.result(2)[1]["state"], "pending")
            finally:
                release.set()
        wait_until(lambda: self.lookup()["state"] == "refused")
        self.assertEqual(self.lookup()["reason"], "timed out")
        self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
        self.assert_prompt(ch)  # the next frame is EVENT, never the late COMMAND

    def test_activation_replacement_waits_for_writer_to_return(self):
        ch = self.connect()
        entered, release = threading.Event(), threading.Event()
        original = ChannelConnection.send_command

        def delay(conn, **fields):
            entered.set()
            self.assertTrue(release.wait(3))
            return original(conn, **fields)

        with mock.patch.object(ChannelConnection, "send_command", delay):
            job = self.pool.submit(self.post, COMMAND, self.command_body())
            try:
                self.assertTrue(entered.wait(2))
                activate = self.pool.submit(self.activate, self.bearer.split(".", 1)[0])
                with self.assertRaises(TimeoutError):
                    activate.result(0.1)
                self.assertEqual(self.lookup()["state"], "sent")
            finally:
                release.set()
            self.assertEqual(ch.read()[0], M.COMMAND)
            replacement = activate.result(3)
        self.assertEqual(job.result(3)[0], 412)
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(self.lookup(bearer=replacement)["state"], "ran")

    def test_sends_off_and_unenrollment_after_admission_block_dispatch(self):
        ch = self.connect()
        for op_id, operator, data, reason in ((OP, OperatorOp.SENDS, {"enabled": False}, "sends off"),
                                                (NEXT_OP, OperatorOp.UNENROLL, {"session_id": A}, "target changed; not sent")):
            entered, release = threading.Event(), threading.Event()

            def delay(*_):
                entered.set()
                self.assertTrue(release.wait(3))

            with mock.patch.object(self.hub, "_recheck", side_effect=delay):
                job = self.pool.submit(self.post, COMMAND, self.command_body(op=op_id))
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(self.lookup(op_id)["state"], "pending")
                    self.assertTrue(self.operator(operator, **data)["ok"])
                finally:
                    release.set()
            self.assertEqual(job.result(3)[1]["state"], "refused")
            self.assertIn(reason, self.lookup(op_id)["reason"])
            self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
            self.assertTrue(self.operator(OperatorOp.SENDS, enabled=True)["ok"])
        self.assertEqual(ch.read(), (None, {}))

    def test_compact_lost_channel_holds_parent_until_budget_then_keeps_fence(self):
        ch = self.connect()
        job, _ = self.start_command(ch, f"/compact {ARG}")
        ch.send(M.COMMAND_DELIVERED, op_id=OP)
        wait_until(lambda: self.lookup()["state"] == "delivered")
        ch.close()
        wait_until(lambda: not self.hub.state.registrations())
        ch = self.connect()
        self.clock_offset += COMPACT_SECONDS - 2
        self.assertEqual(self.lookup()["state"], "delivered")
        self.assertEqual(self.issue()[0], 409)
        self.clock_offset += 3
        self.assertEqual(self.lookup()["state"], "unknown")
        self.assertEqual(job.result(10)[1]["state"], "unknown")
        self.assertEqual(self.issue()[0], 409)
        self.result(ch, steps=[{"command": "compact", "args": ARG, "status": "finished"}])
        self.assert_ack(ch)
        self.assertEqual(self.lookup()["state"], "unknown")
        self.assert_prompt(ch)

    def test_failed_removal_fsync_never_publishes_or_acknowledges_early(self):
        ch = self.connect()
        job, _ = self.start_command(ch)
        with mock.patch.object(durable_write, "_fsync_dir", side_effect=OSError):
            self.result(ch)
            ch.send(M.PING)
            self.assertEqual(ch.read()[0], M.PONG)  # the result frame was handled, with no ACK
            self.assertEqual(self.hub.command_fence.path.read_text(), "[]")
            self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
            self.assertEqual(self.lookup()["state"], "sent")
            self.assertEqual(self.issue()[0], 409)
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["state"], "ran")
        self.assert_prompt(ch)

    def test_removal_and_reservation_serialize_and_persist(self):
        from llm_switchboard.desk.command_fence import CommandFence

        first = self.hub.command_fence
        second = CommandFence(first.path)
        old = FenceEntry(PARENT, START, A, OP, CommandName.EFFORT, A, 1)
        new = FenceEntry(PARENT + 1, START, B, NEXT_OP, CommandName.COMPACT, B, 2)
        first.reserve(old)
        written, release = threading.Event(), threading.Event()
        original = durable_write.write_durably

        def write(path, data):
            if data == b"[]":
                written.set()
                self.assertTrue(release.wait(3))
            return original(path, data)

        with mock.patch("llm_switchboard.desk.command_fence.write_durably", side_effect=write):
            one = self.pool.submit(first.settle, old)
            try:
                self.assertTrue(written.wait(2))
                two = self.pool.submit(second.reserve, new)
                with self.assertRaises(TimeoutError):
                    two.result(0.1)
            finally:
                release.set()
            one.result(3)
            two.result(3)
        self.hub.close()
        self.hub = self.start_hub()
        self.assertEqual(self.hub.command_fence.read().entries, (new,))

    def test_revocation_and_activation_before_handoff_never_write(self):
        ch = self.connect()
        for op_id, revoke in ((OP, False), (NEXT_OP, True)):
            entered, release = threading.Event(), threading.Event()

            def delay(*_):
                entered.set()
                self.assertTrue(release.wait(3))

            with mock.patch.object(self.hub, "_recheck", side_effect=delay):
                job = self.pool.submit(self.post, COMMAND, self.command_body(op=op_id))
                try:
                    self.assertTrue(entered.wait(2))
                    if revoke:
                        self.assertTrue(self.operator(OperatorOp.REVOKE)["ok"])
                    else:
                        replacement = self.activate(self.bearer.split(".", 1)[0])
                finally:
                    release.set()
                self.assertEqual(job.result(3)[0], 401 if revoke else 412)
            wait_until(lambda: not self.operator()["command_ops"])
            self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
            if not revoke:
                self.bearer = replacement
                self.assertEqual(self.lookup(op_id)["state"], "refused")
            ch.send(M.PING)
            self.assertEqual(ch.read()[0], M.PONG)

    def test_uncertain_writer_failure_keeps_durable_parent_fenced(self):
        ch = self.connect()
        with mock.patch.object(ChannelConnection, "send_command", return_value=False):
            status, answer = self.post(COMMAND, self.command_body())
        self.assertEqual((status, answer["state"]), (200, "unknown"))
        self.assertEqual(ch.read(), (None, {}))
        self.assertEqual(self.operator()["command_unsettled"]["count"], 1)
        self.connect()
        self.assertEqual(self.issue()[0], 409)

    def test_live_clear_needs_matching_observed_transition(self):
        ch = self.connect()
        job, _ = self.start_command(ch, "/clear")
        step = {"command": "clear", "args": "", "status": "finished"}
        self.result(ch, steps=[step], session_after=A, transition="observed")
        ch.send(M.PING)
        self.assertEqual(ch.read()[0], M.PONG)
        self.assertEqual(self.lookup()["state"], "sent")
        self.registry(B)
        self.result(ch, steps=[step], session_after=B, transition="observed")
        self.assert_ack(ch)
        self.assertEqual((job.result(3)[1]["state"], self.lookup()["note"]), ("ran", "conversation changed"))

    def test_result_must_match_the_held_command_and_expanded_step(self):
        ch = self.connect()
        job, _ = self.start_command(ch, "/e l")
        self.result(ch, steps=[{"command": "effort", "args": "high", "status": "finished"}])
        ch.send(M.PING)
        self.assertEqual(ch.read()[0], M.PONG)
        self.assertEqual(self.lookup()["state"], "sent")
        self.result(ch)
        self.assert_ack(ch)
        self.assertEqual(job.result(3)[1]["state"], "ran")
        job, _ = self.start_command(ch, "/m hl", NEXT_OP)
        self.result(ch, op=NEXT_OP, outcome="declined", proof="not_declared", reason="can't resolve hl",
                    required=2, diagnostic="unresolved selection", steps=[{"command": "effort", "args": "low",
                                                                            "status": "did not run"}])
        self.assert_ack(ch, NEXT_OP)
        self.assertEqual(job.result(3)[1]["diagnostic"], "unresolved selection")
        self.assert_prompt(ch)

    def test_existing_predecessor_prompt_lock_refuses_successor_command(self):
        ch = self.connect()
        self.assert_prompt(ch)
        ch.close()
        wait_until(lambda: not self.hub.state.registrations())
        self.registry(B)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(str(self.config.channel_socket))
            with sock.makefile("rb") as stream:
                sock.sendall(encode(M.MANAGED_HELLO, session_id=B, launch_id=A))
                kind, _ = decode(read_line(stream))
                self.assertIs(kind, M.WELCOME)
                sock.sendall(encode(M.COMMAND_STATE, state="ready", outstanding="", claude_version=VERSION))
                sock.sendall(encode(M.PING))
                self.assertEqual(decode(read_line(stream))[0], M.PONG)
                self.assertEqual(self.issue(B)[0], 409)
                self.assertEqual(self.target(B)["blocked_by_session_id"], A)
                self.assertEqual(self.operator()["command_unsettled"]["count"], 0)
