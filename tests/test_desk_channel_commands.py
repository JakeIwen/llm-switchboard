"""The production command state and tools, driven without Claude or a wall-clock sleep."""

import threading
import unittest

from desk_fixtures import Clock, SESSION_A as A, SESSION_B as B, SESSION_C as C
from llm_switchboard.desk.channel_commands import ChannelCommands
from llm_switchboard.desk.command_protocol import validate_command_result

OP, TICKET = 'a' * 32, 'b' * 32
INSTANCES = {'runner': '1' * 32, 'guard': '2' * 32}


def frame(name, arg='', op_id=OP, *, session=A, model_switch='terminal'):
    return dict(op_id=op_id, name=name, arg=arg, expected_session=session, model_switch=model_switch)


class CommandToolsTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(50)
        self.commands = ChannelCommands(mods=True, claude_version='2.1.337', monotonic=self.clock, wall=self.clock)
        self.keys = {}
        self.ready()

    def hello(self, role, *, instance=None, running='', version=1):
        return self.commands.call('mod_hello', dict(role=role, version=version,
                                                   instance=instance or INSTANCES[role], running=running))

    def ready(self):
        for role in INSTANCES:
            self.keys[role] = self.hello(role)['key']

    def tool(self, name, *, role='runner', **args):
        return self.commands.call(name, {**{'key': self.keys[role]}, **args})

    def notice(self, name, arg='', *, op_id=OP, ticket=TICKET, write=lambda: True, model_switch='terminal'):
        return self.commands.notice(frame(name, arg, op_id, model_switch=model_switch), ticket, write)

    def take(self, ticket=TICKET):
        return self.tool('command_take', ticket=ticket)

    def declare(self, name, arg='', index=0, ticket=TICKET):
        return self.tool('command_step', ticket=ticket, index=index, command=name, args=arg)

    def check(self, name, arg=''):
        return self.tool('command_check', role='guard', command=name, args=arg)

    def finish(self, outcome='finished', index=0, ticket=TICKET, **optional):
        return self.tool('command_step_done', role='guard', ticket=ticket, index=index, outcome=outcome, **optional)

    def report(self, outcome='done', ticket=TICKET, **optional):
        return self.tool('command_result', ticket=ticket, outcome=outcome, **optional)

    def state(self, session=None):
        return self.commands.snapshot(session)[0]

    def results(self, session=None):
        return [r.payload for r in self.commands.snapshot(session)[1]]

    def test_roles_version_and_accidental_calls(self):
        self.assertFalse(self.hello('guard', version=True)['ok'])
        self.assertFalse(self.hello('runner', version=2)['ok'])
        self.assertEqual(self.hello('runner', instance='4' * 32), {'ok': False, 'reason': 'instance busy'})
        self.assertEqual(self.notice('compact', 'synthetic argument'), (True, None))
        self.assertFalse(self.commands.call('command_take', {'ticket': TICKET})['ok'])
        self.assertFalse(self.tool('command_take', role='guard', ticket=TICKET)['ok'])
        self.assertFalse(self.tool('command_result', role='guard', ticket=TICKET, outcome='declined')['ok'])
        self.assertEqual(self.take(), {'ok': True, 'name': 'compact', 'arg': 'synthetic argument', 'expected_session': A})
        self.assertEqual(self.take()['reason'], 'already taken')
        self.assertEqual(self.hello('runner')['key'], self.keys['runner'])

    def test_take_deadline_uses_monotonic_time_and_idle_hellos_do_not_cancel(self):
        self.notice('clear')
        self.clock.advance(4.999)
        self.ready()
        self.assertEqual(self.state()['outstanding'], TICKET)
        self.assertTrue(self.take()['ok'])
        self.clock.advance(.001)
        self.assertFalse(self.results())
        self.assertEqual(self.state()['state'], 'busy')
        self.assertTrue(self.report('declined', reason='Claude was working')['ok'])
        [result] = self.results()
        self.assertEqual(result['proof'], 'not_declared')
        self.assertNotIn('not_taken', result)
        self.assertFalse(self.declare('clear')['ok'])
        self.assertEqual(self.notice('clear', op_id='c' * 32, ticket='d' * 32), (True, None))
        self.clock.advance(5)
        # The take and expiry at the boundary serialize against one record.
        self.assertEqual(self.take('d' * 32)['reason'], 'cancelled')
        self.assertEqual(self.results()[-1]['reason'], 'not picked up')
        self.assertTrue(self.results()[-1]['not_taken'])

    def test_take_and_decline_racing_share_one_decision(self):
        self.notice('clear')
        gate = threading.Barrier(2, timeout=3)
        answers = []

        def take():
            gate.wait()
            answers.append(self.take())

        thread = threading.Thread(target=take, daemon=True)
        thread.start()
        gate.wait()
        self.assertTrue(self.report('declined', reason='Claude was working')['ok'])
        thread.join(3)
        self.assertFalse(thread.is_alive())
        [result] = self.results()
        self.assertEqual(result['outcome'], 'declined')
        self.assertEqual(result.get('proof'), 'not_declared' if answers[0]['ok'] else None)
        self.assertEqual(result.get('not_taken', False), not answers[0]['ok'])
        self.assertFalse(self.declare('clear')['ok'])

    def test_m_step_fit_check_once_and_order(self):
        self.notice('m', 'hM', model_switch='allowed')
        self.take()
        self.assertFalse(self.declare('model', 'bad name')['ok'])
        self.assertFalse(self.declare('effort', 'max', 1)['ok'])
        self.assertEqual(self.declare('model', 'haiku'), {'ok': True, 'previous_status': None})
        self.assertFalse(self.declare('effort', 'max', 1)['ok'])
        status = self.tool('command_status', ticket=TICKET)
        self.assertEqual(status, {'ok': True, 'steps': [{'index': 0, 'command': 'model', 'args': 'haiku',
                         'status': 'declared', 'declared_at_ms': 50000}], 'fence': 'busy',
                         'guard_heartbeat_age_ms': 0, 'safe': True})
        self.assertFalse(self.check('model', 'other')['ok'])
        self.assertEqual(self.check('model', 'haiku'), {'ok': True, 'ticket': TICKET, 'index': 0,
                         'expected_session': A, 'declared_at_ms': 50000, 'model_switch': 'allowed'})
        self.assertFalse(self.check('model', 'haiku')['ok'])
        self.assertFalse(self.tool('command_status', ticket=TICKET)['safe'])
        self.assertEqual(self.finish()['status'], 'finished')
        self.assertFalse(self.declare('effort', 'medium', 1)['ok'])
        self.assertEqual(self.declare('effort', 'max', 1)['previous_status'], 'finished')
        self.assertTrue(self.check('effort', 'max')['ok'])
        self.finish('declined', 1, reason='Claude was working')
        self.report('declined')
        [result] = self.results()
        self.assertEqual(result['outcome'], 'partial')
        self.assertEqual([s['status'] for s in result['steps']], ['finished', 'declined'])
        self.assertNotIn('proof', result)

    def test_model_only_m_cannot_declare_effort_and_resolver_failure_does_not_invent_model(self):
        self.notice('m', 'h')
        self.take()
        self.declare('model', 'haiku')
        self.check('model', 'haiku')
        self.finish()
        self.assertFalse(self.declare('effort', 'low', 1)['ok'])
        self.assertTrue(self.report()['ok'])
        self.commands.acknowledge(OP)
        self.notice('m', 'qM')
        self.take()
        result = self.report('declined', reason="can't resolve qM", diagnostic='x' * 250 + '\nother line')
        self.assertTrue(result['ok'])
        [payload] = self.results()
        self.assertTrue(validate_command_result(payload))
        self.assertEqual(payload['steps'], [{'command': 'effort', 'args': 'max', 'status': 'did not run'}])
        self.assertEqual(payload['diagnostic'], 'x' * 200)
        self.assertEqual(payload['proof'], 'not_declared')

    def test_lost_responses_conflicts_ack_retirement_and_two_op_bound(self):
        self.notice('compact', 'instruction')
        self.take()
        self.declare('compact', 'instruction')
        self.check('compact', 'instruction')
        guard = self.finish(session_after=A)
        self.assertEqual(self.finish(session_after=A), guard)
        self.assertEqual(self.finish(session_after=B)['reason'], 'conflict')
        runner = self.report(texts={'0': 'α' * 600})
        self.assertTrue(runner['ok'])
        self.assertEqual(self.report(texts={'0': 'α' * 600}), runner)
        self.assertEqual(self.finish(session_after=A), guard)
        self.assertEqual(self.report(texts={'0': 'different'})['reason'], 'conflict')
        self.assertEqual(self.results()[0]['steps'][0]['text'], 'α' * 512)
        self.assertEqual(self.notice('effort', 'low', op_id='c' * 32, ticket='d' * 32), (True, None))
        self.report('declined', ticket='d' * 32, reason='Claude was working')
        self.assertEqual(self.notice('clear', op_id='e' * 32, ticket='f' * 32), (False, 'command not available'))
        self.assertEqual(len(self.results()), 2)
        self.commands.acknowledge(OP)
        self.assertEqual(self.report(), {'ok': True, 'receipt': 'ok-unknown'})
        self.assertEqual(self.finish(), {'ok': True, 'receipt': 'ok-unknown'})
        self.assertEqual(self.notice('clear', op_id='e' * 32, ticket='f' * 32), (True, None))
        self.assertFalse(self.declare('clear')['ok'])  # retired ticket cannot advance the new op

    def test_guard_decline_voids_ticket_and_unfinished_guard_keeps_it(self):
        self.notice('clear')
        self.take()
        self.declare('clear')
        for check_first in (False, True):
            if check_first:
                self.check('clear')
            self.assertEqual(self.report('declined', reason='Claude was working')['reason'], 'command in progress')
            self.assertEqual(self.state()['state'], 'busy')
            self.assertFalse(self.results())
        self.finish('declined', reason='Claude was working')
        self.assertTrue(self.report('declined')['ok'])
        self.assertEqual(self.results()[0]['proof'], 'guard_declined')
        self.assertFalse(self.commands.event_refused())
        self.assertFalse(self.declare('clear')['ok'])

    def test_plugin_loss_or_replacement_is_latched_before_and_after_check(self):
        for schedule, checked in ((kind, checked) for kind in ('stale', 'guard', 'runner') for checked in (False, True)):
            with self.subTest(schedule=schedule, checked=checked):
                self.setUp()
                self.notice('effort', 'low')
                if checked:
                    self.take()
                    self.declare('effort', 'low')
                    self.check('effort', 'low')
                if schedule == 'stale':
                    # Reserve with a still-fresh, already-aged guard, so loss
                    # precedes the take timeout even before any step exists.
                    self.commands = ChannelCommands(mods=True, monotonic=self.clock, wall=self.clock)
                    self.ready()
                    self.clock.advance(2)
                    self.notice('effort', 'low')
                    if checked:
                        self.take()
                        self.declare('effort', 'low')
                        self.check('effort', 'low')
                    self.clock.advance(4)
                else:
                    self.assertEqual(self.hello(schedule, instance='3' * 32)['reason'], 'instance busy')
                self.assertEqual(self.state()['state'], 'unsafe')
                self.ready()
                self.assertEqual(self.state()['state'], 'unsafe')
                self.assertEqual(self.state()['outstanding'], TICKET)
                self.assertTrue(self.commands.event_refused())
                self.assertEqual(self.report('declined')['reason'], 'unsafe')
                self.assertEqual(self.check('effort', 'low')['reason'], 'unsafe')
                self.assertEqual(self.declare('effort', 'low')['reason'], 'unsafe')
                self.assertFalse(self.results())

    def test_replacement_cannot_reconstruct_live_plugin_work(self):
        self.commands = ChannelCommands(mods=True, monotonic=self.clock)
        self.assertEqual(self.state()['state'], 'unsafe')
        for role in INSTANCES:
            self.keys[role] = self.hello(role, running=TICKET)['key']
        self.assertEqual(self.state()['state'], 'unsafe')
        self.assertEqual(self.finish(), {'ok': True, 'receipt': 'ok-unknown'})
        self.assertEqual(self.report(), {'ok': True, 'receipt': 'ok-unknown'})
        self.hello('runner')
        self.assertEqual(self.state()['state'], 'unsafe')
        self.hello('guard')
        self.assertEqual(self.state()['state'], 'ready')
        self.assertFalse(self.results())
        self.clock.advance(6)
        self.assertEqual(self.state()['state'], 'unavailable')
        self.assertFalse(self.commands.event_refused())

    def test_uncertain_notice_write_is_never_a_refusal_or_a_second_notice(self):
        self.assertEqual(self.notice('clear', write=lambda: False), (False, None))
        self.assertEqual(self.state()['state'], 'unsafe')
        self.assertEqual(self.state()['outstanding'], TICKET)
        self.assertEqual(self.take()['reason'], 'unsafe')
        self.assertFalse(self.results())
        self.assertEqual(self.notice('clear', op_id='e' * 32), (False, 'command in progress'))

    def test_clear_needs_matching_file_evidence_on_either_side_of_result(self):
        for order in ('file first', 'result first'):
            with self.subTest(order=order):
                self.setUp()
                self.notice('clear')
                self.take()
                self.declare('clear')
                self.check('clear')
                self.finish(session_after=B)
                if order == 'file first':
                    self.assertFalse(self.results(B))
                self.assertTrue(self.report()['ok'])
                self.assertEqual(self.state(A)['state'], 'busy')
                self.assertFalse(self.results(C))
                self.assertFalse(self.results())  # unavailable registry / parent exit
                [result] = self.results(B)
                self.assertEqual((result['outcome'], result['transition'], result['session_after']), ('ran', 'observed', B))
                self.assertEqual(self.state()['state'], 'ready')

    def test_clear_with_empty_unchanged_or_failed_step_stays_unsafe_until_valid_new_id(self):
        for outcome, after in (('finished', ''), ('finished', A), ('failed', '')):
            with self.subTest(outcome=outcome, after=after):
                self.setUp()
                self.notice('clear')
                self.take()
                self.declare('clear')
                self.check('clear')
                self.assertTrue(self.finish(outcome, session_after=after)['ok'])
                self.assertTrue(self.report('done' if outcome == 'finished' else 'failed')['ok'])
                self.assertEqual(self.state()['state'], 'unsafe')
                self.assertFalse(self.results(A))
                self.assertFalse(self.results('invalid'))
                [result] = self.results(C)
                self.assertEqual(result['outcome'], 'unknown')
                self.assertNotIn('transition', result)
                self.assertEqual(self.state()['state'], 'ready')
