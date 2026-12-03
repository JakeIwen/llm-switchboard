"""Page activation and the bearer fence through `HubState`'s public methods
(docs/voice-desk.md, "Pairing"): the stored token only activates, the
newest activation wins, a stale or earlier-run `activate` changes nothing,
and a replaced activation gains no new authority while an effect already
handed off finishes."""

import secrets
import threading
import time
import unittest

from desk_fixtures import (
    SESSION_A, SESSION_B, Clock, FakeIdentity, activate_in_process, desk_config, make_home, pair_in_process,
)

from llm_switchboard.desk.hub_state import HubState
from llm_switchboard.desk.locks import LockStore
from llm_switchboard.desk.model import DeskError
from llm_switchboard.desk.refusals import Refusal
from llm_switchboard.desk.token_store import TokenStore

STALE = (412, Refusal.STALE_PAGE)


def identity(session_id: str, pid: int = 100) -> FakeIdentity:
    return FakeIdentity(pid, "1", pid + 1, "2", session_id)


class ActivationCase(unittest.TestCase):
    def setUp(self):
        self.config = desk_config(make_home(self))
        self.clock = Clock()
        self.state = self.new_state()
        self.raw = pair_in_process(self.state)

    def new_state(self) -> HubState:
        state = HubState(LockStore(self.config.lock_file), token_store=TokenStore(self.config.token_file),
                         now=self.clock, elapsed=self.clock, token_bytes=secrets.token_bytes)
        state.set_enrollment({SESSION_A: "pi", SESSION_B: "pi"})
        state.set_sends_enabled(True)
        state.set_voice_enabled(True)
        self.generation = state.register(1, SESSION_A, identity(SESSION_A))
        return state

    def refused(self, expected, call, *args):
        with self.assertRaises(DeskError) as caught:
            call(*args)
        self.assertEqual((caught.exception.status, caught.exception.reason), expected)

    def prior(self, state=None) -> str:
        return (state or self.state).activation(self.raw)["prior"]

    def grant(self, bearer, state=None) -> str:
        state = state or self.state
        return state.grant_conversation(bearer, SESSION_A, self.generation, state.epoch)["grant"]

    def ticket(self, state=None) -> str:
        state = state or self.state
        return state.issue_ticket(SESSION_A, self.generation, state.epoch)["ticket"]


class ActivateTest(ActivationCase):
    def test_a_stale_activate_leaves_the_newer_pages_activation_and_grant(self):
        page_a_prior = self.prior()
        page_b = activate_in_process(self.state, self.raw)
        grant = self.grant(page_b)
        # Page A's `activate`, sent before page B's, runs only now.
        self.refused((409, Refusal.ACTIVATION_RACED), self.state.activate, self.raw, True, page_a_prior)
        self.assertTrue(self.state.authenticate(page_b))
        self.assertTrue(self.state.beat_grant(page_b, grant))

    def test_a_lost_activate_answer_is_recovered_by_reading_and_activating_again(self):
        lost = self.state.activate(self.raw, True, self.prior())["activation"]
        again = activate_in_process(self.state, self.raw)
        self.assertTrue(self.state.authenticate(again))
        self.refused(STALE, self.state.resolve_bearer, f"{self.raw}.{lost}")
        status = self.state.status()
        self.assertEqual((len(status["tokens"]), status["pending_pairings"]), (1, 0))

    def test_membership_is_checked_in_the_same_hold_as_the_count(self):
        prior = self.prior()
        self.state.revoke()
        # A revoked tablet hears 401, never 409 or 403.
        self.refused((401, Refusal.UNAUTHORIZED), self.state.activate, self.raw, True, prior)
        self.refused((401, Refusal.UNAUTHORIZED), self.state.activate, self.raw, False, "junk")

    def test_a_prior_from_an_earlier_run_with_the_same_count_is_409_and_leaves_page_b(self):
        self.state.activate(self.raw, True, self.prior())
        earlier_prior = self.prior()
        later = self.new_state()
        page_b = activate_in_process(later, self.raw)
        grant = self.grant(page_b, later)
        # Same numeric count, different run.
        self.assertEqual(earlier_prior.rpartition(".")[2], self.prior(later).rpartition(".")[2])
        self.refused((409, Refusal.ACTIVATION_RACED), later.activate, self.raw, True, earlier_prior)
        self.assertTrue(later.authenticate(page_b))
        self.assertTrue(later.beat_grant(page_b, grant))

    def test_a_wrong_build_cannot_activate_and_counts_nothing(self):
        prior = self.prior()
        self.refused((403, Refusal.PAGE_OUT_OF_DATE), self.state.activate, self.raw, False, prior)
        self.assertEqual(self.prior(), prior)
        self.assertTrue(self.state.activate(self.raw, True, prior)["activation"])

    def test_an_activation_from_before_a_new_hub_state_is_412(self):
        bearer = activate_in_process(self.state, self.raw)
        later = self.new_state()
        self.refused(STALE, later.resolve_bearer, bearer)
        self.refused(STALE, later.snapshot, bearer)


class BearerTest(ActivationCase):
    def test_an_unknown_token_is_401_before_412(self):
        bearer = activate_in_process(self.state, self.raw)
        self.refused((401, Refusal.UNAUTHORIZED), self.state.resolve_bearer, "nope.0123")
        self.refused((401, Refusal.UNAUTHORIZED), self.state.resolve_bearer, "")
        self.refused(STALE, self.state.resolve_bearer, self.raw)
        self.refused(STALE, self.state.resolve_bearer, f"{self.raw}.{'0' * 32}")
        self.refused(STALE, self.state.resolve_bearer, f"{self.raw}.\udcff")
        self.state.revoke()
        self.refused((401, Refusal.UNAUTHORIZED), self.state.resolve_bearer, bearer)

    def test_a_second_activation_retires_the_first(self):
        first = activate_in_process(self.state, self.raw)
        ticket = self.ticket()
        grant = self.grant(first)
        self.assertIsNotNone(self.state.status()["conversation"])
        second = activate_in_process(self.state, self.raw)
        # The first's grant is ended; nothing issued under the first gains authority.
        self.assertIsNone(self.state.status()["conversation"])
        for name, call in {
            "a grant request": lambda: self.grant(first),
            "a beat": lambda: self.state.beat_grant(first, grant),
            "a send's admission": lambda: self.state.begin_send(ticket, "hello there", first),
            "a snapshot": lambda: self.state.snapshot(first),
            "a ticket": lambda: self.authorized_ticket(first),
        }.items():
            with self.subTest(name):
                self.refused(STALE, call)
        self.assertEqual(self.state.snapshot(second)["requests"], [])
        self.assertIsNone(self.state.status()["conversation"])
        # The ticket was never used: the current page can still send with it.
        self.assertTrue(self.state.begin_send(ticket, "hello there", second).request_id)

    def authorized_ticket(self, bearer):
        with self.state.authorized(bearer):
            return self.ticket()

    def test_a_long_poll_under_a_replaced_activation_is_answered_412_at_once(self):
        first = activate_in_process(self.state, self.raw)
        version = self.state.snapshot(first)["version"]
        outcome = {}

        def poll():
            started = time.monotonic()
            try:
                self.state.wait_for_change(version, first, 30)
            except DeskError as exc:
                outcome["refusal"] = (exc.status, exc.reason)
            outcome["seconds"] = time.monotonic() - started
        poller = threading.Thread(target=poll, daemon=True)
        poller.start()
        time.sleep(0.1)
        activate_in_process(self.state, self.raw)
        poller.join(10)
        self.assertEqual(outcome["refusal"], STALE)
        self.assertLess(outcome["seconds"], 5)

    def test_a_send_admitted_under_a_replaced_activation_is_not_handed_off(self):
        first = activate_in_process(self.state, self.raw)
        request = self.state.begin_send(self.ticket(), "hello there", first)
        activate_in_process(self.state, self.raw)
        self.refused(STALE, self.state.hand_off, request.request_id)
        self.assertEqual(self.state.request_state(request.request_id), "expired")
        self.assertEqual(self.state.snapshot()["targets"][0]["lock"], None)

    def test_a_send_already_handed_off_finishes_and_is_never_answered_412(self):
        first = activate_in_process(self.state, self.raw)
        request = self.state.begin_send(self.ticket(), "hello there", first)
        conn_id, _ = self.state.hand_off(request.request_id)
        second = activate_in_process(self.state, self.raw)
        self.state.finish_write(request.request_id, True)
        self.assertTrue(self.state.mark_delivered(conn_id, request.request_id))
        self.assertIsNone(self.state.handle_reply(conn_id, request.request_id, "done", "done"))
        (seen,) = self.state.snapshot(second)["requests"]
        self.assertEqual((seen["state"], seen["reply"]["text"]), ("answered", "done"))

    def test_ordinary_409s_are_untouched(self):
        bearer = activate_in_process(self.state, self.raw)
        with self.state.authorized(bearer):
            self.refused((409, Refusal.STALE_EPOCH), self.state.issue_ticket, SESSION_A, self.generation, "e" * 32)
            self.refused((409, Refusal.STALE_GENERATION), self.state.issue_ticket, SESSION_A,
                         self.generation + 1, self.state.epoch)


if __name__ == "__main__":
    unittest.main()
