"""The token file (`DeskConfig.token_file`, desk/token_store.py): what it
keeps, the modes it is written with, and every shape it refuses to read.
A file that fails any check is unreadable, never a partial set."""

import hashlib
import json
import os
import stat
import unittest

from desk_fixtures import make_home

from llm_switchboard.desk.model import MAX_TOKEN_CREATED, MAX_TOKEN_FILE_BYTES, MAX_TOKENS, TOKEN_ID_LENGTH, Token, TokenStoreError
from llm_switchboard.desk.token_store import TokenStore


def token(n: int, created: int = 1_700_000_000) -> Token:
    digest = hashlib.sha256(f"made-up token {n}".encode()).hexdigest()
    return Token(digest[:TOKEN_ID_LENGTH], digest, created + n)


def entry(n: int) -> dict:
    t = token(n)
    return {"hash": t.token_hash, "created": t.created}


class TokenStoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = make_home(self) / "desk"
        self.store = TokenStore(self.dir / "tokens.json")

    def write_raw(self, data) -> None:
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.store.path.write_bytes(raw)

    def test_a_missing_file_is_the_known_empty_set(self):
        self.assertEqual(self.store.load(), [])

    def test_round_trip_keeps_order_ids_and_times(self):
        tokens = [token(n) for n in range(MAX_TOKENS)]
        self.store.write(tokens)
        self.assertEqual(self.store.load(), tokens)
        self.store.write(tokens[1:2])
        self.assertEqual(self.store.load(), tokens[1:2])
        self.store.write([])
        self.assertEqual(self.store.load(), [])

    def test_the_file_holds_hashes_and_times_only(self):
        self.store.write([token(1)])
        self.assertEqual(json.loads(self.store.path.read_text()), {"version": 1, "tokens": [entry(1)]})

    def test_the_file_is_0600_in_a_0700_directory_and_no_temp_file_is_left(self):
        self.store.write([token(1)])
        self.assertEqual(stat.S_IMODE(os.stat(self.store.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["tokens.json"])

    def test_the_cap_is_readable_and_one_over_is_not(self):
        self.write_raw({"version": 1, "tokens": [entry(n) for n in range(MAX_TOKENS)]})
        self.assertEqual(len(self.store.load()), MAX_TOKENS)
        self.write_raw({"version": 1, "tokens": [entry(n) for n in range(MAX_TOKENS + 1)]})
        with self.assertRaises(TokenStoreError):
            self.store.load()

    def test_every_malformed_shape_is_unreadable(self):
        good = entry(1)
        upper = {**good, "hash": good["hash"].upper()}
        cases = {
            "not JSON": b"{",
            "empty": b"",
            "a list": [good],
            "no version": {"tokens": [good]},
            "an extra key": {"version": 1, "tokens": [good], "more": 1},
            "version 2": {"version": 2, "tokens": [good]},
            "version true": {"version": True, "tokens": [good]},
            "version as text": {"version": "1", "tokens": [good]},
            "tokens not a list": {"version": 1, "tokens": {"a": good}},
            "an entry not an object": {"version": 1, "tokens": [good["hash"]]},
            "an entry with an extra key": {"version": 1, "tokens": [{**good, "token_id": "x"}]},
            "an entry missing created": {"version": 1, "tokens": [{"hash": good["hash"]}]},
            "uppercase hex": {"version": 1, "tokens": [upper]},
            "a short hash": {"version": 1, "tokens": [{**good, "hash": good["hash"][:63]}]},
            "created negative": {"version": 1, "tokens": [{**good, "created": -1}]},
            "created a float": {"version": 1, "tokens": [{**good, "created": 1.5}]},
            "created a bool": {"version": 1, "tokens": [{**good, "created": True}]},
            "created past any real time": {"version": 1, "tokens": [{**good, "created": MAX_TOKEN_CREATED + 1}]},
            "a duplicate hash": {"version": 1, "tokens": [good, {**good, "created": 5}]},
            "nested too deep": b"[" * 64 + b"]" * 64,
            "too large": b" " * (MAX_TOKEN_FILE_BYTES + 1),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.write_raw(data)
                with self.assertRaises(TokenStoreError):
                    self.store.load()

    def test_a_path_that_is_not_a_regular_file_is_unreadable(self):
        self.store.path.mkdir(parents=True)
        with self.assertRaises(TokenStoreError):
            self.store.load()

    def test_a_write_the_reader_would_refuse_is_refused_before_the_disk_is_touched(self):
        self.store.write([token(1)])
        before = self.store.path.read_bytes()
        too_big = Token("a" * TOKEN_ID_LENGTH, "a" * 64, 10 ** 4100)
        with self.assertRaises(TokenStoreError):
            self.store.write([token(2), too_big])
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["tokens.json"])

    def test_a_failed_write_raises_and_keeps_the_old_file(self):
        self.store.write([token(1)])
        # The temp file's name taken by a directory: the routine can't create it.
        (self.dir / ".tokens.json.tmp").mkdir()
        with self.assertRaises(TokenStoreError):
            self.store.write([token(2)])
        self.assertEqual(self.store.load(), [token(1)])


if __name__ == "__main__":
    unittest.main()
