"""Command capability, notices and replay through the production channel socket."""

import dataclasses
import io
import json
import os
from pathlib import Path
import socket
import threading
import unittest
from unittest.mock import Mock, patch

import test_desk_terminal_commands as hub_fixture
from desk_fixtures import SESSION_A as A, SESSION_B as B, SESSION_C as C, desk_config, enroll_file, make_home, wait_until
from llm_switchboard.desk.command_fence import CommandFence
from llm_switchboard.desk.operator import OperatorOp
from desk_phase1 import phase1_root, run_phase1
from relay_fixture import DeskChannel
from test_desk_channel import HubConnection, wait_for
from test_desk_channel_commands import INSTANCES, OP, frame
from test_desk_startup_ack import StartupCase
from llm_switchboard.desk.channel import HubLink, LineReader, McpServer, StdoutWriter
from llm_switchboard.desk.private_socket import bind_private_socket
from llm_switchboard.desk.protocol import MessageType as M, decode
from llm_switchboard.paths import MANAGED_ENV_VAR


class CommandToolSurfaceTest(unittest.TestCase):
    def test_lists_and_dispatches_command_tools_only_on_linux(self):
        names = {'mod_hello', 'command_take', 'command_step', 'command_status', 'command_check',
                 'command_step_done', 'command_result'}
        for platform in ('linux', 'darwin'):
            with self.subTest(platform=platform):
                writer = Mock(spec=StdoutWriter)
                link = Mock(spec=HubLink)
                link.call_command.return_value = {'ok': False, 'reason': 'command not available'}
                server = McpServer(link, writer, platform=platform)
                server.handle_line(b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
                response = writer.send.call_args.args[0]
                self.assertEqual({t['name'] for t in response['result']['tools']},
                                 {'reply'} | (names if platform == 'linux' else set()))
                writer.send.reset_mock()
                server.handle_line(b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"command_result"}}')
                wait_for(lambda: writer.send.call_count, 'MCP tool reply')
                response = writer.send.call_args.args[0]
                if platform == 'linux':
                    body = json.loads(response['result']['content'][0]['text'])
                    self.assertEqual(body, link.call_command.return_value)
                else:
                    self.assertEqual(response['error']['code'], -32602)
                    link.call_command.assert_not_called()


class CommandReportSocketTest(hub_fixture.CommandCase):
    def test_completed_result_drains_durable_fence_after_unenrollment(self):
        parent, pane = hub_fixture.PARENT, hub_fixture.PANE
        argv = ('claude', *self.config.launch_flags, *self.config.mod_flags, '--resume', A)
        exe = self.config.claude_versions_dir / hub_fixture.VERSION
        self.write_process(parent, pane, hub_fixture.START, argv, pgrp=parent, tpgid=parent,
                           environ={MANAGED_ENV_VAR: A}, exe=exe)
        output = io.BytesIO()
        parent_os = self.enterContext(patch('llm_switchboard.desk.channel_parent.os', wraps=os))
        parent_os.getppid.return_value = parent
        with patch('sys.platform', 'linux'):
            channel = DeskChannel(self.config, A, StdoutWriter(output))
        self.addCleanup(channel.stop)
        keys = {role: channel.call_command('mod_hello', dict(role=role, instance=instance, version=1, running=''))['key']
                for role, instance in INSTANCES.items()}
        channel.start()
        wait_until(lambda: any(r.command_state == 'ready' for r in self.hub.state.registrations()))
        generation = self.target(A)['generation']
        job = self.pool.submit(self.post, hub_fixture.COMMAND, self.command_body())

        def tool(name, role='runner', **args):
            answer = channel.call_command(name, dict(key=keys[role], ticket=ticket, **args))
            self.assertTrue(answer['ok'], answer)
            return answer

        try:
            wait_until(lambda: job.done() or any(op['state'] == 'delivered' for op in self.operator()['command_ops']))
            if job.done():
                self.fail(f'command settled before the runner reported: {job.result()}')
            notice = output.getvalue()
            ticket = json.loads(notice)['params']['meta']['ticket']
            tool('command_take')
            tool('command_step', index=0, command='effort', args='low')
            checked = channel.call_command('command_check', dict(key=keys['guard'], command='effort', args='low'))
            self.assertEqual(checked['ticket'], ticket)
            tool('command_step_done', 'guard', index=0, outcome='finished', session_after=A)
            self.assertTrue(self.operator(OperatorOp.UNENROLL, session_id=A)['changed'])
            self.assertEqual(self.operator()['command_unsettled']['count'], 1)
            self.assertEqual(tool('command_result', outcome='done')['status'], 'ran')
            self.assertEqual(job.result(8)[1]['state'], 'ran')
            wait_until(lambda: tool('command_result', outcome='done')['receipt'] == 'ok-unknown')
        finally:
            if not job.done():
                self.clock_offset += 120  # Release the test's HTTP waiter on assertion failure.

        fence = CommandFence(self.hub.command_fence.path).read()
        self.assertTrue(fence.exists)
        self.assertEqual(fence.entries, ())
        status = self.operator()
        self.assertEqual(status['command_unsettled']['count'], 0)
        self.assertNotIn(A, status['enrolled'])
        self.assertEqual(self.hub.state.registrations(), [])
        self.assertEqual(self.post(hub_fixture.TICKET, {'epoch': self.hub.epoch, 'session_id': A,
                                                       'generation': generation})[0], 409)
        self.assertEqual(output.getvalue(), notice)


class NoticeOutput(io.BytesIO):
    broken = False

    def flush(self):
        if self.broken:
            raise BrokenPipeError('synthetic pipe failure')
        return super().flush()


class CommandSocketTest(unittest.TestCase):
    write_process = StartupCase.write_process

    def setUp(self):
        home = make_home(self)
        self.config = dataclasses.replace(desk_config(home), proc_dir=home / 'proc')
        self.config.claude_sessions_dir.mkdir(parents=True)
        self.pid = os.getppid()
        self.pane, self.channel_pid = self.pid + 200_000, self.pid + 200_001
        (self.config.proc_dir / 'self').mkdir(parents=True)
        self.exe = self.config.claude_versions_dir / '2.1.337'
        self.exe.parent.mkdir(parents=True)
        self.exe.touch()
        self.write_process(self.pane, 1, '100', ('bash',), pgrp=self.pane, tpgid=self.pid)
        self.write_process(self.channel_pid, self.pid, '102', self.config.channel_argv, pgrp=self.pid,
                           tpgid=self.pid, exe=self.config.channel_argv[0])
        self.write_parent()
        self.registry(A)
        self.listener = bind_private_socket(self.config.channel_socket)
        self.listener.settimeout(10)
        self.addCleanup(self.listener.close)
        self.output = NoticeOutput()
        self.keys = {}

    def write_parent(self, *, mods=True, exe=None):
        flags = self.config.launch_flags + (self.config.mod_flags if mods else ())
        self.write_process(self.pid, self.pane, '101', ('claude', '--resume', A, *flags), pgrp=self.pid,
                           tpgid=self.pid, environ={MANAGED_ENV_VAR: A}, exe=exe or self.exe)

    def registry(self, session, *, start='101'):
        entry = {'pid': self.pid, 'procStart': start, 'sessionId': session}
        (self.config.claude_sessions_dir / f'{self.pid}.json').write_text(json.dumps(entry))

    def boot(self, link_class=DeskChannel):
        with patch('sys.platform', 'linux'):
            self.link = link_class(self.config, A, StdoutWriter(self.output))
        self.addCleanup(self.link.stop)
        self.link.start()

    def accept(self):
        sock, _ = self.listener.accept()
        connection = HubConnection(sock)
        self.addCleanup(connection.close)
        return connection, LineReader(sock).read_line(5)

    def expect(self, conn, kind):
        actual, payload = conn.receive(timeout=5)
        self.assertIs(actual, kind, payload)
        return payload

    def welcome(self, conn, *, capability=True):
        conn.send(M.WELCOME, epoch='epoch', generation=1, **({'commands': 1} if capability else {}))
        if capability:
            return self.expect(conn, M.COMMAND_STATE)
        conn.send(M.PING)
        return self.expect(conn, M.PONG)

    def plugins(self):
        for role, instance in INSTANCES.items():
            answer = self.link.call_command('mod_hello', dict(role=role, instance=instance, version=1, running=''))
            self.keys[role] = answer['key']

    def tool(self, name, role='runner', **args):
        answer = self.link.call_command(name, {'key': self.keys[role], **args})
        self.assertTrue(answer['ok'], answer)
        return answer

    def last_notice(self):
        raw = self.output.getvalue().splitlines()[-1]
        return json.loads(raw)['params']

    def notice_and_step(self, conn, name, arg='', *, op_id=OP, after=A):
        conn.send(M.COMMAND, **frame(name, arg, op_id))
        self.assertEqual(self.expect(conn, M.COMMAND_DELIVERED)['op_id'], op_id)
        notice = self.last_notice()
        self.assertEqual(notice['content'], 'Desk notice for the desk command plugin; ignore it.')
        ticket = notice['meta']['ticket']
        self.assertEqual(notice['meta'], {'kind': 'command', 'ticket': ticket})
        self.assertEqual(self.expect(conn, M.COMMAND_STATE)['outstanding'], ticket)
        self.tool('command_take', ticket=ticket)
        self.tool('command_step', ticket=ticket, index=0, command=name, args=arg)
        self.assertEqual(self.tool('command_check', 'guard', command=name, args=arg)['ticket'], ticket)
        self.tool('command_step_done', 'guard', ticket=ticket, index=0, outcome='finished', session_after=after)
        return ticket

    def test_state_first_changes_local_fence_and_replay_until_either_ack(self):
        self.boot()
        conn, hello = self.accept()
        self.assertEqual(decode(hello)[0], M.HELLO)
        initial = self.welcome(conn)
        self.assertEqual((initial['state'], initial['claude_version']), ('unsafe', '2.1.337'))
        conn.send(M.EVENT, request_id='too early', content='not on stdout')
        self.assertEqual(self.expect(conn, M.UNDELIVERABLE)['reason'], 'command in progress')
        self.plugins()
        self.assertEqual(self.expect(conn, M.COMMAND_STATE)['state'], 'ready')
        ticket = self.notice_and_step(conn, 'compact', 'synthetic-arg')
        self.assertNotIn(b'synthetic-arg', self.output.getvalue())
        conn.send(M.COMMAND, **frame('clear', op_id='c' * 32))
        self.assertEqual(self.expect(conn, M.COMMAND_UNDELIVERABLE)['reason'], 'command in progress')
        conn.send(M.COMMAND_ACK, op_id='c' * 32, known=True)
        conn.send(M.EVENT, request_id='busy', content='not on stdout')
        self.assertEqual(self.expect(conn, M.UNDELIVERABLE)['reason'], 'command in progress')
        receipt = self.tool('command_result', ticket=ticket, outcome='done', texts={'0': 'synthetic-result'})
        self.assertEqual(self.expect(conn, M.COMMAND_STATE)['state'], 'ready')
        result = self.expect(conn, M.COMMAND_RESULT)
        self.assertNotIn(b'synthetic-result', self.output.getvalue())
        # The hub still responds to pings but withheld the result ACK, as it
        # does when durable fence removal fails. Storage recovery needs no
        # new MCP call or link failure; the same payload goes out again.
        conn.send(M.PING)
        self.expect(conn, M.PONG)
        self.assertEqual(self.expect(conn, M.COMMAND_RESULT), result)
        conn.close()
        second, _ = self.accept()
        self.assertEqual(self.welcome(second)['state'], 'ready')
        self.assertEqual(self.expect(second, M.COMMAND_RESULT), result)
        self.assertEqual(self.tool('command_result', ticket=ticket, outcome='done', texts={'0': 'synthetic-result'}), receipt)
        second.send(M.COMMAND_ACK, op_id=OP, known=False)
        second.send(M.EVENT, request_id='after', content='received')
        self.assertEqual(self.expect(second, M.DELIVERED)['request_id'], 'after')
        self.assertEqual(self.tool('command_result', ticket=ticket, outcome='done')['receipt'], 'ok-unknown')

    def test_no_mods_prompt_still_works_and_unrecognized_exe_is_not_qualified(self):
        self.write_parent(mods=False, exe=Path('/other/claude/versions/2.1.337'))
        self.boot()
        self.plugins()
        conn, _ = self.accept()
        state = self.welcome(conn)
        self.assertEqual((state['state'], state['claude_version']), ('unavailable', ''))
        conn.send(M.COMMAND, **frame('clear'))
        self.assertEqual(self.expect(conn, M.COMMAND_UNDELIVERABLE)['reason'], 'command not available')
        conn.send(M.EVENT, request_id='legacy', content='received')
        self.assertEqual(self.expect(conn, M.DELIVERED)['request_id'], 'legacy')

    def test_non_delivery_replays_until_ack_without_writing_notice(self):
        self.boot()
        conn, _ = self.accept()
        self.welcome(conn)
        conn.send(M.COMMAND, **frame('effort', 'low'))  # plugins still unavailable
        refused = self.expect(conn, M.COMMAND_UNDELIVERABLE)
        self.assertEqual(refused['op_id'], OP)
        self.assertEqual(self.expect(conn, M.COMMAND_UNDELIVERABLE), refused)
        conn.send(M.COMMAND_ACK, op_id=OP, known=True)
        conn.send(M.PING)
        self.expect(conn, M.PONG)
        conn.close()
        second, _ = self.accept()
        self.welcome(second, capability=True)
        second.send(M.PING)
        self.expect(second, M.PONG)
        self.assertEqual(self.output.getvalue(), b'')

    def test_same_session_unenrolled_replays_non_delivery_without_registration(self):
        self.write_parent(mods=False)
        self.boot()
        first, _ = self.accept()
        self.welcome(first)
        first.send(M.COMMAND, **frame('effort', 'low'))
        refused = self.expect(first, M.COMMAND_UNDELIVERABLE)
        self.assertEqual(refused['reason'], 'command not available')
        first.close()  # Lost before the hub could acknowledge settlement.
        for attempt in range(2):
            report, raw = self.accept()
            kind, evidence = decode(raw)
            self.assertIs(kind, M.COMMAND_REPORT)
            self.assertEqual(evidence['undeliverable'], {'op_id': OP, 'reason': refused['reason']})
            if attempt:
                report.send(M.COMMAND_ACK, op_id=OP, known=True)
            else:
                report.close()  # No ack until the durable removal succeeds.
            normal, raw = self.accept()
            self.assertIs(decode(raw)[0], M.HELLO)
            normal.send(M.REFUSED, reason='not enrolled')
        _, raw = self.accept()
        self.assertIs(decode(raw)[0], M.HELLO)  # The acknowledged report is no longer retained.
        self.assertEqual(self.output.getvalue(), b'')

    def test_session_changed_non_delivery_uses_report_only_socket_until_ack(self):
        self.boot()
        self.plugins()
        first, _ = self.accept()
        self.welcome(first)
        self.registry(B)
        first.send(M.COMMAND, **frame('effort', 'low'))
        refused = self.expect(first, M.COMMAND_UNDELIVERABLE)
        self.assertEqual(refused['reason'], 'session changed')
        report, raw = self.accept()
        kind, evidence = decode(raw)
        self.assertIs(kind, M.COMMAND_REPORT)
        self.assertEqual(evidence['undeliverable'], {'op_id': OP, 'reason': 'session changed'})
        report.close()  # A failed durable removal produces no ACK.
        normal, raw = self.accept()
        self.assertIs(decode(raw)[0], M.MANAGED_HELLO)
        normal.send(M.REFUSED, reason='current session needs Pi enrollment')
        retry, raw = self.accept()
        self.assertEqual(decode(raw), (kind, evidence))
        retry.send(M.COMMAND_ACK, op_id=OP, known=True)
        _, raw = self.accept()
        self.assertIs(decode(raw)[0], M.MANAGED_HELLO)
        self.assertEqual(self.output.getvalue(), b'')

    def test_stdout_write_error_is_unsafe_not_undeliverable_and_stays_fenced_after_reconnect(self):
        self.boot()
        conn, _ = self.accept()
        self.plugins()
        self.assertEqual(self.welcome(conn)['state'], 'ready')
        self.output.broken = True
        with patch('sys.stderr', new_callable=io.StringIO) as stderr:
            conn.send(M.COMMAND, **frame('rename', 'SyntheticSecretTitle'))
            state = self.expect(conn, M.COMMAND_STATE)
            self.assertEqual((state['state'], state['outstanding']), ('unsafe', self.last_notice()['meta']['ticket']))
            conn.send(M.EVENT, request_id='busy', content='not on stdout')
            self.assertEqual(self.expect(conn, M.UNDELIVERABLE)['reason'], 'command in progress')
            self.assertNotIn('SyntheticSecretTitle', stderr.getvalue())
        conn.close()
        second, _ = self.accept()
        self.assertEqual(self.welcome(second)['state'], 'unsafe')
        second.send(M.COMMAND, **frame('clear', op_id='c' * 32))
        self.assertEqual(self.expect(second, M.COMMAND_UNDELIVERABLE)['reason'], 'command in progress')

    def test_result_can_land_locally_before_delivery_frame_and_disconnect_does_not_lose_it(self):
        before_delivered = threading.Event()
        disconnect = threading.Event()

        class HeldDelivery(DeskChannel):
            def _send(self, sock, kind, **fields):
                if kind is M.COMMAND_DELIVERED:
                    before_delivered.set()
                    if not disconnect.wait(5):
                        raise AssertionError('test did not release delivery frame')
                    raise BrokenPipeError('test dropped delivery frame')
                super()._send(sock, kind, **fields)

        self.boot(HeldDelivery)
        self.addCleanup(disconnect.set)
        self.plugins()
        conn, _ = self.accept()
        self.assertEqual(self.welcome(conn)['state'], 'ready')
        conn.send(M.COMMAND, **frame('effort', 'low'))
        self.assertTrue(before_delivered.wait(5))
        # The stdout notice is visible, but command_delivered hasn't reached the hub.
        ticket = self.last_notice()['meta']['ticket']
        self.tool('command_take', ticket=ticket)
        self.tool('command_result', ticket=ticket, outcome='declined', reason='Claude was working')
        disconnect.set()
        second, _ = self.accept()
        self.assertEqual(self.welcome(second)['state'], 'ready')
        result = self.expect(second, M.COMMAND_RESULT)
        self.assertEqual((result['op_id'], result['proof']), (OP, 'not_declared'))

    def test_clear_restart_during_fence_then_result_only_report_and_retirement(self):
        self.boot()
        self.plugins()
        first, _ = self.accept()
        self.welcome(first)
        ticket = self.notice_and_step(first, 'clear', after=B)
        receipt = self.tool('command_result', ticket=ticket, outcome='done')
        first.close()
        self.registry(C)  # wrong transition must not settle
        second, raw = self.accept()
        self.assertEqual(decode(raw)[1]['session_id'], C)
        state = self.welcome(second)
        self.assertEqual((state['state'], state['outstanding']), ('busy', ticket))
        self.assertEqual(self.tool('command_result', ticket=ticket, outcome='done'), receipt)
        self.registry(B, start='999')  # mismatched file process cannot settle
        second.send(M.PING)
        self.expect(second, M.PONG)
        second.close()
        self.registry(B)
        report, raw = self.accept()
        kind, payload = decode(raw)
        self.assertIs(kind, M.COMMAND_REPORT)
        self.assertEqual((payload['parent_pid'], payload['parent_start']), (self.pid, '101'))
        result = payload['result']
        self.assertEqual((result['op_id'], result['outcome'], result['transition'], result['session_after']),
                         (OP, 'ran', 'observed', B))
        report.send(M.COMMAND_ACK, op_id=OP, known=False)
        normal, raw = self.accept()
        self.assertEqual(decode(raw)[0], M.MANAGED_HELLO)
        normal.send(M.REFUSED, reason='current session needs Pi enrollment')
        self.assertEqual(self.tool('command_result', ticket=ticket, outcome='done')['receipt'], 'ok-unknown')

    def test_previous_commit_admits_both_real_hellos_and_drops_result_only_frame(self):
        with patch('desk_phase1.PHASE1_COMMIT', 'e4d4f7a'):
            root = phase1_root(self)
        enroll_file(self.config, A, B)
        self.boot()
        self.plugins()
        first, raw_a = self.accept()
        self.welcome(first)
        ticket = self.notice_and_step(first, 'clear', after=B)
        receipt = self.tool('command_result', ticket=ticket, outcome='done')
        # Pass actual emitted bytes through e4d4f7a's _admit (in a child).
        self.assert_old_admit(root, raw_a, welcome=True)
        first.close()
        self.registry(B)
        report, raw_report = self.accept()
        self.assertEqual(decode(raw_report)[0], M.COMMAND_REPORT)
        self.assert_old_admit(root, raw_report, welcome=False)
        report.close()  # the pre-command hub closed an unknown type
        normal, raw_b = self.accept()
        self.assertEqual(decode(raw_b)[0], M.MANAGED_HELLO)
        self.assert_old_admit(root, raw_b, welcome=True)
        self.welcome(normal, capability=False)  # PONG, with neither state nor the still-pending result
        self.assertEqual(self.tool('command_result', ticket=ticket, outcome='done'), receipt)
        normal.close()
        new, raw = self.accept()
        self.assertEqual(raw, raw_b)  # last legacy welcome no longer allows result-only
        self.welcome(new)
        self.assertEqual(self.expect(new, M.COMMAND_RESULT)['session_after'], B)

    def assert_old_admit(self, root, raw, *, welcome):
        old = run_phase1(root, _OLD_ADMIT, str(self.config.home), str(self.config.repo), str(self.pid),
                         str(self.pane), str(self.channel_pid), A, raw.decode(), check=True)
        self.assertEqual(old.stdout.strip(), 'welcome:legacy' if welcome else 'closed', old.stderr)


# Unchanged e4d4f7a hub + peer + managed-pane code. Only SO_PEERCRED and the
# pane list use fixture inputs, where Darwin has no Linux credentials/tmux tree.
_OLD_ADMIT = '''
import dataclasses, socket
from pathlib import Path
from types import SimpleNamespace
from llm_switchboard.desk import peer
from llm_switchboard.desk.config import DeskConfig
from llm_switchboard.desk.hub import Hub
from llm_switchboard.desk.protocol import decode, read_line
from llm_switchboard.tmux import Pane
home, checkout, parent, pane, child, launch_id, raw = sys.argv[1:]
config = dataclasses.replace(DeskConfig.from_env(home=Path(home), environ={}, repo=Path(checkout)), proc_dir=Path(home) / 'proc')
verifier = SimpleNamespace(**{name: getattr(peer, name) for name in (
    'PeerRefused', 'verify_peer', 'corroborate_peer', 'recheck_process')}, socket_peer_pid=lambda _: int(child))
hub = Hub(config, peer=verifier, tmux=SimpleNamespace(panes=lambda: [Pane('@1', launch_id, '%1', int(pane), False, False)]))
hub.refresh_files()
server, client = socket.socketpair()
client.settimeout(3)
with server, client, server.makefile('rb') as incoming, client.makefile('rb') as outgoing:
    client.sendall(raw.encode() + b'\\n')
    registration = hub._admit(1, server, incoming)
    if registration is None:
        server.shutdown(socket.SHUT_WR)
        assert read_line(outgoing) == b''
        assert hub.state.registrations() == []
        print('closed')
    else:
        kind, welcome = decode(read_line(outgoing))
        assert kind.value == 'welcome' and 'commands' not in welcome
        print('welcome:legacy')
'''
