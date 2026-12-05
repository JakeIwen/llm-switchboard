"""The page's dependent precondition, ownership read failures and immediate Pi channel retirement."""

import json
import socket

from desk_fixtures import HubCase, SESSION_A as A, SESSION_B as B, SESSION_C as C
from test_desk_recovery_fences import successor
from llm_switchboard.desk.hub import ChannelConnection
from llm_switchboard.desk.model import DeskError, MAX_ENROLLED
from llm_switchboard.desk.refusals import Refusal


class RecoveryEnrollmentTest(HubCase):
    def register_verified(self):
        """Inject at the verified-channel boundary; use a real socket to observe the drop."""
        channel, observer = socket.socketpair()
        self.addCleanup(observer.close)
        self.addCleanup(channel.close)
        observer.settimeout(2)
        connection = self.hub.attach_connection(lambda conn: ChannelConnection(conn, channel, B))
        generation = self.hub.state.register(connection.conn_id, B, successor(B))
        return observer, generation

    def unenroll(self, **fields):
        return self.call("POST", "/desk/api/unenroll", {"session_id": A, **fields}, token=self.token)

    def test_page_requires_current_sorted_dependents_before_dropping_current_conversation(self):
        self.assertEqual(self.hub.state_view()["pi_enrollment_cap"], MAX_ENROLLED)
        observer, gen = self.register_verified()
        self.assertEqual(self.target(B)["launch_id"], A)
        ticket = self.hub.ticket({"session_id": B, "generation": gen, "epoch": self.hub.epoch}, self.token)
        for fields in ({}, {"dependents": []}, {"dependents": None}, {"dependents": [C]},
                       {"dependents": [B, B]}, {"dependents": B}):
            with self.subTest(fields=fields):
                status, _, body = self.unenroll(**fields)
                self.assertEqual((status, body), (409, {"error": Refusal.DEPENDENTS_CHANGED}))
                self.assertTrue(self.hub.enrolled_on_pi(A))
                self.assertEqual(self.target(B)["generation"], gen)
        self.assertEqual(self.unenroll(dependents=[B])[0], 200)
        self.assertEqual(observer.recv(1), b"")
        self.assertEqual(self.hub.state.registrations(), [])
        self.assertTrue(self.hub.enrolled_on_pi(B))
        self.assertFalse(self.hub.enrolled_on_pi(A))
        self.assertEqual(self.hub.handle_operator({"op": "enroll", "session_id": A})["ok"], True)
        self.assertEqual(self.unenroll(dependents=[B])[0], 409)  # the shown B went away
        with self.assertRaises(DeskError):
            self.hub.send({**ticket, "text": "old ticket"}, self.token)

    def test_operator_unenroll_drops_the_dependent_without_a_page_confirmation(self):
        observer, _ = self.register_verified()
        result = self.hub.handle_operator({"op": "unenroll", "session_id": A})
        self.assertTrue(result["ok"] and result["changed"])
        self.assertEqual(observer.recv(1), b"")
        self.assertEqual(self.target(B)["registration"], "none")
        self.assertNotIn("launch_id", self.target(B))

    def test_successor_handoff_rereads_exclusivity_after_ticket_without_housekeeping(self):
        observer, gen = self.register_verified()
        ticket = self.hub.ticket({"session_id": B, "generation": gen, "epoch": self.hub.epoch}, self.token)
        self.config.remote_enrolled_file.write_text("{")
        status, _, answer = self.call("POST", "/desk/api/send", {"ticket": ticket["ticket"], "text": "fresh"},
                                      token=self.token)
        self.assertEqual((status, answer["error"]), (503, Refusal.RECOVERY_OWNERS_UNKNOWN))
        self.assertEqual(self.hub.state_view()["requests"][0]["state"], "expired")
        self.assertIsNone(self.target(B)["lock"])
        observer.setblocking(False)
        with self.assertRaises(BlockingIOError):
            observer.recv(1)

    def test_recovery_ownership_needs_both_readable_files(self):
        state = self.hub.state
        _, gen = self.register_verified()
        state.set_voice_enabled(True)
        grant = state.grant_conversation(self.token, B, gen, state.epoch)["grant"]
        ticket = state.issue_ticket(B, gen, state.epoch)["ticket"]
        request = state.begin_send(ticket, "fresh", self.token)
        remote = self.config.remote_enrolled_file
        # A non-regular file is unreadable even when tests run as root.
        remote.mkdir()
        self.hub.refresh_files()
        self.assertTrue(self.hub.enrolled_on_pi(A))  # unchanged for ordinary Pi
        self.assertFalse(state.recovery_root_enrolled(A))
        for call, args in ((state.issue_ticket, (B, gen, state.epoch)), (state.beat_grant, (self.token, grant)),
                           (state.hand_off, (request.request_id,))):
            with self.assertRaises(DeskError) as refused:
                call(*args)
            self.assertEqual((refused.exception.status, refused.exception.reason), (503, Refusal.RECOVERY_OWNERS_UNKNOWN))
        self.assertEqual(state.request_state(request.request_id), "expired")
        self.assertIsNone(self.target(B)["lock"])
        remote.rmdir()
        for payload, known in (("{", False), (json.dumps({"bogus": {}}), False), ("{}", True), (None, True)):
            with self.subTest(payload=payload):
                if payload is None:
                    remote.unlink()
                else:
                    remote.write_text(payload)
                self.hub.refresh_files()
                self.assertEqual(state.recovery_root_enrolled(A), known)
                self.assertTrue(self.hub.enrolled_on_pi(A))
                if known:
                    self.assertTrue(state.issue_ticket(B, gen, state.epoch))
                else:
                    with self.assertRaises(DeskError):
                        state.issue_ticket(B, gen, state.epoch)
        self.config.enrolled_file.write_text("{")
        self.hub.refresh_files()
        self.assertFalse(state.recovery_root_enrolled(A))
        self.assertFalse(self.hub.enrolled_on_pi(A))
