import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from llm_switchboard.name_check import NameCheckUnavailable, check_name
from llm_switchboard.relocate import project_dir
from llm_switchboard.session_names import MAX_TITLE_LEN
from llm_switchboard.store import Store
from llm_switchboard.transcripts import summarize

from fake_codex import FakeCodexDaemon, thread

REPO = Path(__file__).resolve().parents[1]
A = "11111111-1111-1111-1111-111111111111"
B = "22222222-2222-2222-2222-222222222222"
C = "33333333-3333-3333-3333-333333333333"


class NameCheckTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Keep the socket path short even under macOS's long temp path.
        self.sock = self.home / "c.sock"
        self.work = self.home / "work"
        self.work.mkdir()
        self.projects = self.home / ".claude" / "projects"
        self.store = Store(self.home / ".config" / "llm-switchboard" / "sessions.json")

    def cli(self, title, *, cwd=None, codex=None, extra=()):
        env = {**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": "",
               "LLM_SWITCHBOARD_CODEX_SOCKET": str(codex) if codex else ""}
        return subprocess.run([sys.executable, "-m", "llm_switchboard", "name-check",
                               "--cwd", str(cwd or self.work), "--session", A, *extra],
                              cwd=REPO, env=env, input=title, text=True, capture_output=True, timeout=10)

    def transcript(self, sid, title, *, cwd=None):
        cwd = cwd or self.work
        directory = project_dir(self.projects, str(cwd))
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{sid}.jsonl"
        path.write_text(json.dumps({"cwd": str(cwd), "type": "custom-title", "customTitle": title},
                                   separators=(",", ":")) + "\n")
        return path

    def test_free_and_taken_claude_and_store_names(self):
        self.transcript(A, "Own title")
        self.transcript(B, "Another  Title")
        self.store.create(C, str(self.work), "Pending title")
        self.assertEqual(self.cli("OWN TITLE\n").returncode, 0)
        self.assertEqual(self.cli("Unused").returncode, 0)
        for title, named in (("Another title", "Another Title"), ("pending title", "Pending title")):
            answer = self.cli(title)
            self.assertEqual(answer.returncode, 3, answer.stderr)
            self.assertIn(f"already has a session named “{named}”; pick another name.", answer.stdout)
            self.assertEqual(answer.stderr, "")

    def test_skipped_and_unreadable_target_summaries_fail_closed(self):
        omitted = self.transcript(B, "Will be replaced")
        omitted.write_text("{}\n")
        answer = self.cli("Unused")
        self.assertEqual((answer.returncode, answer.stdout, answer.stderr), (4, "", "can't check the name right now\n"))
        omitted.unlink()
        omitted.symlink_to(self.home / "gone")
        self.assertEqual(self.cli("Unused").returncode, 4)

    def test_real_summary_error_is_not_swallowed_and_other_folders_do_not_block(self):
        x = self.transcript(B, "Sample")
        other = self.transcript(C, "Ignored", cwd=self.home / "other")
        other.write_text("{}")
        self.assertEqual(self.cli("New name").returncode, 0)

        def broken(path):
            if path == x:
                raise PermissionError("private path")
            return summarize(path)

        with patch("llm_switchboard.transcripts.summarize", side_effect=broken):
            with self.assertRaises(NameCheckUnavailable):
                check_name(str(self.work), A, "Sample", projects=self.projects, store=self.store)

    def test_newer_copy_in_another_project_has_the_picker_name(self):
        old = self.transcript(B, "Old title")
        fresh = self.transcript(B, "New title", cwd=self.home / "other")
        os.utime(old, (100, 100))
        os.utime(fresh, (200, 200))
        self.assertEqual(self.cli("Old title").returncode, 0)
        self.assertEqual(self.cli("New title", cwd=self.home / "other").returncode, 4)
        (self.home / "other").mkdir()
        self.assertEqual(self.cli("New title", cwd=self.home / "other").returncode, 3)

    def test_only_copy_outside_target_project_uses_recorded_cwd(self):
        for sid, title, preamble in ((B, "External title", ""),
                                     (C, "Late folder title", " " * (64 * 1024) + "\n")):
            with self.subTest(title=title):
                path = self.transcript(sid, title, cwd=self.home / "other")
                path.write_text(preamble + path.read_text().replace(str(self.home / "other"), str(self.work)))
                answer = self.cli(title)
                self.assertEqual(answer.returncode, 3, answer.stderr)
                self.assertIn(f"named “{title}”", answer.stdout)

    def test_reads_target_and_candidate_copies_but_not_unrelated_history(self):
        target = self.transcript(B, "Original name")
        moved = self.transcript(B, "Moved", cwd=self.home / "other")
        self.store.create(A, str(self.work), "Provisional name")
        saved = self.transcript(A, "Now elsewhere", cwd=self.home / "elsewhere")
        self.transcript(C, "Unrelated history", cwd=self.home / "unrelated")
        os.utime(target, (100, 100))
        os.utime(moved, (200, 200))
        with patch("llm_switchboard.transcripts.summarize", wraps=summarize) as read:
            check_name(str(self.work), C, "Original name", projects=self.projects, store=self.store)
            check_name(str(self.work), C, "Provisional name", projects=self.projects, store=self.store)
        self.assertEqual({call.args[0] for call in read.call_args_list}, {target, moved, saved})

    def test_codex_taken_and_catalog_failure(self):
        daemon = FakeCodexDaemon(self.sock, [thread(B, str(self.work), name="Codex title")])
        try:
            answer = self.cli("CODEX TITLE", codex=self.sock)
            self.assertEqual(answer.returncode, 3, answer.stderr)
            self.assertIn("Codex title", answer.stdout)
            self.assertEqual(self.cli("Not a Codex title", codex=self.sock).returncode, 0)
        finally:
            daemon.close()
        self.assertEqual(self.cli("Not a Codex title", codex=self.sock).returncode, 4)

    def test_cwd_must_exist_and_title_is_bounded_stdin_only(self):
        self.assertEqual(self.cli("Unused", cwd=self.home / "missing").returncode, 4)
        self.assertEqual(self.cli("Unused", cwd=".").returncode, 4)
        self.assertEqual(self.cli("x" * MAX_TITLE_LEN + "\n").returncode, 0)
        for invalid in ("", "\tTitle", "Name\nSecond", "é", "x" * (MAX_TITLE_LEN + 1)):
            self.assertEqual(self.cli(invalid).returncode, 4)
        answer = self.cli("", extra=("--title", "On argv"))
        self.assertEqual(answer.returncode, 2)
        self.assertEqual(answer.stdout, "")
