"""Activity poll publication, source isolation, and worker lifecycle."""

import json
import os
import subprocess
from unittest import TestCase, mock

from desk_fixtures import REPO, SESSION_A, SESSION_B, Clock, make_home, write_fake_process
from test_desk_state import StateCase

from llm_switchboard import paths
from llm_switchboard.desk import activity_hosts, activity_pi
from llm_switchboard.desk.activity import Activity, ActivityPoller, ActivitySources
from llm_switchboard.desk.hub import Hub
from llm_switchboard.tmux import Tmux


class PollerTest(TestCase):
    def setUp(self):
        home = make_home(self)
        self.sources = ActivitySources(home / "sessions", home / "proc", home / "hosts")
        self.clock = Clock(0)
        self.state = mock.Mock()
        self.poller = ActivityPoller(self.state, self.sources, self.clock)
        self.poller.scan_pi = mock.Mock(return_value={SESSION_A: Activity.WORKING, SESSION_B: Activity.UNKNOWN})
        self.poller.hosts.read = mock.Mock(return_value={SESSION_B: (Activity.IDLE, 15)})

    def test_only_watched_sources_and_only_positive_readings(self):
        for targets, expected in [([], []), ([("pi", SESSION_A), ("pi", SESSION_B)],
                                            [("pi", SESSION_A, Activity.WORKING, 20)]),
                                  ([("mac", SESSION_B)], [("mac", SESSION_B, Activity.IDLE, 15)])]:
            self.state.activity_targets.return_value = (12, targets)
            self.poller.scan_pi.reset_mock()
            self.poller.hosts.read.reset_mock()
            self.poller.poll_once()
            self.state.set_activity.assert_called_with(12, expected)
            self.assertEqual(self.poller.scan_pi.called, any(host == "pi" for host, _ in targets))
            self.assertEqual(self.poller.hosts.read.called, any(host == "mac" for host, _ in targets))

    def test_source_failure_is_isolated_and_transitions_are_rate_limited(self):
        self.state.activity_targets.return_value = (3, [("pi", SESSION_A), ("mac", SESSION_B)])
        with self.assertLogs('llm_switchboard.desk.activity', level='INFO') as logs:
            # The short outage in cooldown is silent. A second one lasts
            # past it and must be reported at the first eligible poll.
            polls = [(0, True, 1), (5, True, 1), (10, False, 2), (15, True, 2), (20, False, 2),
                     (600, True, 2), (609, True, 2), (610, True, 3), (615, True, 3), (620, False, 4)]
            for at, failure, reports in polls:
                self.clock.now = at
                self.poller.hosts.read.side_effect = OSError("private text") if failure else None
                self.poller.poll_once()
                batch = self.state.set_activity.call_args.args[1]
                self.assertEqual(batch[0], ("pi", SESSION_A, Activity.WORKING, at + 20))
                self.assertEqual(len(batch), 1 if failure else 2)
                self.assertEqual(len(logs.records), reports)
        self.assertEqual([record.getMessage() for record in logs.records],
                         ['desk activity mac failed: OSError', 'desk activity mac recovered'] * 2)

    def test_run_waits_and_stops_and_poll_does_not_raise(self):
        stop = mock.Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = (False, True)
        self.state.activity_targets.side_effect = RuntimeError
        with self.assertLogs('llm_switchboard.desk.activity', level='ERROR'):
            self.poller.run(stop)
        self.assertEqual(stop.wait.call_args_list, [mock.call(5)] * 2)


class WiredPollerTest(StateCase):
    def test_stall_cannot_publish_the_earlier_source_after_its_deadline(self):
        poller = ActivityPoller(self.state, ActivitySources(self.home, self.home, self.home), self.clock)
        self.state.set_enrollment({SESSION_A: "pi", SESSION_B: "mac"})
        poller.scan_pi = lambda *_args, **_kw: {SESSION_A: Activity.WORKING}

        def stall(_host, _wanted, *, now, failed):
            self.assertEqual(now, self.clock())
            self.clock.advance(60)
            return {SESSION_B: (Activity.IDLE, now + 70)}

        poller.hosts.read = stall
        poller.poll_once()
        self.assertEqual(self.target(self.state, SESSION_A)["activity"], "unknown")
        self.assertEqual(self.target(self.state, SESSION_B)["activity"], "idle")

    def test_default_wiring_opens_only_paths_under_patched_roots(self):
        sessions, proc, hosts = (self.home / p for p in ("sessions", "proc", "hosts"))
        sessions.mkdir()
        hosts.mkdir()
        write_fake_process(proc, 77, "22")
        (sessions / "77.json").write_text(json.dumps(dict(pid=77, sessionId=SESSION_A, procStart="22", status="busy")))
        mac = hosts / "mac.json"
        mac.write_text('{"last_seen":1,"rows":[]}')
        with mock.patch.object(paths, 'LIVE_REGISTRY_DIR', sessions), mock.patch.object(paths, 'HOSTS_DIR', hosts), \
             mock.patch('llm_switchboard.desk.activity.Path', return_value=proc):
            hub = Hub(self.config, now=self.clock, elapsed=self.clock,
                      tmux=Tmux(socket=f"desk-test-none-{os.getpid()}", timeout=5))
        hub.state.set_enrollment({SESSION_A: "pi", SESSION_B: "mac"})
        with mock.patch.object(activity_pi, 'read_bounded', wraps=activity_pi.read_bounded) as pi_open, \
             mock.patch.object(activity_hosts, 'read_bounded', wraps=activity_hosts.read_bounded) as mac_open, \
             mock.patch.object(activity_pi, 'read_process_entry', wraps=activity_pi.read_process_entry) as process:
            hub.activity.poll_once()
        self.assertEqual(pi_open.call_args_list, [mock.call(sessions / "77.json", activity_pi.MAX_SESSION_FILE_BYTES)])
        self.assertEqual(mac_open.call_args_list, [mock.call(mac, activity_hosts.MAX_HOST_FILE_BYTES)])
        self.assertEqual(process.call_args_list, [mock.call(proc, 77)])
        self.assertEqual(self.target(hub.state, SESSION_A)["activity"], "working")

    def test_read_losing_a_version_race_withdraws_unconfirmed_mac_evidence(self):
        self.state.set_enrollment({SESSION_A: "mac", SESSION_B: "pi"})
        remote = self.home / "mac.json"

        def save(seen, status="idle"):
            remote.write_text(json.dumps({"last_seen": seen, "rows": [
                {"id": SESSION_A, "tool": "claude", "state": status}]}))

        for case in ("failure", "stale", "changed"):
            with self.subTest(case=case):
                poller = ActivityPoller(self.state, ActivitySources(self.home, self.home, self.home), self.clock)
                save(1)
                poller.poll_once()
                save(2)
                poller.poll_once()
                self.assertEqual(self.target(self.state, SESSION_A)["activity"], "idle")
                if case == "failure":
                    remote.write_text("{")
                elif case == "stale":
                    self.clock.advance(13)  # The previous activity deadline has not passed.
                else:
                    save(3, "busy")
                read = poller.hosts.read

                def race(*args, **kwargs):
                    batch = read(*args, **kwargs)
                    self.state.set_labels({SESSION_B: (case, "/elsewhere")})
                    return batch

                with mock.patch.object(poller.hosts, 'read', side_effect=race):
                    poller.poll_once()
                self.assertEqual(self.target(self.state, SESSION_A)["activity"], "unknown")

    def test_page_vocabulary_matches_python(self):
        module = REPO / "llm_switchboard/desk/static/activity_view.js"
        out = subprocess.check_output(['node', '-e', 'console.log(JSON.stringify(Object.keys(require(process.argv[1]).WORDS)))',
                                       str(module)], text=True)
        self.assertSetEqual(set(json.loads(out)), {v.value for v in Activity})
