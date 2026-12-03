"""The bearer fence over HTTPS against a running hub: the stored token
alone is refused on every protected route but `activation` and `activate`,
a replaced page's calls change nothing, and its long-poll is answered 412
at once."""

import threading
import time
import unittest

from desk_fixtures import SESSION_A, SESSION_C, ChannelClient, HubCase

from llm_switchboard.desk.http_server import POST_ROUTES, SESSIONS_PATH, STARTUP_PATH, STATE_PATH, Credential
from llm_switchboard.desk.protocol import MessageType
from llm_switchboard.desk.refusals import Refusal

STALE = {"error": Refusal.STALE_PAGE}


class BearerRoutesTest(HubCase):
    def test_the_stored_token_alone_is_refused_everywhere_but_activation_and_activate(self):
        stored = self.pair_raw()
        taking_the_token = {path for path, (_, kind) in POST_ROUTES.items() if kind is Credential.TOKEN}
        self.assertEqual(taking_the_token, {"/desk/api/activation", "/desk/api/activate"})
        for path, (_, kind) in POST_ROUTES.items():
            if kind is not Credential.BEARER:
                continue
            with self.subTest(path):
                status, _, body = self.call("POST", path, {}, token=stored)
                self.assertEqual((status, body), (412, STALE))
                status, _, body = self.call("POST", path, {}, token="unknown")
                self.assertEqual((status, body), (401, {"error": Refusal.UNAUTHORIZED}))
        for path in (STATE_PATH, f"{STATE_PATH}?after=0", STARTUP_PATH, SESSIONS_PATH):
            with self.subTest(path):
                status, _, body = self.call("GET", path, token=stored)
                self.assertEqual((status, body), (412, STALE))
        # Through both real routes, the same token reaches a protected snapshot.
        bearer = self.activate(stored)
        status, _, view = self.call("GET", STATE_PATH, token=bearer)
        self.assertEqual((status, view["epoch"]), (200, self.hub.epoch))
        # The two token routes refuse a bearer: it isn't a paired token.
        self.assertEqual(self.call("POST", "/desk/api/activation", {}, token=bearer)[::2],
                         (401, {"error": Refusal.UNAUTHORIZED}))

    def test_activate_over_https_answers_each_case(self):
        stored = self.pair_raw()
        prior = self.call("POST", "/desk/api/activation", {}, token=stored)[2]["prior"]
        build = self.hub.http.page_build
        cases = (
            ({"build": "old", "prior": prior}, 403, {"error": Refusal.PAGE_OUT_OF_DATE}),
            ({"build": build, "prior": prior + "0"}, 409, {"error": Refusal.ACTIVATION_RACED}),
            ({"build": build}, 409, {"error": Refusal.ACTIVATION_RACED}),
        )
        for body, status, answer in cases:
            with self.subTest(body):
                self.assertEqual(self.call("POST", "/desk/api/activate", body, token=stored)[::2], (status, answer))
        status, _, activated = self.call("POST", "/desk/api/activate", {"build": build, "prior": prior}, token=stored)
        self.assertEqual((status, set(activated)), (200, {"activation"}))
        self.assertEqual(self.call("POST", "/desk/api/activation", {}, token="unknown")[::2],
                         (401, {"error": Refusal.UNAUTHORIZED}))


class ReplacedPageTest(HubCase):
    def setUp(self):
        super().setUp()
        self.stored = self.pair_raw()
        self.first = self.activate(self.stored)

    def test_a_long_poll_is_answered_412_at_once_when_the_page_is_replaced(self):
        version = self.call("GET", STATE_PATH, token=self.first)[2]["version"]
        outcome = {}

        def poll():
            started = time.monotonic()
            outcome["answer"] = self.call("GET", f"{STATE_PATH}?after={version}", token=self.first)[::2]
            outcome["seconds"] = time.monotonic() - started
        poller = threading.Thread(target=poll, daemon=True)
        poller.start()
        time.sleep(0.2)
        self.activate(self.stored)
        poller.join(10)
        self.assertEqual(outcome["answer"], (412, STALE))
        self.assertLess(outcome["seconds"], self.long_poll_seconds)

    def test_calls_issued_under_the_first_page_change_nothing_after_the_second(self):
        client = ChannelClient(self.config.channel_socket, SESSION_A)
        self.addCleanup(client.close)
        kind, welcome = client.first
        self.assertIs(kind, MessageType.WELCOME)
        generation = welcome["generation"]
        ticket = self.call("POST", "/desk/api/ticket", {"session_id": SESSION_A, "generation": generation,
                                                         "epoch": self.hub.epoch}, token=self.first)[2]["ticket"]
        second = self.activate(self.stored)
        before = self.call("GET", STATE_PATH, token=second)[2]
        for path, body in (
            ("/desk/api/ticket", {"session_id": SESSION_A, "generation": generation, "epoch": self.hub.epoch}),
            ("/desk/api/send", {"ticket": ticket, "text": "hello there"}),
            ("/desk/api/conversation", {"session_id": SESSION_A, "generation": generation, "epoch": self.hub.epoch}),
            ("/desk/api/enroll", {"session_id": SESSION_C}),
            ("/desk/api/unenroll", {"session_id": SESSION_A}),
            ("/desk/api/clear", {"session_id": SESSION_A, "lock_id": "0" * 32}),
            ("/desk/api/startup/ack", {"session_id": SESSION_A, "digest": "0" * 64}),
        ):
            with self.subTest(path):
                self.assertEqual(self.call("POST", path, body, token=self.first)[::2], (412, STALE))
        after = self.call("GET", STATE_PATH, token=second)[2]
        self.assertEqual((after["version"], after["targets"], after["requests"]),
                         (before["version"], before["targets"], before["requests"]))
        self.assertIsNone(self.hub.state.status()["conversation"])
        # The unused ticket still serves the current page.
        status, _, sent = self.call("POST", "/desk/api/send", {"ticket": ticket, "text": "hello there"},
                                    token=second)
        self.assertEqual((status, sent.get("state")), (200, "handed_off"), sent)

    def test_ordinary_409s_are_untouched(self):
        status, _, body = self.call("POST", "/desk/api/ticket",
                                    {"session_id": SESSION_A, "generation": 1, "epoch": "e" * 32}, token=self.first)
        self.assertEqual((status, body), (409, {"error": Refusal.STALE_EPOCH}))


if __name__ == "__main__":
    unittest.main()
