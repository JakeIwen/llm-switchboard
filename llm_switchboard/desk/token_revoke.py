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
written, or a running hub did not confirm the file (an older hub); 3 the
operator socket failed some other way; 4 an acknowledgement may still press
its Enter, or the result is unknown.
"""

import json
import sys

from .cli import EXIT_REFUSED, EXIT_UNKNOWN
from .config import DeskConfig
from .model import TOKEN_ID_PATTERN, DeskError, TokenStoreError
from .operator import HubAbsent, HubResultUnknown, OperatorOp, operator_request
from .refusals import Refusal
from .run_lock import RunLockHeld, RunLockUnusable, probe, run_lock_refusal
from .token_store import TokenStore


BAD_TOKEN_ID_MESSAGE = "--token must be a pairing id from `desk status` (8 lowercase hex characters); nothing was revoked"
HUB_UNIT = "llm-switchboard-desk"
# A hub from before the token file revokes in memory only and says no more. A restarted hub
# would read the file and admit the pairing again, so the file is edited while no hub runs.
# One `&&` line, not three commands: pasted separately, a failed offline revoke would still reach
# the start, and the restarted hub would admit the pairing again.
HUB_DID_NOT_CONFIRM = ("the running hub revoked it in memory but did not confirm it on disk; it is probably "
                       "older than this command. Do not restart it. Run this one line, which stops the hub, "
                       "revokes while it is stopped and starts it only if both succeed:\n"
                       "  systemctl --user stop {unit} && {command} && systemctl --user start {unit}")
OFFLINE_NOT_CONFIRMED = ("the token file could not be written, so the revocation is not confirmed and the "
                         "pairing may still be valid. Run again: {command}")


def run_revoke(config: DeskConfig, token_id: str | None) -> int:
    # An empty `--token` is no target: refuse it rather than let a retry widen it to every pairing.
    if token_id is not None and not TOKEN_ID_PATTERN.fullmatch(token_id):
        print(f"desk: {BAD_TOKEN_ID_MESSAGE}", file=sys.stderr)
        return EXIT_REFUSED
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
    stored = response.get("stored") is True
    if response["ok"] and stored:
        response.pop("ok")
        print(json.dumps(response, indent=2))
        return 0
    # An older hub's in-progress answer has `in_progress` and no `stored`.
    unsettled = response.get("in_progress") is True
    if not response["ok"] and not unsettled and response.get("stored") is not False:
        print(f"desk: {response.get('error', 'refused')}", file=sys.stderr)
        return EXIT_REFUSED
    if unsettled:
        # The tokens are gone, but an Enter authorized before may still follow: wait first.
        print(f"desk: {Refusal.REVOKE_IN_PROGRESS}; run `{command}` again to wait for it", file=sys.stderr)
    if "stored" not in response:
        print(f"desk: {HUB_DID_NOT_CONFIRM.format(unit=HUB_UNIT, command=command)}", file=sys.stderr)
    elif not stored:
        print(f"desk: {Refusal.REVOKE_NOT_STORED}. Run again: {command}", file=sys.stderr)
    return EXIT_UNKNOWN if unsettled else EXIT_REFUSED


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
        print(f"desk: {OFFLINE_NOT_CONFIRMED.format(command=command)}", file=sys.stderr)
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
