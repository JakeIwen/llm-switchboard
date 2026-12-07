import copy
import json
import unittest

from llm_switchboard.desk.command_protocol import (
    COMMANDS_VERSION, FINAL_COMMAND_STATES, CommandOpState, is_command_id, resolver_refusal, validate_command_result,
)
from llm_switchboard.desk.command_rule import parse_command
from llm_switchboard.desk.protocol import FrameError, MAX_LINE_BYTES, MessageType, decode, encode

A = "11111111-1111-1111-1111-111111111111"
B = "22222222-2222-2222-2222-222222222222"
OP = "ac" * 16
TICKET = "cd" * 16


def step(command, args, status, **other):
    return dict(command=command, args=args, status=status, **other)


def result(outcome, required, *steps, **other):
    return dict(op_id=OP, outcome=outcome, required=required, steps=list(steps), **other)


class CommandFrameTest(unittest.TestCase):
    def test_exact_legacy_hello_and_welcome_encoding(self):
        self.assertEqual(encode(MessageType.HELLO, session_id=A),
                         b'{"v":1,"type":"hello","session_id":"11111111-1111-1111-1111-111111111111"}\n')
        self.assertEqual(encode(MessageType.MANAGED_HELLO, launch_id=A, session_id=B),
                         b'{"v":1,"type":"managed_hello","launch_id":"11111111-1111-1111-1111-111111111111",'
                         b'"session_id":"22222222-2222-2222-2222-222222222222"}\n')
        self.assertEqual(encode(MessageType.WELCOME, epoch="e", generation=1),
                         b'{"v":1,"type":"welcome","epoch":"e","generation":1}\n')

    def test_all_frames_roundtrip(self):
        clear = result("ran", 1, step("clear", "", "finished"), session_after=B, transition="observed")
        cases = {
            MessageType.WELCOME: dict(epoch="e", generation=1, commands=COMMANDS_VERSION),
            MessageType.COMMAND: dict(op_id=OP, name="clear", arg="", expected_session=A, model_switch="terminal"),
            MessageType.COMMAND_DELIVERED: dict(op_id=OP),
            MessageType.COMMAND_UNDELIVERABLE: dict(op_id=OP, reason="command in progress"),
            MessageType.COMMAND_STATE: dict(state="busy", outstanding=TICKET, claude_version="2.1.337"),
            MessageType.COMMAND_RESULT: clear,
            MessageType.COMMAND_ACK: dict(op_id=OP, known=False),
            MessageType.COMMAND_REPORT: dict(parent_pid=42, parent_start="1234", result=clear),
        }
        for kind, fields in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(decode(encode(kind, **fields)), (kind, dict(v=1, type=kind.value, **fields)))
                if kind != MessageType.WELCOME:
                    self.assert_invalid(kind, dict(fields, extra=1))
                    for key in fields:
                        self.assert_invalid(kind, {k: v for k, v in fields.items() if k != key})

    def test_non_delivery_report_allows_one_validated_evidence_payload(self):
        kind = MessageType.COMMAND_REPORT
        fields = dict(parent_pid=42, parent_start="1234", undeliverable=dict(op_id=OP, reason="session changed"))
        self.assertEqual(decode(encode(kind, **fields)), (kind, dict(v=1, type=kind.value, **fields)))
        finished = result("ran", 1, step("effort", "low", "finished"))
        self.assert_invalid(kind, dict(fields, result=finished))
        self.assert_invalid(kind, dict(fields, undeliverable=dict(op_id=OP, reason="free-form text")))

    def assert_invalid(self, kind, fields):
        with self.assertRaises(FrameError):
            encode(kind, **fields)
        with self.assertRaises(FrameError):
            decode(json.dumps(dict(v=1, type=kind.value, **fields)).encode())

    def test_frame_values_and_bounds(self):
        for version in (False, True, 2, "1", 1.0):
            self.assert_invalid(MessageType.WELCOME, dict(commands=version, epoch="e", generation=1))
        self.assert_invalid(MessageType.COMMAND_ACK, dict(op_id=OP, known=0))
        for bad in (OP.upper(), OP + 'a', "g" * 32, 1, None):
            self.assertFalse(is_command_id(bad))
            self.assert_invalid(MessageType.COMMAND_DELIVERED, dict(op_id=bad))
        for bad in ("status", "Clear", "help"):
            self.assert_invalid(MessageType.COMMAND, dict(op_id=OP, name=bad, arg="", expected_session=A,
                                                         model_switch="allowed"))
        self.assert_invalid(MessageType.COMMAND, dict(op_id=OP, name="model", arg="Haiku", expected_session=A,
                                                     model_switch="yes"))
        self.assert_invalid(MessageType.COMMAND_STATE, dict(state="ready", outstanding=TICKET, claude_version=""))
        self.assert_invalid(MessageType.COMMAND_STATE, dict(state="busy", outstanding="", claude_version=""))
        self.assert_invalid(MessageType.COMMAND_STATE, dict(state="unsafe", outstanding="", claude_version="v2.1"))
        self.assert_invalid(MessageType.COMMAND_UNDELIVERABLE, dict(op_id=OP, reason="free-form text"))
        payload = result("declined", 1, step("clear", "", "did not run"), proof="not_declared")
        self.assert_invalid(MessageType.COMMAND_REPORT, dict(parent_pid=True, parent_start="1234", result=payload))
        self.assert_invalid(MessageType.COMMAND_REPORT, dict(parent_pid=42, parent_start=1234, result=payload))
        for bad in (b" " * (MAX_LINE_BYTES + 1), b'{"v":true,"type":"command_ack","op_id":"' + OP.encode()
                    + b'","known":true}', b'{"v":1,"type":"ping","extra":{"a":{"b":0}}}',
                    b'{"v":1,"type":"command_report","extra":{"a":{"b":{"c":{"d":0}}}}}'):
            with self.assertRaises(FrameError):
                decode(bad)


class CommandResultTest(unittest.TestCase):
    def test_only_final_states_are_results(self):
        for state in CommandOpState:
            self.assertEqual(state.final, state in FINAL_COMMAND_STATES)
        for state in ("pending", "sent", "delivered"):
            self.assertFalse(validate_command_result(result(state, 1)))

    def test_clear_requires_observed_distinct_session(self):
        context = dict(command=parse_command("/clear"), expected_session=A)
        payload = result("ran", 1, step("clear", "", "finished"), session_after=B, transition="observed")
        self.assertTrue(validate_command_result(payload, **context))
        for field, value in (("transition", None), ("session_after", None), ("session_after", A),
                             ("session_after", ""), ("session_after", "invalid"), ("required", True)):
            with self.subTest(field=field, value=value):
                self.assertFalse(validate_command_result(dict(payload, **{field: value}), **context))
        self.assertTrue(validate_command_result(result("unknown", 1, step("clear", "", "finished")), **context))
        self.assertFalse(validate_command_result(payload, name="compact", expected_session=A))

    def test_finished_step_with_caller_failure_cannot_claim_success_or_non_execution(self):
        reason = "command caller failed"
        done = step("clear", "", "finished", reason=reason)
        context = dict(command=parse_command("/clear"), expected_session=A)
        transition = dict(session_after=B, transition="observed")
        self.assertTrue(validate_command_result(result("failed", 1, done, **transition), **context))
        proof = dict(transition, reason=reason)
        self.assertTrue(validate_command_result(result("failed", 1, done, **proof), **context))
        self.assertTrue(validate_command_result(result("unknown", 1, done), **context))
        for status in ("ran", "refused", "declined"):
            self.assertFalse(validate_command_result(result(status, 1, done, **proof), **context))
        self.assertFalse(validate_command_result(result("failed", 1, done, reason=reason), **context))

    def test_model_effort_order_count_arguments_and_text_bytes(self):
        model = step("model", "haiku", "finished", text="é" * 512)
        effort = step("effort", "max", "did not run")
        context = dict(command=parse_command("/m hM"))
        payload = result("partial", 2, model, effort)
        self.assertTrue(validate_command_result(payload, **context))
        self.assertFalse(validate_command_result(dict(payload, outcome="ran"), **context))
        self.assertFalse(validate_command_result(result("partial", 2, effort, model), **context))
        self.assertFalse(validate_command_result(result("partial", 2, model, dict(effort, args="medium")), **context))
        self.assertFalse(validate_command_result(result("partial", 2, model), **context))
        self.assertFalse(validate_command_result(result("ran", 1, model), **context))
        self.assertFalse(validate_command_result(result("partial", 2, dict(model, text="é" * 513), effort), **context))
        self.assertFalse(validate_command_result(result("partial", 2, dict(model, text="\ud800"), effort), **context))
        self.assertFalse(validate_command_result(result("ran", 2, model, dict(effort, status="finished", text="+")), **context))
        self.assertTrue(validate_command_result(result("ran", 2, model, dict(effort, status="finished")), **context))
        self.assertFalse(validate_command_result(result("ran", 1, step("rename", "Altered", "finished")),
                                                 command=parse_command("/rename Original")))

    def test_only_consistent_positive_proofs(self):
        idle = step("clear", "", "did not run")
        declined = step("clear", "", "declined", reason="Claude was working")
        valid = (result("refused", 1, idle, not_taken=True, reason="not picked up"),
                 result("declined", 1, idle, not_taken=True, reason="Claude was working"),
                 result("declined", 1, idle, proof="not_declared", reason="Claude was working"),
                 result("declined", 1, declined, proof="guard_declined", reason="Claude was working"))
        for payload in valid:
            self.assertTrue(validate_command_result(payload, name="clear", expected_session=A))
        for payload in (dict(valid[0], not_taken=False), dict(valid[2], not_taken=True),
                        dict(valid[3], proof="not_declared"), dict(valid[2], proof="guard_declined"),
                        dict(valid[3], session_after=B), dict(valid[0], outcome="unknown")):
            self.assertFalse(validate_command_result(payload, name="clear", expected_session=A))
        failed = result("failed", 1, step("compact", "", "failed", reason="TypeError"), reason="TypeError")
        self.assertTrue(validate_command_result(failed, name="compact"))
        self.assertFalse(validate_command_result(dict(failed, reason="Error with argument text"), name="compact"))

    def test_resolver_refusal_keeps_only_known_steps_and_bounded_diagnostic(self):
        effort = step("effort", "max", "did not run")
        payload = result("declined", 2, effort, reason=resolver_refusal("hM"), proof="not_declared", diagnostic="x" * 200)
        context = dict(command=parse_command("/m hM"))
        self.assertTrue(validate_command_result(payload, **context))
        self.assertTrue(validate_command_result(payload, name="m"))
        self.assertFalse(validate_command_result(payload, command=parse_command("/m h")))
        self.assertFalse(validate_command_result(payload, command=parse_command("/m sM")))
        self.assertFalse(validate_command_result(dict(payload, diagnostic="x" * 201), **context))
        self.assertFalse(validate_command_result(dict(payload, diagnostic="x\ny"), **context))
        invented = copy.deepcopy(payload)
        invented["steps"].insert(0, step("model", "haiku", "did not run"))
        self.assertFalse(validate_command_result(invented, **context))
