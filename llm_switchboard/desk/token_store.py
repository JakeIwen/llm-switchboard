"""The tablet pairings on disk (`DeskConfig.token_file`, Pi only;
docs/voice-desk.md, "Pairing"): the SHA-256 hash of each paired token and
when it was paired, so a pairing lasts until `desk revoke` across hub
restarts and reboots. The file holds no bearer: a token is 256 random bits,
so its hash can't be turned back into it.

Shape, exact keys only: `{"version": 1, "tokens": [{"hash": "<64 lowercase
hex>", "created": <int unix seconds>}]}`, at most `MAX_TOKENS` entries, no
hash twice. A missing file is the empty set; a file that can't be read or
fails any of those checks raises `TokenStoreError`, and the hub then treats
every pairing as unknown rather than guess. Every change rewrites the whole
file through `durable_write`. Standard library only.
"""

import json
from pathlib import Path

from .bounded_read import read_bounded
from .durable_write import write_durably
from .model import MAX_TOKEN_CREATED, MAX_TOKEN_FILE_BYTES, MAX_TOKENS, SHA256_HEX_PATTERN, TOKEN_ID_LENGTH, Token, TokenStoreError
from .shallow_json import loads_shallow

__all__ = ["TokenStore", "TokenStoreError"]

FILE_VERSION = 1
# {version, tokens: [{hash, created}]} nests three deep.
MAX_TOKEN_FILE_DEPTH = 4
_FILE_KEYS = frozenset({"version", "tokens"})
_ENTRY_KEYS = frozenset({"hash", "created"})


class TokenStore:
    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> list[Token]:
        """The stored pairings, oldest first as written; raises TokenStoreError."""
        try:
            raw = read_bounded(self.path, MAX_TOKEN_FILE_BYTES)
        except OSError as exc:
            raise TokenStoreError("token file unreadable") from exc
        if raw is None:
            return []
        try:
            return _parse(raw)
        except ValueError as exc:
            raise TokenStoreError(f"token file corrupt: {exc}") from exc

    def write(self, tokens: list[Token]) -> None:
        """Returns only after the file holding exactly `tokens` is fsynced."""
        entries = [{"hash": token.token_hash, "created": token.created} for token in tokens]
        payload = json.dumps({"version": FILE_VERSION, "tokens": entries}, indent=1).encode() + b"\n"
        if len(payload) > MAX_TOKEN_FILE_BYTES:
            raise TokenStoreError("token file too large")
        try:
            write_durably(self.path, payload)
        except OSError as exc:
            raise TokenStoreError("token file unwritable") from exc


def _parse(raw: bytes) -> list[Token]:
    try:
        data = loads_shallow(raw, MAX_TOKEN_FILE_DEPTH)
    except ValueError as exc:
        raise ValueError("not JSON") from exc
    if not isinstance(data, dict) or set(data) != _FILE_KEYS or not _is_int(data["version"]) \
            or data["version"] != FILE_VERSION or not isinstance(data["tokens"], list):
        raise ValueError("wrong shape")
    if len(data["tokens"]) > MAX_TOKENS:
        raise ValueError("over the cap")
    tokens = [_parse_entry(entry) for entry in data["tokens"]]
    if len({token.token_hash for token in tokens}) != len(tokens):
        raise ValueError("duplicate hash")
    return tokens


def _parse_entry(entry) -> Token:
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise ValueError("entry not a pairing")
    token_hash, created = entry["hash"], entry["created"]
    if not isinstance(token_hash, str) or not SHA256_HEX_PATTERN.fullmatch(token_hash):
        raise ValueError("bad hash")
    if not _is_int(created) or not 0 <= created <= MAX_TOKEN_CREATED:
        raise ValueError("bad created")
    return Token(token_hash[:TOKEN_ID_LENGTH], token_hash, created)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
