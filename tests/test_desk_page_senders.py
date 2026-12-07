"""Structural: every call of the tablet page that sends or acknowledges
belongs to one of the four parts that answer a 412's decision
(page_retire.js): the tap compose (app.js), the conversation controller
(conversation.js), the startup view (startup.js) and the terminal commands
(terminal_commands.js), each with its own `unresolved`. A new fetch kind or
hub path fails here until it is classified, and a sending path used anywhere
else fails."""

import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "llm_switchboard" / "desk" / "static"

READS, CONTROL, LOCAL, SENDS = "reads", "control", "local", "sends"

# conversation_fetches.js's FETCH kinds.
FETCH_KINDS = {
    "snapshot": READS, "wake": LOCAL, "grant": CONTROL, "beat": CONTROL, "ticket": CONTROL, "send": SENDS,
}

# Every "/desk/api/..." literal in the page's scripts. "/desk/api/" alone is
# desk_hosts.js's prefix for the enrollment routes.
PATHS = {
    "/desk/api/state": READS, "/desk/api/sessions": READS, "/desk/api/startup": READS,
    "/desk/api/activation": CONTROL, "/desk/api/activate": CONTROL, "/desk/api/ticket": CONTROL,
    "/desk/api/clear": CONTROL, "/desk/api/conversation": CONTROL, "/desk/api/conversation/beat": CONTROL,
    "/desk/api/conversation/end": CONTROL, "/desk/api/": CONTROL,
    "/desk/api/send": SENDS, "/desk/api/startup/ack": SENDS,
    "/desk/api/command": SENDS, "/desk/api/command/op": CONTROL,
}

# The four senders and how each defines its part of the decision.
SENDERS = {
    "app.js": "function tapUnresolved(",
    "conversation.js": "unresolved: function",
    "startup.js": "unresolved: function",
    "terminal_commands.js": "unresolved: function",
}


def scripts():
    return {path.name: path.read_text() for path in sorted(STATIC.glob("*.js"))}


class PageSendersTest(unittest.TestCase):
    def test_every_fetch_kind_is_classified(self):
        source = (STATIC / "conversation_fetches.js").read_text()
        block = re.search(r"var FETCH = Object\.freeze\(\{(.*?)\}\);", source, re.S)
        self.assertIsNotNone(block, "conversation_fetches.js no longer declares FETCH")
        kinds = set(re.findall(r'"([a-z_]+)"', block.group(1)))
        self.assertEqual(kinds, set(FETCH_KINDS), "classify the new fetch kind here (and if it sends, "
                                                  "make conversation.js's unresolved() answer for it)")

    def test_every_hub_path_is_classified(self):
        for name, source in scripts().items():
            for path in re.findall(r'"(/desk/api/[A-Za-z0-9_/-]*)"', source):
                with self.subTest(file=name, path=path):
                    self.assertIn(path, PATHS, "classify the new hub path here")

    def test_sending_paths_belong_to_the_senders(self):
        sending = {path for path, kind in PATHS.items() if kind == SENDS}
        for name, source in scripts().items():
            used = sending & set(re.findall(r'"(/desk/api/[A-Za-z0-9_/-]*)"', source))
            with self.subTest(file=name):
                if used:
                    self.assertIn(name, SENDERS, f"{name} sends or acknowledges ({sorted(used)}) but is not "
                                                 "one of the parts a 412's decision asks")

    def test_each_sender_answers_for_itself_and_is_asked(self):
        sources = scripts()
        for name, marker in SENDERS.items():
            with self.subTest(file=name):
                self.assertIn(marker, sources[name])
        wiring = re.search(r"senders: \[(.*?)\]", sources["app.js"], re.S)
        self.assertIsNotNone(wiring, "app.js no longer hands page_retire.js its senders")
        for asked in ("tapUnresolved", "conv.unresolved", "startup.unresolved", "commands.unresolved"):
            self.assertIn(asked, wiring.group(1))


if __name__ == "__main__":
    unittest.main()
