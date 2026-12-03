"""Pairings on disk through `HubState`'s public methods: a store that can't
be read at start, an issue that writes before it answers, a revoke that
always writes, and pairings that outlive the hub run (docs/voice-desk.md,
"Pairing")."""

import hashlib
import secrets
import threading
import unittest
from unittest.mock import patch

from desk_fixtures import Clock, activate_in_process, desk_config, make_home, pair_in_process, wait_until

from llm_switchboard.desk import durable_write
from llm_switchboard.desk.hub_state import HubState
from llm_switchboard.desk.locks import LockStore
from llm_switchboard.desk.model import DeskError, Revoked, Token, TokenStoreError
from llm_switchboard.desk.refusals import Refusal
from llm_switchboard.desk.token_store import TokenStore


class RecordingStore(TokenStore):
    """The real store, with each write's token ids recorded and an optional failure."""

    def __init__(self, path):
        super().__init__(path)
        self.writes: list[list[str]] = []
        self.fail = False

    def write(self, tokens):
        self.writes.append([t.token_id for t in tokens])
        if self.fail:
            raise TokenStoreError("token file unwritable")
        super().write(tokens)


class PersistenceCase(unittest.TestCase):
    def setUp(self):
        self.config = desk_config(make_home(self))
        self.clock = Clock()
        self.store = RecordingStore(self.config.token_file)

    def new_state(self, store=None) -> HubState:
        return HubState(LockStore(self.config.lock_file), token_store=store or self.store, now=self.clock,
                        elapsed=self.clock, token_bytes=secrets.token_bytes)

    def assertRefused(self, status, reason, call, *args):
        with self.assertRaises(DeskError) as caught:
            call(*args)
        self.assertEqual((caught.exception.status, caught.exception.reason), (status, reason))

    def start(self, state):
        secret = secrets.token_hex(32)
        return secret, state.pair_start(hashlib.sha256(secret.encode()).hexdigest())

    def ids(self, state) -> list[str]:
        return [t["token_id"] for t in state.status()["tokens"]]

    def file_ids(self) -> list[str]:
        return [t.token_id for t in TokenStore(self.config.token_file).load()]

    @staticmethod
    def token_id(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()[:8]


class UnreadableAtStartTest(PersistenceCase):
    def setUp(self):
        super().setUp()
        # Paired in an earlier run, then the file went bad.
        earlier = self.new_state(TokenStore(self.config.token_file))
        self.token = pair_in_process(earlier)
        self.config.token_file.write_text("{not json")
        self.state = self.new_state()

    def test_every_token_and_pairing_call_is_503_never_401_and_nothing_is_issued(self):
        unreadable = (503, Refusal.TOKEN_STORE_UNREADABLE)
        for name, call in {
            "the stored token": lambda: self.state.check_token(self.token),
            "an unknown token": lambda: self.state.check_token("unknown"),
            "a bearer": lambda: self.state.resolve_bearer(f"{self.token}.{'0' * 32}"),
            "activation": lambda: self.state.activation(self.token),
            "activate": lambda: self.state.activate(self.token, True, f"{self.state.epoch}.0"),
            "pair start": lambda: self.start(self.state),
            "pair confirm": lambda: self.state.pair_confirm("ABC-DEF"),
            "pair claim": lambda: self.state.pair_claim("0" * 32, "0" * 64),
            "snapshot": lambda: self.state.snapshot(f"{self.token}.{'0' * 32}"),
            "a targeted revoke": lambda: self.state.revoke(self.token_id(self.token)),
        }.items():
            with self.subTest(name):
                with self.assertRaises(DeskError) as caught:
                    call()
                self.assertEqual((caught.exception.status, caught.exception.reason), unreadable)
        self.assertEqual(self.store.writes, [])
        status = self.state.status()
        self.assertEqual((status["tokens"], status["pending_pairings"]), ([], 0))
        self.assertTrue(status["token_store_error"])

    def test_the_running_hub_never_reads_the_file_again(self):
        # The old file made readable again, naming the token, admits nobody in this run.
        TokenStore(self.config.token_file).write(
            [Token(self.token_id(self.token), hashlib.sha256(self.token.encode()).hexdigest(), 1)])
        self.assertRefused(503, Refusal.TOKEN_STORE_UNREADABLE, self.state.check_token, self.token)
        self.assertRefused(503, Refusal.TOKEN_STORE_UNREADABLE, self.state.activation, self.token)
        # A new hub run reads it.
        later = self.new_state()
        self.assertTrue(later.authenticate(activate_in_process(later, self.token)))

    def test_revoke_all_makes_it_known_and_empty(self):
        self.assertEqual(self.state.revoke(), Revoked(0, settled=True, stored=True))
        self.assertEqual(self.store.writes, [[]])
        self.assertEqual(self.file_ids(), [])
        self.assertRefused(401, Refusal.UNAUTHORIZED, self.state.check_token, self.token)
        self.assertIsNone(self.state.status()["token_store_error"])
        self.assertTrue(pair_in_process(self.state))

    def test_revoke_all_makes_it_known_and_empty_even_when_its_write_fails(self):
        self.store.fail = True
        self.assertEqual(self.state.revoke(), Revoked(0, settled=True, stored=False))
        # Known now: an old token is unknown (401), not unreadable (503).
        self.assertRefused(401, Refusal.UNAUTHORIZED, self.state.check_token, self.token)
        self.assertEqual(self.state.status()["token_store_error"], "token file unwritable")


class IssueTest(PersistenceCase):
    def test_a_failed_write_refuses_the_claim_and_leaves_the_pairing_claimable(self):
        state = self.new_state()
        secret, started = self.start(state)
        state.pair_confirm(started["code"])
        self.store.fail = True
        self.assertRefused(503, Refusal.TOKEN_STORE_ERROR, state.pair_claim, started["pair_id"], secret)
        status = state.status()
        self.assertEqual((status["tokens"], status["pending_pairings"]), ([], 1))
        self.assertEqual(status["token_store_error"], "token file unwritable")
        self.assertFalse(self.config.token_file.exists())
        # The page's next claim poll, once the disk recovers.
        self.store.fail = False
        token = state.pair_claim(started["pair_id"], secret)["token"]
        self.assertEqual(self.ids(state), [self.token_id(token)])
        self.assertEqual(self.file_ids(), [self.token_id(token)])
        self.assertIsNone(state.status()["token_store_error"])

    def test_the_new_set_is_written_before_the_token_is_in_memory(self):
        seen = []

        class Watching(RecordingStore):
            def write(inner, tokens):
                # The issuing thread holds the (reentrant) mutex: what is paired at the write.
                seen.append((len(tokens), state.status()["tokens"]))
                super().write(tokens)
        state = self.new_state(Watching(self.config.token_file))
        token = pair_in_process(state)
        self.assertEqual(seen, [(1, [])])
        self.assertEqual(self.ids(state), [self.token_id(token)])

    def test_a_directory_fsync_failure_then_a_new_hub_and_a_revoke_by_unmatched_id_still_writes(self):
        state = self.new_state()
        secret, started = self.start(state)
        state.pair_confirm(started["code"])
        original = durable_write._fsync_dir

        def fail_once(directory):
            durable_write._fsync_dir = original
            raise OSError("directory fsync failed")
        with patch.object(durable_write, "_fsync_dir", fail_once):
            self.assertRefused(503, Refusal.TOKEN_STORE_ERROR, state.pair_claim, started["pair_id"], secret)
        # The replace happened: the file names a token no page holds.
        (orphan,) = self.file_ids()
        self.assertEqual(self.ids(state), [])
        later = self.new_state()
        self.assertEqual(self.ids(later), [orphan])
        self.store.writes.clear()
        self.assertEqual(later.revoke("zzzzzzzz"), Revoked(0, settled=True, stored=True))
        self.assertEqual(self.store.writes, [[orphan]])
        self.assertEqual(later.revoke(orphan), Revoked(1, settled=True, stored=True))
        self.assertEqual(self.file_ids(), [])


class RevokeTest(PersistenceCase):
    def setUp(self):
        super().setUp()
        self.state = self.new_state()

    def test_revoke_all_cancels_a_confirmed_pairing(self):
        secret, started = self.start(self.state)
        self.state.pair_confirm(started["code"])
        self.state.revoke()
        self.assertRefused(404, Refusal.NO_SUCH_PAIRING, self.state.pair_claim, started["pair_id"], secret)
        self.assertEqual(self.ids(self.state), [])

    def test_a_targeted_revoke_writes_the_remaining_set(self):
        first, second = pair_in_process(self.state), pair_in_process(self.state)
        self.store.writes.clear()
        self.assertEqual(self.state.revoke(self.token_id(first)), Revoked(1, settled=True, stored=True))
        self.assertEqual(self.store.writes, [[self.token_id(second)]])
        self.assertEqual(self.file_ids(), [self.token_id(second)])

    def test_a_write_failure_and_an_unsettled_acknowledgement_are_both_reported(self):
        bearer = activate_in_process(self.state, pair_in_process(self.state))
        self.state.revoke_wait_seconds = 0.2
        self.store.fail = True
        with self.state.token_in_use(bearer):
            self.assertEqual(self.state.revoke(), Revoked(1, settled=False, stored=False))
        # Gone from memory whatever the disk did.
        self.assertFalse(self.state.authenticate(bearer))

    def test_a_second_revoke_during_the_first_ones_wait_cannot_write_a_stale_set(self):
        tokens = [pair_in_process(self.state) for _ in range(3)]
        ids = [self.token_id(t) for t in tokens]
        first = activate_in_process(self.state, tokens[0])
        self.state.revoke_wait_seconds = 10
        results = {}
        entered, release = threading.Event(), threading.Event()

        def hold_an_acknowledgement():
            with self.state.token_in_use(first):
                entered.set()
                release.wait(10)
        holder = threading.Thread(target=hold_an_acknowledgement, daemon=True)
        holder.start()
        self.assertTrue(entered.wait(5))
        revoker = threading.Thread(target=lambda: results.update(first=self.state.revoke(ids[0])), daemon=True)
        revoker.start()
        wait_until(lambda: ids[0] not in self.ids(self.state))
        # The first revoke waits for the acknowledgement; the second runs meanwhile.
        self.assertEqual(self.state.revoke(ids[1]), Revoked(1, settled=True, stored=True))
        self.assertNotIn("first", results)
        self.assertEqual(self.file_ids(), [ids[2]])
        release.set()
        revoker.join(10)
        holder.join(10)
        self.assertEqual(results["first"], Revoked(1, settled=True, stored=True))
        # No write after the wait: the file is still the second revoke's set.
        self.assertEqual(self.file_ids(), [ids[2]])
        self.assertEqual(self.store.writes[-2:], [[ids[1], ids[2]], [ids[2]]])

    def test_a_token_survives_a_new_hub_state_and_a_revoked_one_does_not(self):
        kept, revoked = pair_in_process(self.state), pair_in_process(self.state)
        self.state.revoke(self.token_id(revoked))
        later = self.new_state()
        self.assertTrue(later.authenticate(activate_in_process(later, kept)))
        self.assertRefused(401, Refusal.UNAUTHORIZED, later.check_token, revoked)
        self.assertEqual(self.ids(later), [self.token_id(kept)])


if __name__ == "__main__":
    unittest.main()
