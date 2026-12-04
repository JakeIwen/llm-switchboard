"""Positive and incomplete evidence in an isolated registry and process tree."""

import json
import os
from unittest import TestCase, mock

from desk_fixtures import SESSION_A, SESSION_B, make_home, write_fake_process
from test_desk_deep_json import DEEP, in_small_stack

from llm_switchboard.desk import activity_pi as pi
from llm_switchboard.desk.activity import Activity


class PiActivityTest(TestCase):
    def setUp(self):
        home = make_home(self)
        self.sessions, self.proc = home / "sessions", home / "proc"
        self.sessions.mkdir()
        (self.proc / "self").mkdir(parents=True)

    def entry(self, pid, sid=SESSION_A, status="idle", *, start="20", actual="20", omit=()):
        path = self.sessions / f"{pid}.json"
        body = dict(pid=pid, sessionId=sid, status=status, procStart=start)
        path.write_text(json.dumps({k: v for k, v in body.items() if k not in omit}))
        write_fake_process(self.proc, pid, actual)
        return path

    def scan(self, *wanted):
        return pi.scan(self.sessions, self.proc, wanted)

    def test_status_vocabulary(self):
        for status, omitted, value in [("busy", (), Activity.WORKING), ("idle", (), Activity.IDLE),
                                       ("waiting", (), Activity.IDLE), ("future", (), Activity.UNKNOWN),
                                       ({}, (), Activity.UNKNOWN), (None, ("status",), Activity.UNKNOWN)]:
            with self.subTest(status=status):
                self.entry(1, status=status, omit=omitted)
                self.assertEqual(self.scan(SESSION_A, SESSION_B), {SESSION_A: value, SESSION_B: Activity.CLOSED})

    def test_dead_entry_is_not_opened_and_reused_pid_is_not_evidence(self):
        (self.sessions / "41.json").write_text(DEEP)
        self.entry(42, status="busy", start="21")
        with mock.patch.object(pi, "read_bounded", wraps=pi.read_bounded) as read:
            self.assertEqual(self.scan(SESSION_A)[SESSION_A], Activity.CLOSED)
        self.assertEqual([os.path.basename(call.args[0]) for call in read.call_args_list], ["42.json"])

    def test_start_identity_and_same_session_precedence(self):
        self.entry(2, status="busy")
        self.entry(3, SESSION_B)
        for start, actual, omit in [("20", "20", ("procStart",)), ({}, "20", ()),
                                    ("s", "20", ()), ("20", "s", ())]:
            self.entry(1, start=start, actual=actual, omit=omit)
            self.assertEqual(self.scan(SESSION_A, SESSION_B), {SESSION_A: Activity.UNKNOWN, SESSION_B: Activity.IDLE})
        self.entry(1, status="future")
        self.assertEqual(self.scan(SESSION_A)[SESSION_A], Activity.WORKING)
        self.entry(2)
        self.assertEqual(self.scan(SESSION_A)[SESSION_A], Activity.UNKNOWN)
        self.entry(1, status="waiting", start=20)
        self.assertEqual(self.scan(SESSION_A)[SESSION_A], Activity.IDLE)

    def test_unlistable_registry_does_not_show_even_busy(self):
        self.entry(1, status="busy")
        with mock.patch.object(pi.os, "scandir", side_effect=PermissionError):
            self.assertEqual(self.scan(SESSION_A, SESSION_B), dict.fromkeys((SESSION_A, SESSION_B), Activity.UNKNOWN))
        with mock.patch.object(pi, "read_process_entry", side_effect=RuntimeError):
            self.assertEqual(self.scan(SESSION_A)[SESSION_A], Activity.UNKNOWN)
        self.sessions = self.sessions / "missing"
        self.assertEqual(self.scan(SESSION_A)[SESSION_A], Activity.UNKNOWN)

    def test_single_unreadable_entry_vetoes_idle_and_closed_not_working(self):
        self.entry(2, status="busy")
        self.entry(3, SESSION_B)
        absent = "dddddddd-0000-4000-8000-000000000004"
        for bad in ["unverifiable", "unreadable", DEEP, " " * (64 * 1024 + 1), "[]", "{", '{"pid":99}',
                    *[json.dumps(dict(pid=1, sessionId=x)) for x in ("", [], "bad")]]:
            path = self.entry(1)
            if bad == "unverifiable":
                (self.proc / "1" / "stat").write_text("broken")
            elif bad == "unreadable":
                path.unlink()
                path.symlink_to("unreadable")
            else:
                path.write_text(bad)
            self.assertEqual(in_small_stack(lambda: self.scan(SESSION_A, SESSION_B, absent)),
                             {SESSION_A: Activity.WORKING, SESSION_B: Activity.UNKNOWN, absent: Activity.UNKNOWN})
            path.unlink()

    def test_entry_cap_never_reads_busy_outside_examined_prefix(self):
        for pid in range(1, 601):
            (self.sessions / f"{pid}.json").touch()
        busy = self.entry(601, status="busy")
        with os.scandir(self.sessions) as listing:
            entries = list(listing)
        ordered = sorted(entries, key=lambda e: e.name != busy.name)

        def listing_for(order):
            return mock.MagicMock(__enter__=lambda _: iter(order), __exit__=lambda *_: None)

        for order, expected in [(ordered, Activity.WORKING), (list(reversed(ordered)), Activity.UNKNOWN)]:
            with mock.patch.object(pi.os, "scandir", return_value=listing_for(order)), \
                 mock.patch.object(pi, "read_process_entry", wraps=pi.read_process_entry) as process:
                self.assertEqual(self.scan(SESSION_A, SESSION_B), {SESSION_A: expected, SESSION_B: Activity.UNKNOWN})
                self.assertEqual(process.call_count, 512)
