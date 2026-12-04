"""The hub's state machine through its public methods: tickets, sends,
handoff, replies, locks across restarts, pairing, tokens and caps."""

import hashlib
import json
import secrets
import threading
import unittest

from desk_fixtures import (
    activate_in_process, raw_token_for,
    SESSION_A, SESSION_B, Clock, FakeIdentity, desk_config, make_home, request_id, token_for,
)

from llm_switchboard.desk.activity import Activity
from llm_switchboard.desk.hub_state import CHANNEL_STILL_RUNNING, CHANNEL_UNVERIFIABLE, HubState
from llm_switchboard.desk.token_store import TokenStore
from llm_switchboard.desk.locks import LockStore
from llm_switchboard.desk.model import (
    MAX_LOCKS, MAX_PAIR_SECRET_FAILURES, MAX_REGISTRATIONS, MAX_REPLY_RING_BYTES, MAX_REQUEST_AGE_SECONDS,
    MAX_REQUESTS, MAX_TICKETS,
    MAX_TOKENS, PAIR_TTL_SECONDS, TICKET_TTL_SECONDS, ChannelProcess, DeskError, Lock,
    LockStoreError, Revoked,
)
from llm_switchboard.desk.protocol import DELIVERY_SUFFIX, MAX_REPLY_TEXT_BYTES


def identity(session_id: str, pid: int = 100) -> FakeIdentity:
    return FakeIdentity(pid, "1", pid + 1, "2", session_id)


def channel_is(seen: ChannelProcess, asked: list | None = None):
    """A `channel_process(pid, start)` stand-in that always answers `seen`."""
    def check(pid, start):
        if asked is not None:
            asked.append((pid, start))
        return seen
    return check


GONE, RUNNING, UNVERIFIABLE = (channel_is(s) for s in ChannelProcess)


class FailingLockStore:
    def __init__(self):
        self.added = []

    def load(self):
        return []

    def add(self, lock):
        raise LockStoreError("lock file unwritable")

    def remove(self, lock_id):
        raise LockStoreError("lock file unwritable")


class StateCase(unittest.TestCase):
    def setUp(self):
        self.home = make_home(self)
        self.config = desk_config(self.home)
        self.clock = Clock()
        self.state = self.new_state()

    def new_state(self, store=None) -> HubState:
        state = HubState(store or LockStore(self.config.lock_file), token_store=TokenStore(self.config.token_file),
                         now=self.clock, elapsed=self.clock, token_bytes=secrets.token_bytes)
        state.set_enrollment({SESSION_A: "pi", SESSION_B: "pi"})
        state.set_sends_enabled(True)
        return state

    def assertRefused(self, status, reason, call, *args):
        with self.assertRaises(DeskError) as caught:
            call(*args)
        self.assertEqual((caught.exception.status, caught.exception.reason), (status, reason))

    def ticket(self, state, session_id, generation):
        return state.issue_ticket(session_id, generation, state.epoch)["ticket"]

    def begin(self, state, ticket, text):
        """A send from the tablet that paired with this state."""
        return state.begin_send(ticket, text, token_for(state))

    def handed_off(self, state, conn_id, session_id, generation, text="hello there"):
        request = self.begin(state, self.ticket(state, session_id, generation), text)
        conn, content = state.hand_off(request.request_id)
        self.assertEqual(conn, conn_id)
        # The hub wrote the event and the channel emitted it.
        state.finish_write(request.request_id, True)
        state.mark_delivered(conn_id, request.request_id)
        return request.request_id, content

    def target(self, state, session_id):
        return next(t for t in state.snapshot()["targets"] if t["session_id"] == session_id)

    def lock_file_ids(self):
        if not self.config.lock_file.exists():
            return []
        return [lock["lock_id"] for lock in json.loads(self.config.lock_file.read_text())["locks"]]


class RegistrationTest(StateCase):
    def test_two_connections_for_one_session_are_ambiguous_and_both_unroutable(self):
        first = self.state.register(1, SESSION_A, identity(SESSION_A))
        second = self.state.register(2, SESSION_A, identity(SESSION_A, 200))
        self.assertEqual(self.target(self.state, SESSION_A)["registration"], "ambiguous")
        self.assertIsNone(self.target(self.state, SESSION_A)["generation"])
        for generation in (first, second):
            self.assertRefused(409, "ambiguous", self.state.issue_ticket, SESSION_A, generation, self.state.epoch)
        self.state.drop_registration(1)
        self.assertEqual(self.target(self.state, SESSION_A)["registration"], "registered")
        self.assertTrue(self.ticket(self.state, SESSION_A, second))

    def test_a_ticket_taken_before_ambiguity_cannot_send_during_it(self):
        generation = self.state.register(1, SESSION_A, identity(SESSION_A))
        ticket = self.ticket(self.state, SESSION_A, generation)
        self.state.register(2, SESSION_A, identity(SESSION_A, 200))
        self.assertRefused(409, "ambiguous", self.begin, self.state, ticket, "hi")

    def test_registrations_are_capped(self):
        for conn_id in range(MAX_REGISTRATIONS):
            self.state.register(conn_id, SESSION_A, identity(SESSION_A, conn_id))
        self.assertRefused(429, "too many registrations", self.state.register, 999, SESSION_B, identity(SESSION_B))

    def test_generations_increase_and_targets_cover_enrolled_and_registered(self):
        first = self.state.register(1, SESSION_A, identity(SESSION_A))
        self.state.drop_registration(1)
        second = self.state.register(2, SESSION_A, identity(SESSION_A))
        self.assertGreater(second, first)
        other = "dddddddd-0000-4000-8000-000000000004"
        self.state.register(3, other, identity(other))
        targets = {t["session_id"]: t for t in self.state.snapshot()["targets"]}
        self.assertEqual(set(targets), {SESSION_A, SESSION_B, other})
        self.assertFalse(targets[other]["enrolled"])
        self.assertEqual(targets[SESSION_B]["registration"], "none")


class TicketTest(StateCase):
    def setUp(self):
        super().setUp()
        self.generation = self.state.register(1, SESSION_A, identity(SESSION_A))

    def test_stale_epoch_and_generation_are_refused(self):
        self.assertRefused(409, "stale epoch", self.state.issue_ticket, SESSION_A, self.generation, "0" * 32)
        self.assertRefused(409, "stale generation", self.state.issue_ticket, SESSION_A, self.generation + 1,
                           self.state.epoch)
        ticket = self.ticket(self.state, SESSION_A, self.generation)
        self.state.drop_registration(1)
        self.state.register(2, SESSION_A, identity(SESSION_A))
        self.assertRefused(409, "stale generation", self.begin, self.state, ticket, "hi")

    def test_a_ticket_from_another_epoch_is_refused(self):
        other = self.new_state()
        other.register(1, SESSION_A, identity(SESSION_A))
        foreign = self.ticket(other, SESSION_A, 1)
        self.assertRefused(409, "stale epoch", self.begin, self.state, foreign, "hi")
        self.assertRefused(409, "unknown ticket", self.begin, self.state, self.state.epoch + ".nope", "hi")

    def test_tickets_are_one_use_and_a_delayed_duplicate_after_the_answer_is_refused(self):
        ticket = self.ticket(self.state, SESSION_A, self.generation)
        request = self.begin(self.state, ticket, "first")
        self.state.hand_off(request.request_id)
        self.assertIsNone(self.state.handle_reply(1, request.request_id, "done", "Done."))
        self.assertRefused(409, "ticket already used", self.begin, self.state, ticket, "first")

    def test_tickets_expire(self):
        ticket = self.ticket(self.state, SESSION_A, self.generation)
        self.clock.advance(TICKET_TTL_SECONDS)
        self.assertRefused(409, "ticket expired", self.begin, self.state, ticket, "hi")

    def test_a_full_table_refuses_new_tickets_and_keeps_consumed_records_until_expiry(self):
        consumed = self.ticket(self.state, SESSION_A, self.generation)
        request = self.begin(self.state, consumed, "hi")
        self.state.hand_off(request.request_id)
        self.state.handle_reply(1, request.request_id, "ok", "ok")
        live = [self.ticket(self.state, SESSION_A, self.generation) for _ in range(MAX_TICKETS - 1)]
        self.assertRefused(429, "ticket table full", self.state.issue_ticket, SESSION_A, self.generation,
                           self.state.epoch)
        # The refusal evicted nothing: the consumed record still refuses its
        # duplicate and a live ticket still works.
        self.assertRefused(409, "ticket already used", self.begin, self.state, consumed, "hi")
        pending = self.begin(self.state, live[0], "again")
        self.assertEqual(pending.state.value, "pending")
        self.state.expire_request(pending.request_id)
        self.clock.advance(TICKET_TTL_SECONDS)
        self.assertTrue(self.ticket(self.state, SESSION_A, self.generation))

    def test_text_rule_refusals_and_sends_off(self):
        ticket = self.ticket(self.state, SESSION_A, self.generation)
        self.assertRefused(400, "starts with a command character", self.begin, self.state, ticket, "/clear")
        self.assertRefused(400, "leading or trailing whitespace", self.begin, self.state, ticket, " hi")
        self.state.set_sends_enabled(False)
        self.assertRefused(403, "sends off", self.begin, self.state, ticket, "hi")
        self.state.set_sends_enabled(True)
        # Refused texts did not burn the ticket.
        self.assertEqual(self.begin(self.state, ticket, "hi").state.value, "pending")


class HandoffTest(StateCase):
    def setUp(self):
        super().setUp()
        self.generation = self.state.register(1, SESSION_A, identity(SESSION_A))

    def test_handoff_persists_the_lock_before_returning_the_event(self):
        request_id, content = self.handed_off(self.state, 1, SESSION_A, self.generation, "what changed?")
        self.assertEqual(content, "what changed?" + DELIVERY_SUFFIX.format(request_id=request_id))
        lock = self.target(self.state, SESSION_A)["lock"]
        self.assertEqual(self.lock_file_ids(), [lock["lock_id"]])
        saved = json.loads(self.config.lock_file.read_text())["locks"][0]
        self.assertEqual(set(saved), {"lock_id", "host", "session_id", "request_id", "ticket_hash", "since",
                                      "channel_pid", "channel_start"})
        # The writer it was handed to, so a later hub run can tell whether it still runs.
        self.assertEqual((saved["channel_pid"], saved["channel_start"]), (100, "1"))
        self.assertNotIn("what changed", self.config.lock_file.read_text())
        self.assertRefused(409, "busy", self.state.issue_ticket, SESSION_A, self.generation, self.state.epoch)

    def test_crash_after_the_lock_and_before_the_write_leaves_the_target_busy(self):
        request_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        # The hub dies here, before writing the event. A new run reads the file.
        restarted = self.new_state()
        generation = restarted.register(1, SESSION_A, identity(SESSION_A))
        lock = self.target(restarted, SESSION_A)["lock"]
        self.assertEqual(lock["request_id"], request_id)
        self.assertTrue(lock["earlier_run"])
        self.assertNotEqual(restarted.epoch, self.state.epoch)
        self.assertRefused(409, "busy", restarted.issue_ticket, SESSION_A, generation, restarted.epoch)

    def test_a_failing_lock_store_refuses_the_send_with_503_and_nothing_is_handed_off(self):
        state = self.new_state(FailingLockStore())
        generation = state.register(1, SESSION_A, identity(SESSION_A))
        request = self.begin(state, self.ticket(state, SESSION_A, generation), "hi")
        self.assertRefused(503, "lock file unwritable", state.hand_off, request.request_id)
        self.assertEqual(state.request_state(request.request_id), "expired")
        self.assertEqual(state.snapshot()["lock_store_error"], "lock file unwritable")
        self.assertRefused(503, "lock file unwritable", state.issue_ticket, SESSION_A, generation, state.epoch)

    def test_handoff_refuses_when_the_registration_changed_after_begin(self):
        request = self.begin(self.state, self.ticket(self.state, SESSION_A, self.generation), "hi")
        self.state.drop_registration(1)
        self.state.register(2, SESSION_A, identity(SESSION_A))
        self.assertRefused(409, "request not pending", self.state.hand_off, request.request_id)
        self.assertEqual(self.lock_file_ids(), [])

    def test_sends_off_unenroll_or_revoke_while_pending_never_reach_handed_off(self):
        changes = [
            (lambda: self.state.set_sends_enabled(False), (403, "sends off")),
            (lambda: self.state.set_enrollment({SESSION_B: "pi"}), (409, "not enrolled")),
            (lambda: self.state.revoke(), (401, "unauthorized")),
            # A newer page load of the same token replaced the sender's activation.
            (lambda: activate_in_process(self.state, raw_token_for(self.state)), (412, "stale page")),
        ]
        for change, refusal in changes:
            with self.subTest(refusal=refusal):
                self.state = self.new_state()
                generation = self.state.register(1, SESSION_A, identity(SESSION_A))
                request = self.begin(self.state, self.ticket(self.state, SESSION_A, generation), "hi")
                change()
                self.assertRefused(*refusal, self.state.hand_off, request.request_id)
                self.assertEqual(self.state.request_state(request.request_id), "expired")
                self.assertIsNone(self.target(self.state, SESSION_A)["lock"])
                self.assertEqual(self.lock_file_ids(), [])

    def test_a_revoked_token_is_refused_inside_the_mutation(self):
        token = token_for(self.state)
        with self.state.authorized(token):
            self.ticket(self.state, SESSION_A, self.generation)
        self.state.revoke()
        with self.assertRaises(DeskError) as caught, self.state.authorized(token):
            self.fail("ran with a revoked token")
        self.assertEqual(caught.exception.status, 401)

    def test_a_lock_cannot_be_cleared_while_its_event_write_is_under_way(self):
        request = self.begin(self.state, self.ticket(self.state, SESSION_A, self.generation), "hi")
        self.state.hand_off(request.request_id)
        lock_id = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        # The writer is stalled; the tablet already sees handed_off.
        self.assertEqual(self.state.request_state(request.request_id), "handed_off")
        self.assertRefused(409, "delivery in progress", self.state.clear_lock, SESSION_A, lock_id)
        # The socket write finished, but the channel hasn't emitted it yet.
        self.state.finish_write(request.request_id, True)
        self.assertRefused(409, "delivery in progress", self.state.clear_lock, SESSION_A, lock_id)
        other = self.state.register(2, SESSION_B, identity(SESSION_B))
        self.assertFalse(self.state.mark_delivered(2, request.request_id))
        self.assertRefused(409, "delivery in progress", self.state.clear_lock, SESSION_A, lock_id)
        self.assertTrue(self.state.mark_delivered(1, request.request_id))
        self.state.clear_lock(SESSION_A, lock_id)
        self.assertEqual(self.lock_file_ids(), [])
        self.assertTrue(other)

    def test_undeliverable_ends_the_delivery_and_the_request_stays_unknown(self):
        request = self.begin(self.state, self.ticket(self.state, SESSION_A, self.generation), "hi")
        self.state.hand_off(request.request_id)
        self.state.finish_write(request.request_id, True)
        lock_id = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        self.state.mark_undeliverable(1, request.request_id)
        self.assertEqual(self.state.request_state(request.request_id), "unknown")
        # The channel said it wrote nothing: no need to ask whether it still runs.
        self.state.clear_lock(SESSION_A, lock_id, lambda *_: self.fail("asked about the channel"))

    def test_a_disconnect_before_any_report_holds_the_lock_while_that_channel_runs(self):
        channel = identity(SESSION_A, pid=4242)
        self.state = self.new_state()
        generation = self.state.register(1, SESSION_A, channel)
        request = self.begin(self.state, self.ticket(self.state, SESSION_A, generation), "hi")
        self.state.hand_off(request.request_id)
        self.state.finish_write(request.request_id, True)
        lock_id = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        self.assertEqual(self.state.drop_registration(1), [request.request_id])
        self.assertEqual(self.state.request_state(request.request_id), "unknown")
        asked = []
        alive = channel_is(ChannelProcess.RUNNING, asked)
        self.assertRefused(409, CHANNEL_STILL_RUNNING, self.state.clear_lock, SESSION_A, lock_id, alive)
        self.assertEqual(asked, [(channel.channel_pid, channel.channel_start)])
        # Without a way to look, or with an unreadable entry, nothing proves the channel stopped.
        self.assertRefused(503, CHANNEL_UNVERIFIABLE, self.state.clear_lock, SESSION_A, lock_id)
        self.assertRefused(503, CHANNEL_UNVERIFIABLE, self.state.clear_lock, SESSION_A, lock_id, UNVERIFIABLE)
        # A new connection from the same session can't vouch for the old event.
        self.state.register(2, SESSION_A, identity(SESSION_A, pid=5151))
        self.assertFalse(self.state.mark_delivered(2, request.request_id))
        self.assertRefused(409, CHANNEL_STILL_RUNNING, self.state.clear_lock, SESSION_A, lock_id, alive)
        self.state.clear_lock(SESSION_A, lock_id, GONE)
        self.assertEqual(self.lock_file_ids(), [])

    def test_a_delivered_report_before_the_disconnect_needs_no_channel_check(self):
        request_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        lock_id = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        self.state.drop_registration(1)
        self.state.clear_lock(SESSION_A, lock_id, lambda *_: self.fail("asked about the channel"))

    def test_a_failed_event_write_makes_the_request_unknown_and_keeps_its_lock(self):
        request = self.begin(self.state, self.ticket(self.state, SESSION_A, self.generation), "hi")
        self.state.hand_off(request.request_id)
        lock_id = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        self.state.finish_write(request.request_id, False)
        self.assertEqual(self.state.request_state(request.request_id), "unknown")
        self.assertEqual(self.lock_file_ids(), [lock_id])
        # Part of the event may have reached a channel that is still running.
        self.state.drop_registration(1)
        self.assertRefused(409, CHANNEL_STILL_RUNNING, self.state.clear_lock, SESSION_A, lock_id, RUNNING)
        self.state.clear_lock(SESSION_A, lock_id, GONE)

    def test_a_channel_identity_without_a_usable_pid_is_never_handed_an_event(self):
        state = self.new_state()
        generation = state.register(1, SESSION_A, FakeIdentity(0, "not a start", 2, "2", SESSION_A))
        request = self.begin(state, self.ticket(state, SESSION_A, generation), "hi")
        self.assertRefused(409, "channel identity unusable; not sent", state.hand_off, request.request_id)
        self.assertEqual(state.request_state(request.request_id), "expired")
        self.assertEqual(self.lock_file_ids(), [])
        self.assertIsNone(state.snapshot()["lock_store_error"])

    def test_an_event_with_no_connection_to_write_to_needs_no_channel_check(self):
        request = self.begin(self.state, self.ticket(self.state, SESSION_A, self.generation), "hi")
        self.state.hand_off(request.request_id)
        lock_id = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        # The connection went away between handoff and the write.
        self.state.drop_registration(1)
        self.state.finish_write(request.request_id, False, attempted=False)
        self.assertEqual(self.state.request_state(request.request_id), "unknown")
        self.state.clear_lock(SESSION_A, lock_id, lambda *_: self.fail("asked about the channel"))

    def test_undeliverable_makes_the_request_unknown_and_keeps_its_lock(self):
        request_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        other = self.state.register(2, SESSION_B, identity(SESSION_B))
        self.assertFalse(self.state.mark_undeliverable(2, request_id))
        self.assertFalse(self.state.mark_undeliverable(1, "not an id"))
        self.assertEqual(self.state.request_state(request_id), "handed_off")
        self.assertTrue(self.state.mark_undeliverable(1, request_id))
        self.assertEqual(self.state.request_state(request_id), "unknown")
        self.assertEqual(len(self.lock_file_ids()), 1)
        self.assertEqual(self.state.handle_reply(1, request_id, "late", "late"), "request not outstanding")
        self.assertRefused(409, "busy", self.state.issue_ticket, SESSION_A, self.generation, self.state.epoch)
        self.assertTrue(self.ticket(self.state, SESSION_B, other))

    def test_disconnect_after_handoff_makes_the_request_unknown_and_keeps_the_lock(self):
        request_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        self.assertEqual(self.state.drop_registration(1), [request_id])
        self.assertEqual(self.state.request_state(request_id), "unknown")
        self.assertEqual(len(self.lock_file_ids()), 1)
        self.assertFalse(self.target(self.state, SESSION_A)["lock"]["earlier_run"])

    def test_restart_with_a_prompt_behind_a_dialog_needs_a_clear_naming_that_lock(self):
        first_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        old_lock = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        self.state.handle_reply(1, first_id, "ok", "ok")
        self.handed_off(self.state, 1, SESSION_A, self.generation)
        held_lock = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        # Never answered (a permission dialog holds it); the hub restarts and
        # the same live session registers again.
        restarted = self.new_state()
        generation = restarted.register(7, SESSION_A, identity(SESSION_A))
        self.assertRefused(409, "busy", restarted.issue_ticket, SESSION_A, generation, restarted.epoch)
        self.assertRefused(409, "lock id does not match", restarted.clear_lock, SESSION_A, old_lock)
        self.assertRefused(409, "busy", restarted.issue_ticket, SESSION_A, generation, restarted.epoch)
        # This run never saw a report on it: only the recorded channel being gone clears it.
        asked = []
        self.assertRefused(409, CHANNEL_STILL_RUNNING, restarted.clear_lock, SESSION_A, held_lock,
                           channel_is(ChannelProcess.RUNNING, asked))
        self.assertEqual(asked, [(100, "1")])
        self.assertRefused(503, CHANNEL_UNVERIFIABLE, restarted.clear_lock, SESSION_A, held_lock, UNVERIFIABLE)
        self.assertRefused(503, CHANNEL_UNVERIFIABLE, restarted.clear_lock, SESSION_A, held_lock)
        restarted.clear_lock(SESSION_A, held_lock, GONE)
        self.assertEqual(self.lock_file_ids(), [])
        self.assertRefused(409, "no lock", restarted.clear_lock, SESSION_A, held_lock)
        ticket = self.ticket(restarted, SESSION_A, generation)
        self.assertEqual(self.begin(restarted, ticket, "again").state.value, "pending")


class ReplyTest(StateCase):
    def setUp(self):
        super().setUp()
        self.generation = self.state.register(1, SESSION_A, identity(SESSION_A))
        self.other = self.state.register(2, SESSION_B, identity(SESSION_B))
        self.request_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)

    def test_bad_replies_are_dropped_and_the_first_valid_one_wins(self):
        big = "x" * (MAX_REPLY_TEXT_BYTES + 1)
        cases = [
            ((1, self.state.epoch + ".0000", "a", "a"), "unknown request"),
            ((2, self.request_id, "a", "a"), "wrong connection"),
            ((1, self.request_id, big, "a"), "reply too large"),
            ((1, self.request_id, "a", "s" * 2000), "reply too large"),
            ((1, self.request_id, None, "a"), "bad reply"),
        ]
        for args, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(self.state.handle_reply(*args), reason)
        self.assertEqual(self.state.request_state(self.request_id), "handed_off")
        self.assertEqual(self.target(self.state, SESSION_A)["registration"], "registered")
        self.assertIsNone(self.state.handle_reply(1, self.request_id, "the answer", "Short answer."))
        self.assertEqual(self.state.handle_reply(1, self.request_id, "second", "second"), "request not outstanding")
        view = self.state.snapshot()
        [request] = [r for r in view["requests"] if r["request_id"] == self.request_id]
        self.assertEqual((request["state"], request["reply"]),
                         ("answered", {"text": "the answer", "spoken": "Short answer."}))
        self.assertIsNone(self.target(self.state, SESSION_A)["lock"])
        self.assertEqual(self.target(self.state, SESSION_A)["registration"], "replied")
        self.assertEqual(self.lock_file_ids(), [])

    def test_a_reply_with_a_lone_surrogate_is_refused_before_any_change(self):
        for text, spoken in (("bad \udc80 text", "ok"), ("ok", "bad \ud800")):
            with self.subTest(text=ascii(text), spoken=ascii(spoken)):
                self.assertEqual(self.state.handle_reply(1, self.request_id, text, spoken), "reply not valid UTF-8")
                self.assertEqual(self.state.request_state(self.request_id), "handed_off")
                self.assertEqual(len(self.lock_file_ids()), 1)
        self.assertIsNone(self.state.handle_reply(1, self.request_id, "fine", "fine"))

    def test_a_reply_after_disconnect_or_clear_is_dropped(self):
        lock_id = self.target(self.state, SESSION_A)["lock"]["lock_id"]
        self.state.clear_lock(SESSION_A, lock_id)
        self.assertEqual(self.state.handle_reply(1, self.request_id, "late", "late"), "request not outstanding")
        request_id, _ = self.handed_off(self.state, 2, SESSION_B, self.other)
        self.state.drop_registration(2)
        self.assertEqual(self.state.handle_reply(2, request_id, "late", "late"), "wrong connection")


class CapsTest(StateCase):
    def setUp(self):
        super().setUp()
        self.generation = self.state.register(1, SESSION_A, identity(SESSION_A))

    def answer(self, text="ok", spoken="ok"):
        request_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        self.assertIsNone(self.state.handle_reply(1, request_id, text, spoken))
        # Keeps the consumed tickets from filling the ticket table.
        self.clock.advance(TICKET_TTL_SECONDS / 10)
        return request_id

    def test_requests_and_reply_bytes_are_bounded(self):
        for _ in range(MAX_REQUESTS + 5):
            self.answer()
        self.assertEqual(len(self.state.snapshot()["requests"]), MAX_REQUESTS)
        big = "y" * MAX_REPLY_TEXT_BYTES
        for _ in range(12):
            self.answer(big, "s")
        replies = [r["reply"] for r in self.state.snapshot()["requests"] if r["reply"]]
        self.assertLessEqual(sum(len(r["text"]) + len(r["spoken"]) for r in replies), MAX_REPLY_RING_BYTES)
        self.assertEqual(len(replies), MAX_REPLY_RING_BYTES // (MAX_REPLY_TEXT_BYTES + 1))

    def test_completed_history_ages_out_after_a_day_but_locks_stay(self):
        answered = self.answer("the reply", "spoken")
        held, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        self.state.drop_registration(1)
        self.assertEqual(self.state.request_state(held), "unknown")
        self.clock.advance(MAX_REQUEST_AGE_SECONDS - 61)
        self.state.expire()
        self.assertEqual({r["request_id"] for r in self.state.snapshot()["requests"]}, {answered, held})
        self.clock.advance(61)
        self.state.expire()
        self.assertEqual(self.state.snapshot()["requests"], [])
        self.assertEqual(self.target(self.state, SESSION_A)["lock"]["request_id"], held)
        self.assertEqual(len(self.lock_file_ids()), 1)

    def test_a_request_still_handed_off_is_never_aged_out(self):
        request_id, _ = self.handed_off(self.state, 1, SESSION_A, self.generation)
        self.clock.advance(MAX_REQUEST_AGE_SECONDS * 2)
        self.state.expire()
        self.assertEqual(self.state.request_state(request_id), "handed_off")

    def test_a_full_lock_file_refuses_every_send(self):
        locks = [Lock(f"{i:016x}", "pi", f"{i:08x}-0000-4000-8000-000000000000", request_id(i), "ab" * 32, 1.0,
                      100, "1") for i in range(MAX_LOCKS)]
        store = LockStore(self.config.lock_file)
        store.load()
        for lock in locks:
            store.add(lock)
        with self.assertRaises(LockStoreError):
            store.add(Lock("f" * 16, "pi", SESSION_B, request_id(999), "ab" * 32, 1.0, 100, "1"))
        state = self.new_state()
        generation = state.register(1, SESSION_A, identity(SESSION_A))
        self.assertEqual(state.snapshot()["lock_store_error"], "lock file full")
        self.assertRefused(503, "lock file full", state.issue_ticket, SESSION_A, generation, state.epoch)


class PairingTest(StateCase):
    def start(self, secret=None):
        secret = secret or secrets.token_hex(32)
        return secret, self.state.pair_start(hashlib.sha256(secret.encode()).hexdigest())

    def test_confirmed_claim_hands_out_the_token_once(self):
        secret, started = self.start()
        self.assertRegex(started["code"], r"^[0-9A-HJKMNP-TV-Z]{3}-[0-9A-HJKMNP-TV-Z]{3}$")
        self.assertEqual(started["expires_in"], PAIR_TTL_SECONDS)
        self.assertRefused(409, "not confirmed", self.state.pair_claim, started["pair_id"], secret)
        self.state.pair_confirm(started["code"].lower())
        claimed = self.state.pair_claim(started["pair_id"], secret)
        self.assertEqual(set(claimed), {"token"})
        self.assertTrue(self.state.authenticate(activate_in_process(self.state, claimed["token"])))
        self.assertRefused(404, "no such pairing", self.state.pair_claim, started["pair_id"], secret)
        self.assertNotIn(claimed["token"], json.dumps(self.state.status()))

    def test_wrong_secrets_kill_the_pairing(self):
        secret, started = self.start()
        self.state.pair_confirm(started["code"])
        for _ in range(MAX_PAIR_SECRET_FAILURES):
            self.assertRefused(403, "wrong secret", self.state.pair_claim, started["pair_id"], "0" * 64)
        self.assertRefused(404, "no such pairing", self.state.pair_claim, started["pair_id"], secret)

    def test_codes_expire_and_pending_pairings_are_capped(self):
        _, started = self.start()
        self.clock.advance(PAIR_TTL_SECONDS)
        self.assertRefused(404, "no such pairing", self.state.pair_confirm, started["code"])
        for _ in range(3):
            self.start()
        self.assertRefused(429, "too many pending pairings", self.start)

    def test_ten_starts_a_minute_at_most(self):
        for _ in range(10):
            # Claimed pairings leave the pending table, so only the rate limit can refuse.
            secret, started = self.start()
            self.state.pair_confirm(started["code"])
            self.state.pair_claim(started["pair_id"], secret)
            self.state.revoke()  # under the cap
        self.assertRefused(429, "too many pairing attempts", self.start)
        self.clock.advance(60)
        self.assertTrue(self.start()[1]["pair_id"])

    def test_bad_inputs(self):
        self.assertRefused(400, "bad secret_hash", self.state.pair_start, "XYZ")
        self.assertRefused(400, "bad pair_id or secret", self.state.pair_claim, "x", "not hex")


class TokenTest(StateCase):
    def token(self):
        secret = secrets.token_hex(32)
        started = self.state.pair_start(hashlib.sha256(secret.encode()).hexdigest())
        self.state.pair_confirm(started["code"])
        return self.state.pair_claim(started["pair_id"], secret)["token"]

    def test_tokens_never_expire(self):
        token = self.token()
        bearer = activate_in_process(self.state, token)
        self.clock.advance(10 * 365 * 24 * 3600)
        self.state.expire()
        self.assertTrue(self.state.authenticate(bearer))
        # Nor in a later hub run over the same files, with the clock years on.
        later = self.new_state()
        self.assertTrue(later.authenticate(activate_in_process(later, token)))

    def test_at_the_cap_nothing_is_evicted_and_revoke_drops_one_or_all(self):
        tokens = []
        for _ in range(MAX_TOKENS):
            tokens.append(activate_in_process(self.state, self.token()))
            self.clock.advance(61)
        secret = secrets.token_hex(32)
        started = self.state.pair_start(hashlib.sha256(secret.encode()).hexdigest())
        self.assertRefused(409, "4 tablets are already paired; revoke one first", self.state.pair_confirm,
                           started["code"])
        self.assertRefused(409, "not confirmed", self.state.pair_claim, started["pair_id"], secret)
        self.assertTrue(all(self.state.authenticate(t) for t in tokens))
        ids = [t["token_id"] for t in self.state.status()["tokens"]]
        self.assertEqual(len(ids), MAX_TOKENS)
        self.assertEqual(self.state.revoke(ids[0]), Revoked(1, settled=True, stored=True))
        self.assertFalse(self.state.authenticate(tokens[0]))
        self.assertTrue(self.state.authenticate(tokens[1]))
        self.assertEqual(self.state.revoke(), Revoked(MAX_TOKENS - 1, settled=True, stored=True))
        self.assertFalse(any(self.state.authenticate(t) for t in tokens))

class ActivityStateTest(StateCase):
    def value(self):
        return self.target(self.state, SESSION_A)["activity"]

    def readings(self, value, *, host="pi", seconds=20):
        return [(host, SESSION_A, value, self.clock() + seconds)]

    def push(self, value, **opts):
        version, _ = self.state.activity_targets()
        self.state.set_activity(version, self.readings(value, **opts))

    def test_reads_only_for_current_host_and_nonconflicting_target(self):
        self.assertEqual(self.value(), "unknown")
        version, targets = self.state.activity_targets()
        self.assertCountEqual(targets, [("pi", SESSION_A), ("pi", SESSION_B)])
        self.push(Activity.IDLE, host="mac")
        self.assertEqual(self.state.snapshot()["version"], version)
        self.push(Activity.IDLE)
        self.assertEqual((self.value(), self.state.snapshot()["version"]), ("idle", version + 1))
        self.push(Activity.IDLE)
        self.assertEqual(self.state.snapshot()["version"], version + 1)
        self.state.set_enrollment({}, {SESSION_A})
        self.assertEqual(self.value(), "unknown")

    def test_declined_deadline_and_registered_closed(self):
        self.push(Activity.IDLE, seconds=0)
        self.assertEqual(self.value(), "unknown")
        self.state.register(1, SESSION_A, identity(SESSION_A))
        self.push(Activity.CLOSED)
        self.assertEqual(self.value(), "unknown")

    def test_mutations_prune_without_any_intervening_view(self):
        self.push(Activity.IDLE)
        version, _ = self.state.activity_targets()
        self.state.set_enrollment({SESSION_B: "pi"})
        self.state.set_enrollment({SESSION_A: "pi", SESSION_B: "pi"})
        self.state.set_activity(version, self.readings(Activity.IDLE))
        self.assertEqual(self.value(), "unknown")
        self.push(Activity.CLOSED)
        version, _ = self.state.activity_targets()
        self.state.register(1, SESSION_A, identity(SESSION_A))
        self.state.drop_registration(1)
        self.state.set_activity(version, self.readings(Activity.CLOSED))
        self.assertEqual(self.value(), "unknown")

    def test_mismatched_batch_can_confirm_but_never_extend_old_evidence(self):
        self.push(Activity.IDLE)
        version, _ = self.state.activity_targets()
        self.clock.advance(5)
        self.state.set_labels({SESSION_B: ("new", "/w")})
        self.state.set_activity(version, self.readings(Activity.IDLE))
        self.assertEqual(self.value(), "idle")
        before = self.state.snapshot()["version"]
        self.clock.advance(15)
        self.assertEqual(self.value(), "unknown")
        self.assertEqual(self.state.snapshot()["version"], before + 1)

    def test_mismatched_batch_withdraws_absent_or_different_evidence_immediately(self):
        self.state.set_enrollment({SESSION_A: "mac", SESSION_B: "pi"})
        for i, unconfirmed in enumerate(([], self.readings(Activity.WORKING, host="mac"))):
            version, _ = self.state.activity_targets()
            self.state.set_activity(version, self.readings(Activity.IDLE, host="mac"))
            version, _ = self.state.activity_targets()
            self.state.set_labels({SESSION_B: (str(i), "/w")})
            self.state.set_activity(version, unconfirmed)
            self.assertEqual(self.value(), "unknown")

    def test_expire_wakes_poll_and_bumps_once(self):
        self.push(Activity.WORKING)
        bearer = token_for(self.state)
        version, _ = self.state.activity_targets()
        done = threading.Event()

        def poll():
            self.state.wait_for_change(version, bearer, 5)
            done.set()

        thread = threading.Thread(target=poll)
        thread.start()
        self.addCleanup(thread.join, 6)
        self.clock.advance(20)
        self.state.expire()
        self.assertTrue(done.wait(1))
        self.state.expire()
        self.assertEqual(self.state.snapshot()["version"], version + 1)
        self.assertEqual(self.value(), "unknown")

    def test_status_and_send_grant_clear_do_not_depend_on_activity(self):
        for value in Activity:
            with self.subTest(value=value):
                self.config = desk_config(make_home(self))
                state = self.new_state()
                checked = state.status()
                version, _ = state.activity_targets()
                state.set_activity(version, self.readings(value))
                self.assertEqual(state.status(), checked)
                generation = state.register(1, SESSION_A, identity(SESSION_A))
                # Closed evidence is incompatible with registration; retaining the online chip
                # is not a precondition or a permission for any of these operations.
                version, _ = state.activity_targets()
                state.set_activity(version, self.readings(value))
                state.set_voice_enabled(True)
                token = token_for(state)
                grant = state.grant_conversation(token, SESSION_A, generation, state.epoch)
                state.end_grant(token, grant["grant"])
                self.handed_off(state, 1, SESSION_A, generation)
                lock = self.target(state, SESSION_A)["lock"]
                state.clear_lock(SESSION_A, lock["lock_id"])
                self.assertIsNone(self.target(state, SESSION_A)["lock"])


if __name__ == "__main__":
    unittest.main()
