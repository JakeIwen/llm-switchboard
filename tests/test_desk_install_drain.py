"""Exercise the installer through the desk CLI using real files and operator sockets."""

import errno
import json
import os
import threading
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr
from io import StringIO

from desk_fixtures import SESSION_A, desk_config, install_cert, make_home, wait_until
from llm_switchboard.desk import cli, durable_write, install_cli
from llm_switchboard.desk.command_fence import CommandFence, FenceEntry, FILE_NAME
from llm_switchboard.desk.command_rule import CommandName
from llm_switchboard.desk.enrollment import DeskSettings
from llm_switchboard.desk.install_drain import DrainRefused, drain
from llm_switchboard.desk.hub import Hub
from llm_switchboard.desk.operator import OperatorOp, OperatorServer, operator_request
from llm_switchboard.desk.run_lock import RunLockHeld, probe

ENTRY = FenceEntry(12, "34", SESSION_A, "a" * 32, CommandName.COMPACT, SESSION_A, 5)


def _operator_status(config):
    return operator_request(config.operator_socket, OperatorOp.STATUS)


class InstallDrainTest(unittest.TestCase):
    def setUp(self):
        self.config = desk_config(make_home(self))
        self.config.config_dir.mkdir(parents=True, mode=0o700)
        self.fence = self.config.config_dir / FILE_NAME
        self.settings = DeskSettings(self.config.settings_file)
        self.requests = []

    def answer(self, *answers):
        replies = iter(answers)

        def respond(request):
            self.requests.append(request)
            return next(replies, {"ok": False})

        server = OperatorServer(self.config.operator_socket, respond)
        server.start()
        self.addCleanup(server.close)
        return server

    def test_fresh_persists_off_before_releasing_probe(self):
        self.settings.set_commands_enabled(True)
        inside = threading.Event()
        released = threading.Event()
        actual = durable_write._fsync_dir
        outcomes = []

        def waiting_hub():
            if not inside.wait(5):
                return

            def try_start():
                try:
                    with probe(self.config.hub_run_lock):
                        hub = Hub(self.config)
                        try:
                            hub.refresh_files()
                            return hub.handle_operator({"op": "status"})
                        finally:
                            hub.close()
                except RunLockHeld:
                    released.set()
                    return None

            outcomes.append(wait_until(try_start))

        def fsync(path):
            inside.set()
            if not released.wait(5):
                self.fail("hub did not attempt its lock while the installer was writing")
            actual(path)

        contender = threading.Thread(target=waiting_hub, daemon=True)
        contender.start()
        with patch.object(durable_write, "_fsync_dir", side_effect=fsync):
            self.assertIn("fresh install", drain(self.config))
        contender.join(5)
        self.assertEqual(len(outcomes), 1)
        self.assertIs(outcomes[0]["commands_enabled"], False)
        with probe(self.config.hub_run_lock):
            self.assertFalse(self.settings.commands_enabled())
        self.assertFalse(self.fence.exists())

    def test_unconfirmed_durable_write_refuses_even_after_rename(self):
        self.settings.set_commands_enabled(True)
        with patch.object(durable_write, "_fsync_dir", side_effect=OSError(errno.EIO, "test")):
            with self.assertRaisesRegex(DrainRefused, "durable write was not confirmed"):
                drain(self.config)
        self.assertFalse(self.settings.commands_enabled())
        self.assertIn("fresh install", drain(self.config))

    def test_no_answer_held_probe_stops(self):
        with probe(self.config.hub_run_lock), self.assertRaisesRegex(DrainRefused, "held but no desk hub answered"):
            drain(self.config)
        self.assertFalse(self.config.settings_file.exists())

    def test_offline_fence_must_be_valid_readable_and_empty(self):
        self.fence.write_text("{")
        with self.assertRaisesRegex(DrainRefused, "invalid or unreadable"):
            drain(self.config)
        self.fence.unlink()
        self.fence.mkdir()
        with self.assertRaisesRegex(DrainRefused, "invalid or unreadable"):
            drain(self.config)
        self.fence.rmdir()
        fence = CommandFence(self.fence)
        fence.reserve(ENTRY)
        with self.assertRaisesRegex(DrainRefused, "unresolved entries"):
            drain(self.config)
        self.assertFalse(self.config.settings_file.exists())
        fence.settle(ENTRY)
        self.settings.set_commands_enabled(True)
        self.assertIn("offline empty fence", drain(self.config))
        self.assertFalse(self.settings.commands_enabled())

    def test_pre_command_requires_absent_fence(self):
        first = self.answer({"ok": True})
        with probe(self.config.hub_run_lock):
            self.assertIn("pre-command install", drain(self.config))
        self.assertEqual(self.requests, [{"op": "status"}])
        first.close()
        self.fence.write_text("[]")
        self.answer({"ok": True}, {"ok": False})
        with probe(self.config.hub_run_lock), self.assertRaisesRegex(DrainRefused, "commands off was not confirmed"):
            drain(self.config)
        self.assertEqual(self.requests[-1], {"op": "commands", "enabled": False})

    @staticmethod
    def status(*, ops=None, state="valid", count=0, enabled=False):
        return {"ok": True, "commands_enabled": enabled, "command_ops": [] if ops is None else ops,
                "command_unsettled": {"state": state, "count": count}}

    def test_command_capable_waits_for_both_operations_and_ledger(self):
        self.answer(self.status(enabled=True), {"ok": True, "commands_enabled": False},
                    self.status(ops=[{}]), self.status(count=1), self.status())
        with probe(self.config.hub_run_lock):
            self.assertIn("command-capable install", drain(self.config, sleep=lambda _: None))
        self.assertEqual([r["op"] for r in self.requests], ["status", "commands", "status", "status", "status"])

    def test_stalled_ledger_reader_polls_instead_of_trusting_cached_empty(self):
        install_cert(self.config)
        hub = Hub(self.config, recheck_seconds=3600)
        self.addCleanup(hub.close)
        entered, release, polled = threading.Event(), threading.Event(), threading.Event()
        original = hub.command_fence.read

        def unreadable():
            entered.set()
            self.assertTrue(release.wait(4))
            return original()

        def poll(_):
            polled.set()
            self.fence.write_text("{")
            release.set()
            reader.join(4)

        with probe(self.config.hub_run_lock):
            hub.start()
            with patch.object(hub.command_fence, "read", side_effect=unreadable):
                reader = threading.Thread(target=hub.recheck_now, daemon=True)
                reader.start()
                try:
                    self.assertTrue(entered.wait(4))
                    self.assertEqual(_operator_status(self.config)["command_unsettled"],
                                     {"state": "check in progress", "count": None})
                    with self.assertRaisesRegex(DrainRefused, "unreadable"):
                        drain(self.config, sleep=poll)
                    self.assertTrue(polled.is_set())
                finally:
                    release.set()
                    reader.join(4)

    def test_upgrade_drains_real_hub_with_zero_prior_dispatches(self):
        install_cert(self.config)
        hub = Hub(self.config, recheck_seconds=3600)
        self.addCleanup(hub.close)
        self.assertFalse(self.fence.exists())
        with probe(self.config.hub_run_lock):
            with patch.object(durable_write, "_fsync_dir", wraps=durable_write._fsync_dir) as fsync:
                hub.start()
                fsync.assert_called_with(self.config.config_dir)
            self.assertEqual(self.fence.read_text(), "[]")
            self.assertIn("command-capable install", drain(self.config))
            self.assertFalse(self.settings.commands_enabled())

    def test_unfinished_ops_and_unresolved_entries_time_out(self):
        for status, reason in ((self.status(ops=[{}]), "unfinished command ops"),
                               (self.status(count=1), "unresolved command fence entries")):
            with self.subTest(reason=reason):
                server = self.answer(self.status(), self.status(), status)
                ticks = iter((0, 0, 0, 0, 1))
                try:
                    with self.assertRaisesRegex(DrainRefused, f"timed out: {reason}"):
                        drain(self.config, timeout=0.1, clock=lambda: next(ticks), sleep=lambda _: None)
                finally:
                    server.close()

    def test_drain_refuses_an_unreadable_or_missing_fence(self):
        for state in ("unreadable", "missing"):
            with self.subTest(state=state):
                server = self.answer(self.status(), self.status(), self.status(state=state))
                try:
                    with self.assertRaisesRegex(DrainRefused, "did not confirm a valid command fence"):
                        drain(self.config)
                finally:
                    server.close()

    def test_unanswered_status_after_off_is_not_drained(self):
        def disconnected(request):
            if request["op"] == "commands":
                os.unlink(self.config.operator_socket)
                return self.status()
            return self.status(enabled=True)

        server = OperatorServer(self.config.operator_socket, disconnected)
        server.start()
        self.addCleanup(server.close)
        with self.assertRaisesRegex(DrainRefused, "stopped answering during the drain"):
            drain(self.config)

    def test_new_hub_with_no_persisted_switch_starts_off(self):
        self.config.settings_file.write_text('{"voice_confirm_enabled":true}')
        hub = Hub(self.config)
        self.addCleanup(hub.close)
        hub.refresh_files()
        status = hub.handle_operator({"op": "status"})
        self.assertTrue(status["ok"])
        self.assertIs(status["commands_enabled"], False)

    def test_install_commands_enables_only_the_checked_hub_while_off(self):
        for mode, expected in (("failed", 1), ("replaced", 1), ("already on", 1), ("off", 0)):
            with self.subTest(mode=mode):
                self.settings.set_commands_enabled(False)
                hub = Hub(self.config)
                hub.refresh_files()
                self.addCleanup(hub.close)
                replacement = Hub(self.config)
                replacement.refresh_files()
                self.addCleanup(replacement.close)
                events = []

                def handle(request):
                    events.append(request)
                    if request["op"] == "commands" and mode == "replaced":
                        return replacement.handle_operator(request)
                    return hub.handle_operator(request)

                def check(config, *, install_check):
                    self.assertTrue(callable(install_check))
                    self.assertFalse(self.settings.commands_enabled())
                    if mode == "already on":
                        self.assertTrue(hub.handle_operator({"op": "commands", "enabled": True})["ok"])
                    return int(mode == "failed")

                server = OperatorServer(self.config.operator_socket, handle)
                server.start()
                try:
                    with (patch.object(install_cli.sys, "platform", "linux"),
                          patch("llm_switchboard.desk.qualify_cli.run_qualification", side_effect=check),
                          redirect_stderr(StringIO()) as err, patch("sys.stdout")):
                        self.assertEqual(install_cli.run_commands(None, self.config), expected)
                    sequence = [{"op": "status"}]
                    if mode != "failed":
                        sequence.append({"op": "commands", "enable_if_off_epoch": hub.epoch})
                    self.assertEqual(events, sequence)
                    if mode == "already on":
                        self.assertIn("not confirmed off", err.getvalue())
                    if mode == "replaced":
                        self.assertIn("hub changed", err.getvalue())
                    self.assertEqual(self.settings.commands_enabled(), mode in ("off", "already on"))
                finally:
                    server.close()

    def test_legacy_hub_rejects_guarded_enable_that_omits_boolean(self):
        self.answer({"ok": True, "epoch": "old", "commands_enabled": False},
                    {"ok": False, "error": "bad enabled"})
        with (patch.object(install_cli.sys, "platform", "linux"),
              patch("llm_switchboard.desk.qualify_cli.run_qualification", return_value=0),
              redirect_stderr(StringIO())):
            self.assertEqual(install_cli.run_commands(None, self.config), 1)
        self.assertEqual(self.requests[-1], {"op": "commands", "enable_if_off_epoch": "old"})

    def test_cli_failure_is_nonzero(self):
        self.fence.write_text("null")
        with patch.dict(os.environ, HOME=str(self.config.home), XDG_CONFIG_HOME=str(self.config.config_dir.parents[1])), \
                patch("sys.stderr"):
            self.assertEqual(cli.main(["desk", "install-drain"]), 1)
