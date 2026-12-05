"""Pi launch exclusion through state entry points and the actual durable lock file."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
import threading

from desk_fixtures import FakeIdentity, SESSION_A as A, SESSION_B as B, SESSION_C as C, token_for
from test_desk_conversation_hub import TimedLockStore
from test_desk_state import StateCase, identity
from llm_switchboard.desk.grants import GRANT_TTL_SECONDS
from llm_switchboard.desk.locks import LockStore, inspect_lock_file
from llm_switchboard.desk.model import ChannelProcess, DeskError, LockStoreError, ReplyRefusal
from llm_switchboard.desk.refusals import Refusal
from llm_switchboard.desk.remote_enrollment import enroll_offline


@dataclass(frozen=True)
class Temporary(FakeIdentity):
    launch_id: str


def successor(sid, pid=200, root=A):
    return Temporary(pid, "1", pid + 1, "2", sid, root)


class SlowWriteTest(StateCase):
    def test_second_clear_during_slow_fsync_and_expiring_voice_lease(self):
        store = TimedLockStore(self.config.lock_file)
        state = self.new_state(store)
        state.set_enrollment({A: "pi", B: "pi", C: "pi"})
        state.set_voice_enabled(True)
        token = token_for(state)
        gen = state.register(1, B, successor(B))
        grant = state.grant_conversation(token, B, gen, state.epoch)["grant"]
        pending = state.begin_send(self.ticket(state, B, gen), "voice", token, "voice", grant)
        persisted, release, switching = threading.Event(), threading.Event(), threading.Event()

        def slow_add():
            persisted.set()
            self.assertTrue(release.wait(5))
            self.clock.advance(GRANT_TTL_SECONDS)

        def switch():
            switching.set()
            state.drop_registration(1)
            gen_c = state.register(2, C, successor(C))
            self.assertRefused(409, Refusal.BUSY, self.ticket, state, C, gen_c)
            return gen_c

        store.after_add = slow_add
        with ThreadPoolExecutor(max_workers=2) as pool:
            handoff = pool.submit(state.hand_off, pending.request_id)
            try:
                self.assertTrue(persisted.wait(5))
                switched = pool.submit(switch)
                self.assertTrue(switching.wait(5))
                self.assertFalse(switched.done())
            finally:
                release.set()
            self.assertRefused(409, Refusal.GRANT_NOT_CURRENT, handoff.result, 5)
            gen_c = switched.result(5)
        self.assertEqual(state.request_state(pending.request_id), "expired")
        self.assertEqual(self.target(state, C)["blocked_by_session_id"], B)
        [lock] = inspect_lock_file(self.config.lock_file)
        self.assertEqual((lock.session_id, lock.launch_id), (B, A))
        state.clear_lock(B, lock.lock_id)  # the retired grant refused handoff before any event write
        self.assertTrue(self.ticket(state, C, gen_c))


class LaunchFenceTest(StateCase):
    def setUp(self):
        super().setUp()
        self.state.set_enrollment({A: "pi", B: "pi", C: "pi"})
        self.state.set_voice_enabled(True)
        self.token = token_for(self.state)

    def register(self, conn, sid, *, temporary=True):
        return self.state.register(conn, sid, successor(sid) if temporary else identity(sid))

    def pending(self, sid, gen):
        return self.state.begin_send(self.ticket(self.state, sid, gen), "fresh text", self.token)

    def test_parallel_admission_claims_a_launch_once_and_does_not_replace_the_winner(self):
        barrier = threading.Barrier(3)
        results = {}

        def admit(conn, sid):
            barrier.wait(5)
            try:
                results[sid] = self.register(conn, sid, temporary=sid != A)
            except DeskError as exc:
                results[sid] = exc.reason

        threads = [threading.Thread(target=admit, args=(n, sid)) for n, sid in enumerate((A, B), start=1)]
        for thread in threads:
            thread.start()
        barrier.wait(5)
        for thread in threads:
            thread.join(5)
        [r] = self.state.registrations()
        self.assertEqual(results, {r.session_id: r.generation, (B if r.session_id == A else A): Refusal.AMBIGUOUS})
        self.assertTrue(self.ticket(self.state, r.session_id, r.generation))

    def test_same_destination_is_ambiguous_even_when_only_one_is_temporary(self):
        first = self.register(1, B)
        self.register(2, B, temporary=False)
        self.assertEqual(self.target(self.state, B)["registration"], "ambiguous")
        self.assertEqual(self.target(self.state, B)["launch_id"], A)
        self.assertRefused(409, Refusal.AMBIGUOUS, self.ticket, self.state, B, first)
        self.assertRefused(409, Refusal.AMBIGUOUS, self.state.register, 3, A, identity(A))
        self.state.drop_registration(1)
        self.assertNotIn("launch_id", self.target(self.state, B))
        self.assertTrue(self.register(3, A, temporary=False))

    def test_two_distinct_kept_launches_for_one_destination_disclose_both_dependencies(self):
        first = self.state.register(2, B, successor(B, root=C))
        self.register(3, B)
        row = self.target(self.state, B)
        self.assertEqual((row["launch_ids"], row["registration"]), ([A, C], "ambiguous"))
        self.assertNotIn("launch_id", row)
        self.assertRefused(409, Refusal.AMBIGUOUS, self.ticket, self.state, B, first)
        for root in (A, C):
            self.assertRefused(409, Refusal.DEPENDENTS_CHANGED, self.state.check_page_unenroll, root, [])
            self.state.check_page_unenroll(root, [B])
        self.state.drop_registration(2)
        self.assertEqual(self.target(self.state, B)["launch_id"], A)
        self.assertNotIn("launch_ids", self.target(self.state, B))

    def test_bad_or_remote_root_does_not_publish_a_registration(self):
        for root, host in ((B, "pi"), ("bad", "pi"), ([], "pi"), (A, "mac")):
            with self.subTest(root=root, host=host), self.assertRaises(DeskError):
                self.state.register(1, B, successor(B, root=root), host=host)
        self.assertEqual(self.state.registrations(), [])

    def test_current_and_root_must_each_be_exclusively_enrolled_at_admission(self):
        for sid, other in ((A, B), (B, A)):
            for view, conflicts in (({other: "pi"}, ()), ({other: "pi", sid: "mac"}, ()), ({other: "pi"}, (sid,))):
                with self.subTest(sid=sid, view=view, conflicts=conflicts):
                    self.state.set_enrollment(view, conflicts)
                    with self.assertRaises(DeskError):
                        self.register(4, B)
                    self.assertFalse(self.state.registrations())

    def test_pending_and_handoff_are_reserved_and_never_follow_a_switch_in_either_direction(self):
        for first, second in ((A, B), (B, A)):
            with self.subTest(first=first):
                gen = self.register(1, first, temporary=first == B)
                ticket = self.ticket(self.state, first, gen)
                grant = self.state.grant_conversation(self.token, first, gen, self.state.epoch)["grant"]
                pending = self.pending(first, gen)
                if first == B:
                    root = self.target(self.state, A)
                    self.assertEqual(root["blocked_by_session_id"], B)
                    self.assertIsNone(root["lock"])
                with self.assertRaises(DeskError):
                    self.register(2, second, temporary=second == B)
                self.state.drop_registration(1)
                new_gen = self.register(2, second, temporary=second == B)
                self.assertRefused(409, Refusal.REQUEST_NOT_PENDING, self.state.hand_off, pending.request_id)
                self.assertRefused(409, Refusal.NOT_REGISTERED, self.state.begin_send, ticket, "old", self.token)
                fresh = self.ticket(self.state, second, new_gen)
                self.assertRefused(409, Refusal.GRANT_WRONG_TARGET, self.state.begin_send,
                                   fresh, "stale voice", self.token, "voice", grant)
                self.assertRefused(409, Refusal.TARGET_CHANGED, self.state.beat_grant, self.token, grant)
                new = self.state.begin_send(fresh, "new text", self.token)
                self.assertEqual(self.state.hand_off(new.request_id)[0], 2)
                self.assertIsNone(self.state.handle_reply(2, new.request_id, "fresh answer", ""))
                self.assertEqual(self.state.handle_reply(2, pending.request_id, "stale", ""), ReplyRefusal.WRONG_CONNECTION)
                self.state.drop_registration(2)

    def test_handed_off_root_fences_successor_before_write_finishes_and_across_restart(self):
        gen = self.register(1, A, temporary=False)
        sent = self.pending(A, gen)
        self.state.hand_off(sent.request_id)
        self.state.drop_registration(1)  # writer hasn't returned to the hub yet
        for state in (self.state, self.new_state()):
            gen_b = state.register(2, B, successor(B))
            row = self.target(state, B)
            self.assertEqual((row["blocked_by_session_id"], row["lock"], row["launch_id"]), (A, None, A))
            self.assertRefused(409, Refusal.BUSY, self.ticket, state, B, gen_b)
            if state is self.state:
                self.assertRefused(409, Refusal.BUSY, state.grant_conversation, self.token, B, gen_b, state.epoch)
                state.finish_write(sent.request_id, False, attempted=True)
            lock_id = self.target(state, A)["lock"]["lock_id"]
            self.assertRefused(409, Refusal.NO_LOCK, state.clear_lock, B, lock_id)
            self.assertRefused(409, Refusal.CHANNEL_STILL_RUNNING, state.clear_lock, A, lock_id,
                               lambda pid, start: ChannelProcess.RUNNING)
            self.assertEqual(state.handle_reply(2, sent.request_id, "stale", ""), ReplyRefusal.WRONG_CONNECTION
                             if state is self.state else ReplyRefusal.UNKNOWN_REQUEST)

    def test_successor_lock_survives_restart_fences_root_and_second_clear_but_not_unrelated_id(self):
        gen = self.register(2, B)
        sent = self.pending(B, gen)
        self.state.hand_off(sent.request_id)
        state = self.new_state()
        state.set_enrollment({A: "pi", B: "pi", C: "pi"})
        [lock] = inspect_lock_file(self.config.lock_file)
        self.assertEqual((lock.session_id, lock.launch_id), (B, A))
        original = self.config.lock_file.read_bytes()
        gen_root = state.register(1, A, identity(A))
        self.assertRefused(409, Refusal.BUSY, self.ticket, state, A, gen_root)
        state.drop_registration(1)
        self.assertTrue(self.ticket(state, C, state.register(2, C, identity(C))))
        state.drop_registration(2)
        gen_c = state.register(3, C, successor(C))
        self.assertEqual(self.target(state, C)["blocked_by_session_id"], B)
        self.assertRefused(409, Refusal.BUSY, self.ticket, state, C, gen_c)
        self.assertEqual(original, self.config.lock_file.read_bytes())
        self.assertTrue(state.held_by_other_host(A, "mac"))
        self.assertRefused(409, Refusal.ENROLLED_ON_ANOTHER_HOST, enroll_offline, self.config, "mac", A, self.clock())
        asked = []
        state.clear_lock(B, lock.lock_id, lambda pid, start: asked.append((pid, start)) or ChannelProcess.GONE)
        self.assertEqual(asked, [(200, "1")])
        self.assertTrue(self.ticket(state, C, gen_c))
        self.assertNotIn("blocked_by_session_id", self.target(state, C))

    def test_lost_exclusivity_after_ticket_or_begin_and_before_reply(self):
        gen = self.register(2, B)
        for sid in (A, B):
            with self.subTest(sid=sid):
                ticket = self.ticket(self.state, B, gen)
                self.state.set_enrollment({B if sid == A else A: "pi"}, {sid})
                self.assertRefused(409, Refusal.ENROLLED_ON_TWO_HOSTS, self.state.begin_send, ticket, "hi", self.token)
                self.state.set_enrollment({A: "pi", B: "pi"})
                pending = self.state.begin_send(ticket, "hi", self.token)
                self.state.set_enrollment({B if sid == A else A: "pi"}, {sid})
                self.assertRefused(409, Refusal.ENROLLED_ON_TWO_HOSTS, self.state.hand_off, pending.request_id)
                self.assertEqual(self.lock_file_ids(), [])
                self.state.set_enrollment({A: "pi", B: "pi"})
        sent = self.pending(B, gen)
        self.state.hand_off(sent.request_id)
        self.state.set_enrollment({B: "pi"})
        self.assertEqual(self.state.handle_reply(2, sent.request_id, "reply", ""), ReplyRefusal.SESSION_CHANGED)
        self.assertTrue(self.lock_file_ids())

    def test_invalid_persisted_root_refuses_the_entire_file_and_every_send(self):
        gen = self.register(2, B)
        req = self.pending(B, gen)
        self.state.hand_off(req.request_id)
        [lock] = inspect_lock_file(self.config.lock_file)
        payload = json.loads(self.config.lock_file.read_bytes())
        for bad in (None, B, "bad", 7, [A]):
            with self.subTest(root=bad):
                payload["locks"][0]["launch_id"] = bad
                self.config.lock_file.write_text(json.dumps(payload))
                state = self.new_state()
                self.assertIn("lock file corrupt", state.snapshot()["lock_store_error"])
                gen = state.register(1, A, identity(A))
                with self.assertRaises(DeskError) as refusal:
                    self.ticket(state, A, gen)
                self.assertEqual(refusal.exception.status, 503)
                with self.assertRaises(LockStoreError):
                    inspect_lock_file(self.config.lock_file)
        # Even a valid remote record can't smuggle a launch root through either boundary.
        remote = replace(lock, host="mac", link_key="SHA256:" + "a" * 43, machine="0" * 32)
        with self.assertRaises(LockStoreError):
            LockStore(self.config.lock_file).add(remote)
        self.config.lock_file.write_text(json.dumps({"version": 1, "locks": [{**remote.to_json(), "launch_id": A}]}))
        with self.assertRaises(LockStoreError):
            inspect_lock_file(self.config.lock_file)
