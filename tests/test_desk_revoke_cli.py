"""`llm-switchboard desk revoke`, `desk pair` and `desk status` as separate
processes, for the pairings on disk: the offline edit under the run lock's
probe when no hub listens, a lost answer that edits nothing, the retry text
that keeps `--token`, the cap, and the status shape."""

import hashlib
import json
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from desk_fixtures import HubCase, activate_in_process, desk_config, make_home, pair_in_process, run_desk_cli

from llm_switchboard.desk.cli import EXIT_REFUSED, EXIT_UNKNOWN
from llm_switchboard.desk.model import MAX_TOKENS, TOKEN_ID_LENGTH, Token, TokenStoreError
from llm_switchboard.desk.refusals import Refusal
from llm_switchboard.desk.run_lock import probe
from llm_switchboard.desk.token_revoke import BAD_TOKEN_ID_MESSAGE, OFFLINE_NOT_CONFIRMED
from llm_switchboard.desk.token_store import TokenStore

_HEX64 = re.compile(r"[0-9a-f]{64}")


def made_up(n: int) -> Token:
    digest = hashlib.sha256(f"made-up token {n}".encode()).hexdigest()
    return Token(digest[:TOKEN_ID_LENGTH], digest, 1_700_000_000 + n)


class OfflineRevokeTest(unittest.TestCase):
    """No hub listens: `HubAbsent`, so the command edits the file itself."""

    def setUp(self):
        self.home = make_home(self)
        self.config = desk_config(self.home)
        self.store = TokenStore(self.config.token_file)
        self.tokens = [made_up(1), made_up(2)]
        self.store.write(self.tokens)

    def revoke(self, *args):
        return run_desk_cli(self.home, "revoke", *args)

    def test_with_the_probe_held_it_edits_the_file_and_prints_its_path(self):
        result = self.revoke("--token", self.tokens[0].token_id)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout.strip(), f"{self.store.path}: removed 1 of 2 pairings (no hub running)")
        self.assertEqual(self.store.load(), self.tokens[1:])
        result = self.revoke("--token", "00000000")
        self.assertEqual(result.stdout.strip(), f"{self.store.path}: removed 0 of 1 pairings (no hub running)")
        result = self.revoke()
        self.assertEqual(result.stdout.strip(), f"{self.store.path}: removed 1 of 1 pairings (no hub running)")
        self.assertEqual(self.store.load(), [])

    def test_a_hub_holding_the_lock_but_not_answering_is_refused_and_nothing_is_edited(self):
        before = self.store.path.read_bytes()
        with probe(self.config.hub_run_lock):
            result = self.revoke()
        self.assertEqual(result.returncode, EXIT_REFUSED)
        self.assertTrue(result.stderr.startswith("desk: revoke refused: "), result.stderr)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_a_lost_answer_edits_nothing_and_says_the_result_is_unknown(self):
        before = self.store.path.read_bytes()
        self.config.operator_socket.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(str(self.config.operator_socket))
        listener.listen(1)

        def take_the_request_and_hang_up():
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
        threading.Thread(target=take_the_request_and_hang_up, daemon=True).start()
        # The run lock is free: only the lost answer keeps the file untouched.
        result = self.revoke("--token", self.tokens[0].token_id)
        self.assertEqual(result.returncode, EXIT_UNKNOWN)
        self.assertIn("nothing was edited here", result.stderr)
        self.assertIn(f"llm-switchboard desk revoke --token {self.tokens[0].token_id}", result.stderr)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_an_unreadable_file_is_emptied_by_revoke_all_and_refused_by_id(self):
        self.store.path.write_text("{not json")
        result = self.revoke("--token", self.tokens[0].token_id)
        self.assertEqual((result.returncode, result.stderr.strip()),
                         (EXIT_REFUSED, f"desk: revoke refused: {Refusal.TOKEN_STORE_UNREADABLE}"))
        self.assertEqual(self.store.path.read_text(), "{not json")
        result = self.revoke()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(),
                         f"{self.store.path}: was unreadable; replaced with no pairings (no hub running)")
        self.assertEqual(self.store.load(), [])

    def test_a_failed_write_says_so_with_the_exact_command(self):
        # The write routine's temp name taken by a directory: the write fails.
        (self.store.path.parent / f".{self.store.path.name}.tmp").mkdir()
        token_id = self.tokens[0].token_id
        result = self.revoke("--token", token_id)
        self.assertEqual((result.returncode, result.stderr.strip()),
                         (EXIT_REFUSED, "desk: " + OFFLINE_NOT_CONFIRMED.format(
                             command=f"llm-switchboard desk revoke --token {token_id}")))
        self.assertEqual(self.store.load(), self.tokens)


    def test_a_malformed_token_id_is_refused_and_nothing_is_edited_nor_retried_wider(self):
        # An empty `--token "$UNSET"` must not fall through to revoke-all.
        before = self.store.path.read_bytes()
        for bad in ("", "abc", "123456789", "ABCDEF12", "zzzzzzzz"):
            with self.subTest(bad=bad):
                result = self.revoke("--token", bad)
                self.assertEqual((result.returncode, result.stdout), (EXIT_REFUSED, ""))
                self.assertEqual(result.stderr.strip(), f"desk: {BAD_TOKEN_ID_MESSAGE}")
                self.assertEqual(self.store.path.read_bytes(), before)

    def test_a_failed_offline_write_says_the_revocation_is_unconfirmed_not_held_in_memory(self):
        (self.store.path.parent / f".{self.store.path.name}.tmp").mkdir()
        result = self.revoke()
        self.assertEqual(result.returncode, EXIT_REFUSED)
        self.assertNotIn("this run", result.stderr)
        self.assertIn("is not confirmed", result.stderr)
        self.assertIn("may still be valid", result.stderr)
        self.assertIn("Run again: llm-switchboard desk revoke", result.stderr)


class ScriptedHubRevokeTest(unittest.TestCase):
    """A running hub answers with one scripted line. A hub from before the
    token file answers `{ok: true, revoked}` or, with an acknowledgement
    unsettled, `{ok: false, error, revoked, in_progress: true}`, never with
    `stored`; the file on disk still holds the pairing."""

    def setUp(self):
        self.home = make_home(self)
        self.config = desk_config(self.home)
        self.store = TokenStore(self.config.token_file)
        self.store.write([made_up(1)])
        self.token_id = made_up(1).token_id
        self.config.operator_socket.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    def revoke_against(self, answer: dict, *args):
        before = self.store.path.read_bytes()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        self.config.operator_socket.unlink(missing_ok=True)
        listener.bind(str(self.config.operator_socket))
        listener.listen(1)

        def answer_once():
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(json.dumps(answer).encode() + b"\n")
        threading.Thread(target=answer_once, daemon=True).start()
        result = run_desk_cli(self.home, "revoke", *args)
        # A running hub's answer never makes the command edit the file.
        self.assertEqual(self.store.path.read_bytes(), before)
        return result

    def assert_stop_offline_start(self, stderr: str, command: str):
        stop, start = (f"systemctl --user {verb} llm-switchboard-desk" for verb in ("stop", "start"))
        stop_at, start_at = stderr.index(stop), stderr.index(start)
        offline_at = stderr.index(command, stop_at)
        self.assertLess(stop_at, offline_at)
        self.assertLess(offline_at, start_at)
        self.assertNotIn("systemctl --user restart", stderr)

    def test_ok_without_stored_says_stop_then_offline_revoke_then_start_and_exits_1(self):
        for target in ((), ("--token", self.token_id)):
            with self.subTest(target=target):
                command = " ".join(["llm-switchboard desk revoke", *target])
                result = self.revoke_against({"ok": True, "revoked": 1}, *target)
                self.assertEqual((result.returncode, result.stdout), (EXIT_REFUSED, ""))
                self.assertIn("did not confirm", result.stderr)
                self.assert_stop_offline_start(result.stderr, command)
                self.assertEqual(result.stderr.count(command), 1)

    def pasted_line(self, *target, fail_on=""):
        """Run the procedure line exactly as printed, with `systemctl` and `llm-switchboard`
        stand-ins that log their arguments and exit 1 when the call contains `fail_on`.
        Returns (exit status, calls in order)."""
        result = self.revoke_against({"ok": True, "revoked": 1}, *target)
        line = result.stderr.splitlines()[-1].strip()
        self.assertEqual(line.count("&&"), 2)
        bin_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bin_dir)
        log = bin_dir / "calls.log"
        for name in ("systemctl", "llm-switchboard"):
            script = bin_dir / name
            script.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n'
                              f'[ -n "$FAIL_ON" ] && case "$*" in *"$FAIL_ON"*) exit 1;; esac\nexit 0\n')
            script.chmod(0o755)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAIL_ON": fail_on}
        done = subprocess.run(["/bin/sh", "-c", line], env=env)
        return done.returncode, log.read_text().splitlines()

    def test_the_printed_line_never_starts_the_hub_after_a_failed_revoke(self):
        status, calls = self.pasted_line("--token", self.token_id, fail_on="desk revoke")
        self.assertNotEqual(status, 0)
        self.assertEqual(calls, ["systemctl --user stop llm-switchboard-desk",
                                 f"llm-switchboard desk revoke --token {self.token_id}"])

    def test_the_printed_line_runs_nothing_after_a_failed_stop(self):
        status, calls = self.pasted_line(fail_on="stop")
        self.assertNotEqual(status, 0)
        self.assertEqual(calls, ["systemctl --user stop llm-switchboard-desk"])

    def test_the_printed_line_runs_stop_revoke_start_in_order_with_its_target(self):
        for target in ((), ("--token", self.token_id)):
            with self.subTest(target=target):
                status, calls = self.pasted_line(*target)
                self.assertEqual(status, 0)
                self.assertEqual(calls, ["systemctl --user stop llm-switchboard-desk",
                                         " ".join(["llm-switchboard desk revoke", *target]),
                                         "systemctl --user start llm-switchboard-desk"])

    def test_in_progress_without_stored_reports_both_facts_and_exits_4(self):
        command = f"llm-switchboard desk revoke --token {self.token_id}"
        answer = {"ok": False, "error": Refusal.REVOKE_IN_PROGRESS, "revoked": 1, "in_progress": True}
        result = self.revoke_against(answer, "--token", self.token_id)
        self.assertEqual((result.returncode, result.stdout), (EXIT_UNKNOWN, ""))
        wait = f"desk: {Refusal.REVOKE_IN_PROGRESS}; run `{command}` again to wait for it"
        self.assertEqual(result.stderr.splitlines()[0], wait)
        self.assertIn("did not confirm", result.stderr)
        self.assert_stop_offline_start(result.stderr, command)

    def test_a_refusal_with_no_revoke_fields_prints_its_error_and_exits_1(self):
        result = self.revoke_against({"ok": False, "error": Refusal.TOKEN_STORE_UNREADABLE}, "--token", self.token_id)
        self.assertEqual((result.returncode, result.stdout, result.stderr.strip()),
                         (EXIT_REFUSED, "", f"desk: {Refusal.TOKEN_STORE_UNREADABLE}"))


class FailingStore(TokenStore):
    fail = False

    def write(self, tokens):
        if self.fail:
            raise TokenStoreError("token file unwritable")
        super().write(tokens)


class OnlineRevokeTest(HubCase):
    def start_hub(self, **options):
        self.store = FailingStore(desk_config(self.home).token_file)
        return super().start_hub(token_store=self.store, **options)

    def test_not_stored_names_the_exact_command_with_its_token(self):
        bearer = activate_in_process(self.hub.state, pair_in_process(self.hub.state))
        keep = pair_in_process(self.hub.state)
        token_id = hashlib.sha256(bearer.partition(".")[0].encode()).hexdigest()[:TOKEN_ID_LENGTH]
        self.store.fail = True
        result = run_desk_cli(self.home, "revoke", "--token", token_id)
        self.assertEqual((result.returncode, result.stdout), (EXIT_REFUSED, ""))
        self.assertEqual(result.stderr.strip(), f"desk: {Refusal.REVOKE_NOT_STORED}. Run again: "
                                                f"llm-switchboard desk revoke --token {token_id}")
        # Revoked for this run all the same; the other tablet untouched.
        self.assertFalse(self.hub.state.authenticate(bearer))
        self.assertEqual(self.hub.state.check_token(keep), hashlib.sha256(keep.encode()).hexdigest())

    def test_not_stored_and_not_settled_are_both_printed_with_exit_4(self):
        bearer = activate_in_process(self.hub.state, pair_in_process(self.hub.state))
        token_id = hashlib.sha256(bearer.partition(".")[0].encode()).hexdigest()[:TOKEN_ID_LENGTH]
        self.hub.state.revoke_wait_seconds = 0.3
        self.store.fail = True
        command = f"llm-switchboard desk revoke --token {token_id}"
        with self.hub.state.token_in_use(bearer):
            result = run_desk_cli(self.home, "revoke", "--token", token_id)
        self.assertEqual(result.returncode, EXIT_UNKNOWN)
        self.assertEqual(result.stderr.strip().splitlines(), [
            f"desk: {Refusal.REVOKE_IN_PROGRESS}; run `{command}` again to wait for it",
            f"desk: {Refusal.REVOKE_NOT_STORED}. Run again: {command}",
        ])

    def test_unsettled_but_stored_prints_only_the_wait_and_exits_4(self):
        bearer = activate_in_process(self.hub.state, pair_in_process(self.hub.state))
        token_id = hashlib.sha256(bearer.partition(".")[0].encode()).hexdigest()[:TOKEN_ID_LENGTH]
        self.hub.state.revoke_wait_seconds = 0.3
        with self.hub.state.token_in_use(bearer):
            result = run_desk_cli(self.home, "revoke", "--token", token_id)
        self.assertEqual(result.returncode, EXIT_UNKNOWN)
        self.assertEqual(result.stderr.strip(), f"desk: {Refusal.REVOKE_IN_PROGRESS}; run "
                         f"`llm-switchboard desk revoke --token {token_id}` again to wait for it")


class OnlineRevokeStoredTest(HubCase):
    def test_a_revoke_the_hub_stored_prints_stored_true_and_exits_0(self):
        pair_in_process(self.hub.state)
        result = run_desk_cli(self.home, "revoke")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {"revoked": 1, "stored": True})


class CapAndStatusTest(HubCase):
    def test_desk_pair_at_the_cap_is_refused_and_evicts_nothing(self):
        self.assertTrue(Refusal.TABLETS_FULL.startswith(f"{MAX_TOKENS} tablets"))
        for _ in range(MAX_TOKENS):
            pair_in_process(self.hub.state)
        ids = [t["token_id"] for t in self.hub.state.status()["tokens"]]
        secret = secrets.token_hex(32)
        status, _, started = self.call("POST", "/desk/pair/start",
                                       {"secret_hash": hashlib.sha256(secret.encode()).hexdigest()})
        self.assertEqual(status, 200, started)
        result = run_desk_cli(self.home, "pair", started["code"])
        self.assertEqual((result.returncode, result.stderr.strip()), (EXIT_REFUSED, f"desk: {Refusal.TABLETS_FULL}"))
        self.assertEqual([t["token_id"] for t in self.hub.state.status()["tokens"]], ids)

    def test_a_claim_confirmed_below_the_cap_is_refused_once_it_is_reached(self):
        secret = secrets.token_hex(32)
        started = self.hub.state.pair_start(hashlib.sha256(secret.encode()).hexdigest())
        self.hub.state.pair_confirm(started["code"])
        for _ in range(MAX_TOKENS):
            pair_in_process(self.hub.state)
        status, _, body = self.call("POST", "/desk/pair/claim", {"pair_id": started["pair_id"], "secret": secret,
                                                                "build": self.hub.http.page_build})
        self.assertEqual((status, body), (409, {"error": Refusal.TABLETS_FULL}))

    def test_status_lists_ids_and_times_never_a_hash(self):
        pair_in_process(self.hub.state)
        result = run_desk_cli(self.home, "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        (entry,) = status["tokens"]
        self.assertEqual(set(entry), {"token_id", "created"})
        self.assertEqual(len(entry["token_id"]), TOKEN_ID_LENGTH)
        self.assertIsInstance(entry["created"], int)
        self.assertIsNone(status["token_store_error"])
        self.assertIsNone(_HEX64.search(result.stdout))


if __name__ == "__main__":
    unittest.main()
