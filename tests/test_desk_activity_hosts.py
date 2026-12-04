"""One-open host snapshot evidence follows monotonic changes, not mtimes."""

import json
import os
from unittest import TestCase, mock

from desk_fixtures import SESSION_A, SESSION_B, Clock, make_home
from test_desk_deep_json import DEEP, in_small_stack

from llm_switchboard.desk import activity_hosts as hosts
from llm_switchboard.desk.activity import Activity


class HostActivityTest(TestCase):
    def setUp(self):
        self.root = make_home(self)
        self.path = self.root / "mac.json"
        self.clock = Clock(0)
        self.reader = hosts.HostReader(self.root, self.clock)

    def save(self, seen, rows=None, **extra):
        if rows is None:
            rows = [self.row("idle")]
        self.path.write_text(json.dumps(dict(last_seen=seen, rows=rows, **extra)))

    def row(self, state, tool="claude", sid=SESSION_A):
        return dict(id=sid, state=state, tool=tool, title="not retained", cwd="/w")

    def read(self, host="mac"):
        return self.reader.read(host, {SESSION_A, SESSION_B})

    def test_states_and_a_full_depth_snapshot(self):
        self.save(1)
        self.assertEqual(self.read(), {})
        examples = [([self.row("busy")], Activity.WORKING), ([self.row("idle")], Activity.IDLE),
                    ([self.row("closed")], Activity.CLOSED), ([], Activity.UNKNOWN),
                    ([self.row("idle", "codex")], Activity.UNKNOWN), ([self.row([])], Activity.UNKNOWN),
                    ([self.row("busy"), self.row("idle")], Activity.UNKNOWN),
                    ([self.row("busy"), self.row("busy")], Activity.WORKING)]
        for i, (rows, wanted) in enumerate(examples, 2):
            self.save(i, rows, trash=[self.row("closed")], actions=[{"id": "1", "body": {"title": "t"},
                                                                   "result": {"session_id": SESSION_A}}])
            self.assertEqual(self.read(), {SESSION_A: (wanted, 20), SESSION_B: (Activity.UNKNOWN, 20)})

    def test_failed_read_forgets_baseline(self):
        for payload in (None, "{", " " * (8 * 1024 * 1024 + 1), DEEP, '[]',
                        *(json.dumps(dict(last_seen=x, rows=[])) for x in ("9", True, float("nan"), float("inf"))),
                        *(json.dumps(dict(last_seen=9, rows=x)) for x in ({}, [False]))):
            self.save(1)
            self.read()
            self.save(2)
            self.assertTrue(self.read())
            if payload is None:
                self.path.unlink()
            else:
                self.path.write_text(payload)
            self.assertEqual(in_small_stack(self.read), {})
            self.save(3)
            self.assertEqual(self.read(), {})
        self.assertEqual(self.read("../mac"), {})

    def test_contents_not_file_metadata_and_one_open_per_poll(self):
        self.save(1)
        self.read()
        self.save(2)
        stamp = self.path.stat()
        with mock.patch.object(hosts, 'loads_shallow', wraps=hosts.loads_shallow) as parse, \
             mock.patch('llm_switchboard.desk.bounded_read.os.open', wraps=os.open) as opens:
            self.assertEqual(self.read()[SESSION_A][0], Activity.IDLE)
            self.assertEqual(self.read()[SESSION_A][0], Activity.IDLE)
            newer = self.root / "tmp"
            newer.write_bytes(self.path.read_bytes().replace(b'"idle"', b'"busy"'))
            os.utime(newer, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            newer.replace(self.path)
            self.assertEqual(self.path.stat().st_size, stamp.st_size)
            self.assertEqual(self.path.stat().st_mtime_ns, stamp.st_mtime_ns)
            raw = self.path.read_bytes()
            self.assertEqual(self.read()[SESSION_A][0], Activity.WORKING)
        self.assertEqual(parse.call_count, 2)
        self.assertEqual([call.args[0] for call in opens.call_args_list], [self.path] * 3)
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, {self.path.name: raw})

    def test_deadline_from_observed_change_only(self):
        self.save(10**20)
        self.assertEqual(self.read(), {})
        self.save(-10**20)
        self.assertEqual(self.read()[SESSION_A], (Activity.IDLE, 20))
        for second in (10, 20, 30, 34):
            self.clock.now = second
            self.save(-10**20, [self.row("busy")])
            self.assertEqual(self.read()[SESSION_A], (Activity.WORKING, min(second + 20, 35)))
        self.clock.now = 35
        self.assertEqual(self.read(), {})

    def test_gap_and_unwatch_both_make_the_next_push_only_a_baseline(self):
        self.save(1)
        self.read()
        self.save(2)
        self.assertTrue(self.read())
        self.clock.advance(13)
        self.save(3)
        self.assertEqual(self.read(), {})
        self.clock.advance(5)
        self.assertEqual(self.read(), {})
        self.save(4)
        self.assertTrue(self.read())
        self.reader.retain(set())
        self.save(5)
        self.clock.advance(86400)
        self.assertEqual(self.read(), {})
        self.save(6)
        self.assertTrue(self.read())
