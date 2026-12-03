"""`GET /desk/api/sessions`: the kept sessions a paired tablet can enroll."""

import json
import logging
from pathlib import Path
import unittest
from unittest import mock

from desk_fixtures import SESSION_A, HubCase
from link_peer import MAC, MAC2

from llm_switchboard import paths
from llm_switchboard.desk import session_list
from llm_switchboard.desk.labels import SessionLabels
from llm_switchboard.desk.model import MAX_CANDIDATE_FOLDER, MAX_CANDIDATE_LABEL
from llm_switchboard.desk.refusals import Refusal

PATH = "/desk/api/sessions"
KEPT_1 = "11111111-0000-4000-8000-000000000001"
KEPT_2 = "22222222-0000-4000-8000-000000000002"
KEPT_3 = "33333333-0000-4000-8000-000000000003"
KEPT_4 = "44444444-0000-4000-8000-000000000004"
OFF = "99999999-0000-4000-8000-000000000009"


def record(updated_at=1.0, **fields) -> dict:
    return {"enabled": True, "name": "", "updated_at": updated_at, "cwd": "", "title": "", **fields}


class SessionsCase(HubCase):
    def setUp(self):
        super().setUp()
        self.store_file = self.home / "store" / "sessions.json"
        self.store_file.parent.mkdir()
        patched = mock.patch.object(paths, "STORE_FILE", self.store_file)
        patched.start()
        self.addCleanup(patched.stop)
        self.bearer = self.pair()

    def write_store(self, sessions: dict) -> None:
        self.store_file.write_text(json.dumps({"sessions": sessions}))

    def sessions(self) -> dict:
        status, _, body = self.call("GET", PATH, token=self.bearer)
        self.assertEqual(status, 200, body)
        return body

    def write_transcript(self, session_id, cwd, title=None, project="proj"):
        folder = self.home / ".claude" / "projects" / project
        folder.mkdir(parents=True, exist_ok=True)
        records = [{"type": "user", "sessionId": session_id, "cwd": str(cwd), "message": {"content": "hello"}}]
        if title:
            records.append({"type": "custom-title", "sessionId": session_id, "customTitle": title})
        (folder / f"{session_id}.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))


class RouteContentTest(SessionsCase):
    def test_only_kept_enabled_sessions_are_listed_newest_first_with_the_exact_shape(self):
        self.write_store({KEPT_1: record(1.0, title="old"), KEPT_2: record(3.0, title="new"),
                          OFF: {**record(9.0, title="off"), "enabled": False}})
        self.assertEqual(self.sessions(), {"sessions": [
            {"session_id": KEPT_2, "label": "new", "cwd": ""},
            {"session_id": KEPT_1, "label": "old", "cwd": ""}], "error": None})

    def test_enrolled_ids_on_any_host_and_conflicted_ids_are_left_out(self):
        self.write_store({SESSION_A: record(5.0), KEPT_1: record(4.0), KEPT_2: record(3.0), KEPT_3: record(2.0)})
        self.config.remote_enrolled_file.write_text(json.dumps({"hosts": {
            MAC: {KEPT_1: {"since": 1}, KEPT_3: {"since": 1}}, MAC2: {KEPT_3: {"since": 1}}}}))
        self.config.remote_enrolled_file.chmod(0o600)
        self.hub.refresh_files()
        self.assertEqual([s["session_id"] for s in self.sessions()["sessions"]], [KEPT_2])

    def test_a_missing_store_is_an_empty_list_without_an_error(self):
        self.assertEqual(self.sessions(), {"sessions": [], "error": None})

    def test_invalid_ids_and_malformed_records_are_skipped(self):
        self.write_store({"not-an-id": record(9.0), KEPT_1: "text", KEPT_2: record("late"), KEPT_3: record(2.0),
                          KEPT_4: record(1.0, title=7)})
        self.assertEqual([s["session_id"] for s in self.sessions()["sessions"]], [KEPT_3])

    def test_an_integer_too_large_for_a_float_rejects_its_record_not_the_request(self):
        self.store_file.write_text('{"sessions": {"%s": {"enabled": true, "updated_at": %s}, "%s": {"enabled": true, "updated_at": 2}}}'
                                   % (KEPT_1, "1" + "0" * 400, KEPT_2))
        self.assertEqual([s["session_id"] for s in self.sessions()["sessions"]], [KEPT_2])


class CapTest(unittest.TestCase):
    def test_the_cap_applies_before_any_label_is_read(self):
        ids = [f"{n:08x}-0000-4000-8000-000000000000" for n in range(1, 71)]
        asked = []

        class Spy(SessionLabels):
            def describe(self, session_id, claude_pid=None):
                asked.append(session_id)
                return super().describe(session_id, claude_pid)
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "sessions.json"
            store.write_text(json.dumps({"sessions": {sid: record(float(n)) for n, sid in enumerate(ids)}}))
            config = mock.Mock(home=Path(tmp), claude_sessions_dir=Path(tmp) / "none")
            with mock.patch.object(paths, "STORE_FILE", store):
                view = session_list.enrollable_sessions(set(), Spy(config))
        newest = list(reversed(ids))[:64]
        self.assertEqual([s["session_id"] for s in view["sessions"]], newest)
        self.assertEqual(sorted(asked), sorted(newest))


class LabelTest(SessionsCase):
    def test_a_renamed_and_moved_session_shows_its_current_transcript_title_and_folder(self):
        self.write_store({KEPT_1: record(1.0, title="created as", cwd="/old/place", name="alias")})
        self.write_transcript(KEPT_1, "/new/place", title="renamed")
        row = self.sessions()["sessions"][0]
        self.assertEqual((row["label"], row["cwd"]), ("renamed", "/new/place"))

    def test_a_session_with_no_transcript_uses_the_stores_title_and_folder_never_its_name(self):
        self.write_store({KEPT_1: record(2.0, title="fresh task", cwd="/work/fresh", name="alias"),
                          KEPT_2: record(1.0, cwd="/work/untitled", name="alias")})
        rows = {s["session_id"]: s for s in self.sessions()["sessions"]}
        self.assertEqual((rows[KEPT_1]["label"], rows[KEPT_1]["cwd"]), ("fresh task", "/work/fresh"))
        self.assertEqual((rows[KEPT_2]["label"], rows[KEPT_2]["cwd"]), ("untitled", "/work/untitled"))

    def test_strings_are_cut_to_the_candidate_limits(self):
        self.write_store({KEPT_1: record(title="t" * 500, cwd="/" + "d" * 500)})
        row = self.sessions()["sessions"][0]
        self.assertEqual((len(row["label"]), len(row["cwd"])), (MAX_CANDIDATE_LABEL, MAX_CANDIDATE_FOLDER))

    def test_a_lone_surrogate_is_replaced_not_a_500(self):
        self.store_file.write_text(
            '{"sessions": {"%s": {"enabled": true, "updated_at": 1, "title": "bad\\ud800name", "cwd": "/x\\udc00"}}}'
            % KEPT_1)
        row = self.sessions()["sessions"][0]
        self.assertEqual((row["label"], row["cwd"]), ("badname", "/x?"))

    def test_label_text_is_never_logged(self):
        self.write_store({KEPT_1: record(title="SECRET-TITLE", cwd="/SECRET-DIR")})
        with self.assertLogs("llm_switchboard.desk", level=logging.DEBUG) as logs:
            logging.getLogger("llm_switchboard.desk").debug("probe")
            self.sessions()
        self.assertNotIn("SECRET", "\n".join(logs.output))


class UnreadableStoreTest(SessionsCase):
    def test_unparseable_and_wrongly_shaped_stores_answer_an_empty_list_with_an_error(self):
        for name, text, error in (("not json", "{nope", session_list.STORE_INVALID),
                                  ("a list", "[]", session_list.STORE_INVALID),
                                  ("sessions a list", '{"sessions": []}', session_list.STORE_INVALID),
                                  ("too deep", "[" * 100 + "]" * 100, session_list.STORE_INVALID),
                                  ("not UTF-8", "\udc80", session_list.STORE_INVALID)):
            with self.subTest(name):
                self.store_file.write_bytes(text.encode("utf-8", "surrogateescape"))
                self.assertEqual(self.sessions(), {"sessions": [], "error": error})

    def test_an_unreadable_store_answers_an_empty_list_with_an_error(self):
        self.store_file.mkdir()
        self.assertEqual(self.sessions(), {"sessions": [], "error": session_list.STORE_UNREADABLE})

    def test_an_oversized_store_is_unreadable(self):
        self.store_file.write_bytes(b" " * (session_list.MAX_STORE_BYTES + 1))
        self.assertEqual(self.sessions()["error"], session_list.STORE_UNREADABLE)


class CredentialTest(SessionsCase):
    def test_the_stored_token_alone_is_refused_and_an_unknown_token_is_401(self):
        stored = self.pair_raw()
        self.assertEqual(self.call("GET", PATH, token=stored)[::2], (412, {"error": Refusal.STALE_PAGE}))
        self.assertEqual(self.call("GET", PATH, token="unknown")[::2], (401, {"error": Refusal.UNAUTHORIZED}))
        self.assertEqual(self.call("GET", PATH)[::2], (401, {"error": Refusal.UNAUTHORIZED}))

    def test_a_replaced_activation_is_refused_412(self):
        stored = self.pair_raw()
        first = self.activate(stored)
        self.activate(stored)
        self.assertEqual(self.call("GET", PATH, token=first)[::2], (412, {"error": Refusal.STALE_PAGE}))

    def test_the_bearer_is_checked_again_after_the_label_reads(self):
        stored = self.pair_raw()
        first = self.activate(stored)
        self.write_store({KEPT_1: record()})
        replace = lambda *a, **k: (self.activate(stored), ("x", ""))[1]  # noqa: E731
        with mock.patch.object(SessionLabels, "describe", replace):
            self.assertEqual(self.call("GET", PATH, token=first)[::2], (412, {"error": Refusal.STALE_PAGE}))

    def test_it_is_not_part_of_the_state_snapshot(self):
        self.write_store({KEPT_1: record(title="x")})
        status, _, view = self.call("GET", "/desk/api/state", token=self.bearer)
        self.assertEqual(status, 200)
        self.assertNotIn(KEPT_1, json.dumps(view))


class MalformedStoreTest(SessionsCase):
    def test_a_store_with_no_sessions_member_is_reported_not_shown_as_empty(self):
        self.store_file.write_text(json.dumps({"other": {}}))
        self.assertEqual(self.sessions(), {"sessions": [], "error": session_list.STORE_INVALID})
        self.write_store({})
        self.assertEqual(self.sessions(), {"sessions": [], "error": None})


class UnreadableTokenStoreTest(SessionsCase):
    def start_hub(self, **options):
        self.config.token_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config.token_file.write_text("{not json")
        return super().start_hub(**options)

    def setUp(self):
        # No pairing is possible while the token store is unreadable.
        HubCase.setUp(self)

    def test_an_unreadable_token_store_is_503(self):
        self.assertEqual(self.call("GET", PATH, token=f"{'a' * 43}.{'0' * 32}")[::2],
                         (503, {"error": Refusal.TOKEN_STORE_UNREADABLE}))


if __name__ == "__main__":
    unittest.main()
