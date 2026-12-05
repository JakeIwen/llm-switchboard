"""The real channel changes the hello, never the destination of an existing socket."""

import dataclasses
import io
import json
import os
import socket
import unittest
from unittest import mock

from desk_fixtures import SESSION_A as A, SESSION_B as B, SESSION_C as C, desk_config, make_home, write_fake_process
from desk_phase1 import phase1_root, run_phase1
from relay_fixture import DeskChannel
from llm_switchboard.desk.channel import StdoutWriter
from llm_switchboard.desk.channel_parent import ChannelParent
from llm_switchboard.desk.private_socket import bind_private_socket
from llm_switchboard.desk.protocol import MessageType as M, decode, encode, read_line


class ManagedChannelTest(unittest.TestCase):
    def setUp(self):
        self.home = make_home(self)
        self.config = dataclasses.replace(desk_config(self.home), proc_dir=self.home / 'proc')
        self.pid = os.getppid()
        self.config.claude_sessions_dir.mkdir(parents=True)
        self.entry = self.config.claude_sessions_dir / f'{self.pid}.json'
        write_fake_process(self.config.proc_dir, self.pid, '123')
        self.registry(A)

    def registry(self, sid, start='123'):
        self.entry.write_text(json.dumps({'pid': self.pid, 'procStart': start, 'sessionId': sid}))

    def start(self, platform):
        self.listener = bind_private_socket(self.config.channel_socket)
        self.addCleanup(self.listener.close)
        self.listener.settimeout(10)
        self.output = io.BytesIO()
        with mock.patch('sys.platform', platform):
            link = DeskChannel(self.config, A, StdoutWriter(self.output))
        self.addCleanup(link.stop)
        link.start()

    def next_attempt(self):
        sock, _ = self.listener.accept()
        self.addCleanup(sock.close)
        sock.settimeout(10)
        stream = sock.makefile('rb')
        self.addCleanup(stream.close)
        raw = read_line(stream)
        return sock, stream, raw

    def test_linux_changes_hello_not_an_open_socket_and_legacy_decoder_fails_closed(self):
        self.start('linux')
        first, stream, raw = self.next_attempt()
        self.assertEqual(raw, encode(M.HELLO, session_id=A))
        first.sendall(encode(M.WELCOME, epoch='e', generation=1))
        self.registry(B)
        first.sendall(encode(M.EVENT, request_id='1', content='must not cross'))
        self.assertIs(decode(read_line(stream))[0], M.UNDELIVERABLE)
        self.assertEqual(read_line(stream), b'')
        self.assertEqual(self.output.getvalue(), b'')
        second, _, changed = self.next_attempt()
        self.assertEqual(decode(changed), (M.MANAGED_HELLO, {'v': 1, 'type': 'managed_hello', 'session_id': B, 'launch_id': A}))
        # The unmodified old hub's actual decoder never interprets this as an ordinary B.
        code = '''from llm_switchboard.desk.protocol import decode, FrameError
try: decode(sys.argv[1].encode())
except FrameError as exc: print(str(exc))
'''
        older = run_phase1(phase1_root(self), code, changed.decode(), check=True)
        self.assertEqual(older.stdout.strip(), 'unknown type')
        second.sendall(encode(M.REFUSED, reason='not yet enrolled'))
        third, stream, raw = self.next_attempt()
        self.assertEqual(raw, changed)  # no fallback to ordinary B after refusal
        third.sendall(encode(M.WELCOME, epoch='e', generation=2))
        third.sendall(encode(M.EVENT, request_id='2', content='new B only'))
        self.assertIs(decode(read_line(stream))[0], M.DELIVERED)
        self.registry(C)
        third.sendall(encode(M.EVENT, request_id='3', content='must not cross'))
        self.assertIs(decode(read_line(stream))[0], M.UNDELIVERABLE)
        self.assertEqual(json.loads(self.output.getvalue())['params'], {'content': 'new B only', 'meta': {'request_id': '2'}})

    def test_mac_always_uses_original_hello(self):
        self.registry(B)
        self.start('darwin')
        sock, stream, raw = self.next_attempt()
        self.assertEqual(raw, encode(M.HELLO, session_id=A))
        sock.sendall(encode(M.WELCOME, epoch='e', generation=1))
        sock.sendall(encode(M.EVENT, request_id='1', content='wrong'))
        self.assertIs(decode(read_line(stream))[0], M.UNDELIVERABLE)
        self.assertEqual(self.output.getvalue(), b'')

    def test_unverified_parent_or_start_cannot_propose_successor(self):
        with mock.patch('sys.platform', 'linux'):
            parent = ChannelParent(self.config, A)
        self.registry(B, '444')
        self.assertIsNone(parent.propose())
        self.registry(B)
        with mock.patch('os.getppid', return_value=self.pid + 100):
            self.assertIsNone(parent.propose())
        write_fake_process(self.config.proc_dir, self.pid, '555')
        self.assertIsNone(parent.propose())
