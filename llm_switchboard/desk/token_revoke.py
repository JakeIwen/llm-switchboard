"""`llm-switchboard desk revoke [--token ID]` (docs/voice-desk.md, "Pairing"):
revoke one tablet pairing, or every one.

With a hub answering, the hub revokes (in memory at once, then the token
file, then the wait for acknowledgements still running on a revoked token)
and says whether the file was written (`stored`) and the wait finished
(`settled`). With no hub (the operator client proved nothing listens) the
command edits `tokens.json` itself, holding `hub.lock`'s probe so no hub
can start, read the old file and admit a revoked tablet meanwhile. A lost
answer from a hub edits nothing: the revoke may have run.

Exit codes (cli.py's): 0 done; 1 refused, or the file could not be
written; 3 the operator socket failed some other way; 4 an acknowledgement
may still press its Enter, or the result is unknown.
"""

import json
import sys

from .cli import EXIT_REFUSED, EXIT_UNKNOWN
from .config import DeskConfig
from .model import DeskError, TokenStoreError
from .operator import HubAbsent, HubResultUnknown, OperatorOp, operator_request
from .refusals import Refusal
from .run_lock import RunLockHeld, RunLockUnusable, probe, run_lock_refusal
from .token_store import TokenStore


def run_revoke(config: DeskConfig, token_id: str | None) -> int:
    command = " ".join(["llm-switchboard desk revoke", *(["--token", token_id] if token_id else [])])
    try:
        response = operator_request(config.operator_socket, OperatorOp.REVOKE, token_id=token_id)
    except HubAbsent:
        return _revoke_offline(config, token_id, command)
    except HubResultUnknown as exc:
        # Nothing is edited: the hub may have revoked and written the file already.
        print(f"desk: {exc}; nothing was edited here. Check it before running `{command}` again",
              file=sys.stderr)
        return EXIT_UNKNOWN
    if response.pop("ok", None):
        print(json.dumps(response, indent=2))
        return 0
    if "stored" not in response:
        print(f"desk: {response.get('error', 'refused')}", file=sys.stderr)
        return EXIT_REFUSED
    if response.get("stored") is not True:
        print(f"desk: {Refusal.REVOKE_NOT_STORED}. Run again: {command}", file=sys.stderr)
    if response.get("settled") is not True:
        # The tokens are gone, but an Enter authorized before may still follow.
        print(f"desk: {Refusal.REVOKE_IN_PROGRESS}; run `{command}` again to wait for it", file=sys.stderr)
        return EXIT_UNKNOWN
    return EXIT_REFUSED


def _revoke_offline(config: DeskConfig, token_id: str | None, command: str) -> int:
    store = TokenStore(config.token_file)
    try:
        with probe(config.hub_run_lock):
            removed, total, unreadable = revoke_file(store, token_id)
    except RunLockHeld:
        print(f"desk: revoke refused: {run_lock_refusal(command)}", file=sys.stderr)
        return EXIT_REFUSED
    except RunLockUnusable as exc:
        print(f"desk: revoke refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except DeskError as exc:
        print(f"desk: revoke refused: {exc.reason}", file=sys.stderr)
        return EXIT_REFUSED
    except TokenStoreError:
        print(f"desk: {Refusal.REVOKE_NOT_STORED}. Run again: {command}", file=sys.stderr)
        return EXIT_REFUSED
    if unreadable:
        print(f"{store.path}: was unreadable; replaced with no pairings (no hub running)")
    else:
        print(f"{store.path}: removed {removed} of {total} pairings (no hub running)")
    return 0


def revoke_file(store: TokenStore, token_id: str | None) -> tuple[int, int, bool]:
    """The offline edit, for a caller holding the run lock: (removed, of how
    many, whether the file was unreadable). An unreadable file is replaced by the empty set when every
    pairing goes, and refused for a targeted revoke. The file is always
    written, matched or not, so success never rests on an earlier write;
    raises TokenStoreError when that write fails."""
    try:
        tokens, unreadable = store.load(), False
    except TokenStoreError as exc:
        if token_id is not None:
            raise DeskError(503, Refusal.TOKEN_STORE_UNREADABLE) from exc
        tokens, unreadable = [], True
    kept = [token for token in tokens if token_id is not None and token.token_id != token_id]
    store.write(kept)
    return len(tokens) - len(kept), len(tokens), unreadable
