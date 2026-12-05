"""Real desk sockets/HTTP and production peer verifier; only credentials, tmux and proc inputs are fixtures."""

import dataclasses
import json
import socket
from types import SimpleNamespace
from unittest import mock

from desk_fixtures import Clock, HubCase, SESSION_A as A, SESSION_B as B, SESSION_C as C, enroll_file, wait_until
import test_desk_startup_ack as proc_fixture
from llm_switchboard.desk import peer
from llm_switchboard.desk.managed_marker import MAX_ENVIRONMENT_BYTES
from llm_switchboard.desk.managed_recovery import CANDIDATE_TTL, PER_LAUNCH_INTERVAL
from llm_switchboard.desk.protocol import MessageType as M, decode, encode, read_line
from llm_switchboard.paths import MANAGED_ENV_VAR
from llm_switchboard.tmux import Pane

PANE, PARENT, CHILD = 70, 80, 90


class ManagedAdmission(HubCase):
    write_process = proc_fixture.StartupCase.write_process

    def start_hub(self, **options):
        self.peer = SimpleNamespace(socket_peer_pid=lambda _: CHILD, PeerRefused=peer.PeerRefused,
                                    verify_peer=peer.verify_peer, corroborate_peer=peer.corroborate_peer,
                                    recheck_process=peer.recheck_process, recheck=peer.recheck)
        self.pane = Pane('@1', A, '%1', PANE, False, False)
        self.tmux = SimpleNamespace(panes=mock.Mock(return_value=[self.pane]))
        self.clock = Clock()
        return super().start_hub(tmux=self.tmux, elapsed=self.clock)

    def setUp(self):
        super().setUp()
        enroll_file(self.config, A)
        self.hub.refresh_files()
        self.config.claude_sessions_dir.mkdir(parents=True, exist_ok=True)
        self.exe = self.config.claude_versions_dir / '2.1.332'
        self.exe.parent.mkdir(parents=True, exist_ok=True)
        self.exe.touch()
        self.write_process(PANE, 1, '10', ('bash',), pgrp=PANE, tpgid=PARENT)
        self.write_parent()
        self.write_child()
        self.registry(B)

    def write_parent(self, pid=PARENT, *, root=A, exe=None, start='11', argv=None):
        self.write_process(pid, PANE, start, argv or ('claude', *self.config.launch_flags, '--resume', root),
                           pgrp=pid, tpgid=pid, environ={MANAGED_ENV_VAR: root}, exe=exe or self.exe)

    def write_child(self, parent=PARENT, *, argv=None, exe=None):
        self.write_process(CHILD, parent, '12', argv or self.config.channel_argv, pgrp=PARENT, tpgid=PARENT,
                           exe=exe or self.config.channel_argv[0])

    def registry(self, sid, *, pid=PARENT, start='11'):
        (self.config.claude_sessions_dir / f'{pid}.json').write_text(json.dumps({'sessionId': sid, 'pid': pid,
                                                                               'procStart': start}))

    def hello(self, sid=B, root=A):
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.settimeout(5)
        sock.connect(str(self.config.channel_socket))
        stream = sock.makefile('rb')
        self.addCleanup(stream.close)
        fields = {'session_id': sid}
        if root is not None:
            fields['launch_id'] = root
        sock.sendall(encode(M.HELLO if root is None else M.MANAGED_HELLO, **fields))
        return (*decode(read_line(stream)), sock, stream)

    def rows(self):
        status, _, result = self.call('GET', '/desk/api/sessions', token=self.token)
        self.assertEqual(status, 200, result)
        return result.get('recoveries', [])

    def test_explicit_second_enrollment_and_fresh_proof_then_no_pane_scan_per_event(self):
        self.registry(A)
        self.assertIs(self.hello(A, None)[0], M.WELCOME)  # legacy channel/ordinary launch
        self.registry(B)
        self.hub.recheck_now()
        self.assertIs(self.hello()[0], M.REFUSED)
        self.assertEqual(self.call('GET', '/desk/api/sessions')[0], 401)
        self.assertEqual(self.rows(), [{'session_id': B, 'launch_id': A}])
        self.assertEqual(self.hub.state.registrations(), [])
        pane_reads = self.tmux.panes.call_count
        self.clock.advance(PER_LAUNCH_INTERVAL)
        self.assertIs(self.hello()[0], M.REFUSED)
        self.assertEqual(self.tmux.panes.call_count, pane_reads)  # cheap retry, no repeat scan
        self.assertEqual(self.call('POST', '/desk/api/enroll', {'session_id': B}, token=self.token)[0], 200)
        self.assertEqual(self.rows(), [])
        self.tmux.panes.return_value = []
        self.assertIs(self.hello()[0], M.REFUSED)  # no admission on cached proof
        self.clock.advance(PER_LAUNCH_INTERVAL)
        self.tmux.panes.return_value = [self.pane]
        kind, welcome, sock, stream = self.hello()
        self.assertIs(kind, M.WELCOME, welcome)
        self.assertEqual(self.hub.state.registrations()[0].identity.launch_id, A)
        self.tmux.panes.side_effect = AssertionError('admitted recheck must not inspect tmux')
        self.hub.recheck_now()
        ticket = self.hub.ticket({'epoch': self.hub.epoch, 'session_id': B, 'generation': welcome['generation']}, self.token)
        result = self.hub.send({'ticket': ticket['ticket'], 'text': 'fresh marker'}, self.token)
        rid = result['request_id']
        self.assertEqual(decode(read_line(stream))[1]['request_id'], rid)
        sock.sendall(encode(M.REPLY, request_id=rid, text='receipt', spoken='receipt'))
        self.assertTrue(decode(read_line(stream))[1]['ok'])
        self.registry(C)
        self.hub.recheck_now()
        self.assertEqual(self.hub.state.registrations(), [])
        self.tmux.panes.side_effect = None
        self.clock.advance(PER_LAUNCH_INTERVAL)
        self.assertIs(self.hello(C)[0], M.REFUSED)
        self.assertEqual(self.rows(), [{'session_id': C, 'launch_id': A}])

    def test_stale_and_expired_candidates_never_authorize_or_appear_in_settings(self):
        self.assertIs(self.hello()[0], M.REFUSED)
        self.clock.advance(CANDIDATE_TTL - 1)
        self.assertTrue(self.rows())
        self.clock.advance(1)
        self.assertFalse(self.rows())
        self.assertIs(self.hello()[0], M.REFUSED)
        self.registry(B, start='99')
        self.assertFalse(self.rows())
        self.registry(B)
        self.clock.advance(PER_LAUNCH_INTERVAL)
        self.hello()
        self.config.remote_enrolled_file.write_text('{')
        self.assertFalse(self.rows())  # ordinary Pi owners remain published, but not proved exclusive
        enroll_file(self.config, A, B)
        self.hub.refresh_files()
        self.assertIs(self.hello()[0], M.REFUSED)

    def test_failed_global_proof_budget_never_consumes_ordinary_admission(self):
        from llm_switchboard.desk.managed_recovery import PROOFS_PER_WINDOW
        roots = [f'{i:08x}-0000-4000-8000-000000000001' for i in range(PROOFS_PER_WINDOW + 1)]
        enroll_file(self.config, *roots, A)
        self.hub.refresh_files()
        self.tmux.panes.return_value = []
        for root in roots:
            self.write_parent(root=root)
            self.assertIs(self.hello(root=root)[0], M.REFUSED)
        self.assertEqual(self.tmux.panes.call_count, PROOFS_PER_WINDOW)
        self.write_parent()
        self.registry(A)
        self.assertIs(self.hello(A, None)[0], M.WELCOME)

    def test_candidate_removed_when_renewal_cannot_reprove_the_pane(self):
        self.hello()
        self.assertTrue(self.rows())
        self.tmux.panes.return_value = []
        self.clock.advance(CANDIDATE_TTL / 2)
        self.assertIs(self.hello()[0], M.REFUSED)
        self.assertFalse(self.rows())

    def test_other_owner_of_either_id_is_not_a_candidate_or_registration(self):
        for sid in (A, B):
            self.config.remote_enrolled_file.write_text(json.dumps({'hosts': {'mac': {sid: {'since': 1}}}}))
            self.hub.refresh_files()
            self.assertIs(self.hello()[0], M.REFUSED)
            self.assertFalse(self.rows())
        self.tmux.panes.assert_not_called()

    def test_ordinary_and_successor_hello_cannot_assert_a_different_managed_parent(self):
        enroll_file(self.config, A, B)
        self.hub.refresh_files()
        self.assertIs(self.hello(root=None)[0], M.REFUSED)  # updated/old child respawned saying B
        self.assertIs(self.hello(root=C)[0], M.REFUSED)
        self.assertIs(self.hello(root=B)[0], M.REFUSED)
        self.tmux.panes.assert_not_called()
        # A foreground native A different from the channel's actual, corroborated parent.
        self.write_parent(81)
        self.registry(B, pid=81)
        self.write_child(81)
        self.assertIs(self.hello()[0], M.REFUSED)
        self.assertFalse(self.rows())

    def test_bounded_marker_read_distinguishes_absent_inherited_and_unverifiable(self):
        enroll_file(self.config, A, B)
        self.hub.refresh_files()
        self.write_parent(argv=('claude', *self.config.launch_flags, '--resume', B))
        path = self.config.proc_dir / str(PARENT) / 'environ'
        marker = f'{MANAGED_ENV_VAR}={A}\0'.encode()
        for data in (None, b'x=' + b'x' * MAX_ENVIRONMENT_BYTES + b'\0', marker * 2, b'bad\0', marker[:-1],
                     b'=x\0', f'{MANAGED_ENV_VAR}=x\0'.encode()):
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
            with self.subTest(data='absent file' if data is None else len(data)):
                self.assertIs(self.hello(root=None)[0], M.REFUSED)
        # The actual hand-started parent's chooser is B. Inheriting A's marker does not make it managed.
        for data in (marker, b'PATH=/bin\0'):
            path.write_bytes(data)
            kind, _, sock, stream = self.hello(root=None)
            self.assertIs(kind, M.WELCOME)
            self.assertIsNone(self.hub.state.registrations()[0].identity.launch_id)
            sock.shutdown(socket.SHUT_RDWR)
            wait_until(lambda: not self.hub.state.registrations())
        self.tmux.panes.assert_not_called()

    def test_session_registry_peer_flags_pane_and_binary_all_required_before_observation(self):
        def refused():
            self.clock.advance(PER_LAUNCH_INTERVAL)
            self.assertIs(self.hello()[0], M.REFUSED)
            self.assertFalse(self.rows())
        self.write_child(argv=('not-desk',))
        refused()
        self.write_child()
        self.registry(B, start='9')
        refused()
        self.registry(B)
        self.write_parent(argv=('claude', '--resume', A))
        refused()
        self.tmux.panes.assert_not_called()
        self.write_parent(exe=self.config.claude_versions_dir / '2.1.332 (deleted)')
        refused()
        self.write_parent()
        for panes in ([self.pane, dataclasses.replace(self.pane, window_id='@2')],
                      [dataclasses.replace(self.pane, pane_pid=900)], [dataclasses.replace(self.pane, in_mode=True)]):
            self.tmux.panes.return_value = panes
            refused()
        (self.config.claude_sessions_dir / f'{PARENT}.json').unlink()
        self.tmux.panes.return_value = [self.pane]
        refused()  # startup's missing-registry exception never applies here
