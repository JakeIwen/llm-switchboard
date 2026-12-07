"""Pairing, page activation and revoke on the hub (a `Hub` mixin;
docs/voice-desk.md, "Pairing"): the HTTP routes and operator ops that reach
the state's pairing and token methods (pairing_tokens.py), and the two
credential checks the HTTP layer runs before reading a body: `check_token`
for the bare stored token (only `activation` and `activate` take it) and
`check_bearer` for `<token>.<activation>` (every other protected route).
"""

from .model import DeskError
from .refusals import Refusal


class HubPairing:
    def check_token(self, token) -> None:
        self.state.check_token(token)

    def check_bearer(self, bearer) -> None:
        self.state.resolve_bearer(bearer)

    def authenticate(self, bearer) -> bool:
        return self.state.authenticate(bearer)

    def pair_start(self, body: dict) -> dict:
        return self.state.pair_start(body.get("secret_hash"))

    def pair_claim(self, body: dict) -> dict:
        # A tab loaded before an install can't pair: its build isn't ours.
        if body.get("build") != self.http.page_build:
            raise DeskError(403, Refusal.PAGE_OUT_OF_DATE)
        return self.state.pair_claim(body.get("pair_id"), body.get("secret"))

    def activation(self, body: dict, token: str) -> dict:
        return self.state.activation(token)

    def activate(self, body: dict, token: str) -> dict:
        # Checked in the state's hold, after the token: a revoked tablet hears 401, not 403.
        return self.state.activate(token, body.get("build") == self.http.page_build, body.get("prior"))

    def _op_pair(self, message: dict) -> dict:
        self.state.pair_confirm(message.get("code"))
        return {}

    def _op_revoke(self, message: dict) -> dict:
        """Unsettled means a startup acknowledgement or command writer is still
        in flight. Not stored or not settled answers `ok: false` with both facts, so
        `desk revoke` can name each and the exact command to run again. Success
        says `stored: True` too: an older hub's success lacks it, and `desk
        revoke` takes only this hub's word that the file changed."""
        token_id = message.get("token_id")
        if token_id is not None and not isinstance(token_id, str):
            raise DeskError(400, Refusal.BAD_TOKEN_ID)
        revoked = self.state.revoke(token_id)
        if revoked.stored and revoked.settled:
            return {"revoked": revoked.count, "stored": True}
        fields = {"revoked": revoked.count, "settled": revoked.settled, "stored": revoked.stored,
                  "in_progress": not revoked.settled}
        raise DeskError(503, Refusal.REVOKE_NOT_STORED if not revoked.stored else Refusal.REVOKE_IN_PROGRESS,
                        fields)
