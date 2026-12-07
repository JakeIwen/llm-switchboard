"""The hub's records, vocabularies and limits (docs/voice-desk.md, "Hub state").

Pure data: no I/O, clock or randomness. Every bound the hub enforces is a
named constant here so the state machine, the adapters and the tests agree.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING
from enum import Enum, StrEnum
import re

from ..host_protocol import HOST_PATTERN
from ..session_id import is_session_id
from .refusals import Refusal

if TYPE_CHECKING:
    from .command_protocol import CommandChannelState
    from .startup_identity import LaunchIdentity

# The desk's fixed name for the Pi's own sessions; a Mac's sessions carry
# its host name (v1's host-name rule) and reach the hub over the Mac link.
HOST = "pi"
_HOST_NAME = re.compile(HOST_PATTERN)

EPOCH_BYTES = 16

# Tickets: one-use, bound to (epoch, host, session_id, generation).
TICKET_TTL_SECONDS = 10 * 60
MAX_TICKETS = 32
TICKET_RANDOM_BYTES = 18

# Requests kept in memory (and listed by the state API).
MAX_REQUESTS = 20
REQUEST_ID_RANDOM_BYTES = 8
# Answered, expired and unknown requests (and their reply text) are dropped
# this long after they finished; an unresolved lock is never aged out.
MAX_REQUEST_AGE_SECONDS = 24 * 3600

# Replies: the last answered replies, bounded by count and by text bytes.
MAX_REPLIES = 20
MAX_REPLY_RING_BYTES = 256 * 1024

# Live channel connections (verified or ambiguous) and persisted locks.
MAX_REGISTRATIONS = 64
MAX_LOCKS = 64
MAX_ENROLLED = 64
LOCK_ID_BYTES = 8
# A full file of MAX_LOCKS entries is about 20 KiB; anything larger is not ours.
MAX_LOCK_FILE_BYTES = 64 * 1024
# enrolled.json at MAX_ENROLLED sessions is about 5 KiB, desk-settings.json one key.
MAX_DESK_FILE_BYTES = 64 * 1024
# Mac enrollment (enrolled-hosts.json): hosts, and sessions across them.
MAX_ENROLLED_HOSTS = 4
MAX_HOST_ENROLLED = 64
# Mac sessions asking to join (refused only as not enrolled), each forgotten
# this long after its last attempt; a Mac unenroll keeps its session off the
# list as long, in a table of the same size.
MAX_CANDIDATES = 16
CANDIDATE_TTL_SECONDS = 10 * 60
MAX_CANDIDATE_LABEL = 80
MAX_CANDIDATE_FOLDER = 120

# Pairing.
PAIR_TTL_SECONDS = 5 * 60
MAX_PENDING_PAIRINGS = 3
MAX_PAIR_STARTS_PER_MINUTE = 10
MAX_PAIR_SECRET_FAILURES = 5
PAIR_CODE_LENGTH = 6
PAIR_ID_BYTES = 16
MAX_PAIR_SECRET_LENGTH = 256
# Crockford base32: no I, L, O or U, so a code read aloud is unambiguous.
CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

# Tokens. A pairing lasts until `desk revoke`: tokens never expire.
TOKEN_BYTES = 32
MAX_TOKENS = 4
TOKEN_ID_LENGTH = 8
# Each page load's activation of its token (pairing_tokens.py), in memory only.
ACTIVATION_BYTES = 16
# tokens.json: MAX_TOKENS hashes and times are well under 1 KiB.
MAX_TOKEN_FILE_BYTES = 4096
# A pairing time past this is no clock's; it also keeps a rewrite under the cap.
MAX_TOKEN_CREATED = 2**63 - 1
TOKEN_ID_PATTERN = re.compile(rf"[0-9a-f]{{{TOKEN_ID_LENGTH}}}")

# Runtime cadence and HTTP bounds.
RECHECK_SECONDS = 5
LONG_POLL_SECONDS = 25
MAX_BODY_BYTES = 16 * 1024
MAX_HTTP_CONNECTIONS = 16
HTTP_REQUEST_TIMEOUT_SECONDS = 10
# Unverified channel connections still waiting for their hello.
MAX_PENDING_CHANNEL_CONNECTIONS = 8
HELLO_TIMEOUT_SECONDS = 10
# Transcript labels: only this much of a transcript's head and tail is read,
# and only when the file's identity (inode, size, mtime) changed.
LABEL_HEAD_BYTES = 64 * 1024
LABEL_TAIL_BYTES = 256 * 1024
MAX_LABEL_CACHE = 256

# Startup acknowledgement (one Enter at the development-channel warning):
# acknowledgements and blocked-session views per minute across all callers
# (the page polls every 5 s), and each tmux call's timeout, short because an
# acknowledgement holds the enrollment lock across its tmux calls.
MAX_STARTUP_ACKS_PER_MINUTE = 6
MAX_STARTUP_VIEWS_PER_MINUTE = 60
STARTUP_TMUX_TIMEOUT_SECONDS = 3
# How long a revoke waits for an acknowledgement already authorized with
# that token to finish: it is in flight only across the final capture and the
# guarded send, two tmux calls, so this bound is reached only if their
# timeouts fail. It stays under the operator socket's 10 s, so `desk revoke`
# gets its answer. A revoke whose wait ran out says so (REVOKE_IN_PROGRESS).
STARTUP_REVOKE_WAIT_SECONDS = 2 * STARTUP_TMUX_TIMEOUT_SECONDS + 2
REVOKE_IN_PROGRESS = Refusal.REVOKE_IN_PROGRESS  # its former name, kept for callers
# Views that already got (or may have got) their Enter, remembered for this
# hub run: pruned once their claude process is proven gone, never evicted;
# a full table refuses new acknowledgements (the memory bound).
MAX_STARTUP_ATTEMPTS = 1024

# Operator socket: concurrent connections and the request line's size.
MAX_OPERATOR_CONNECTIONS = 4
MAX_OPERATOR_LINE_BYTES = 4 * 1024

# Hub-issued ids: "<epoch hex>.<random hex>" and lock ids, as written in locks.json.
REQUEST_ID_PATTERN = re.compile(rf"[0-9a-f]{{{2 * EPOCH_BYTES}}}\.[0-9a-f]{{{2 * REQUEST_ID_RANDOM_BYTES}}}")
LOCK_ID_PATTERN = re.compile(rf"[0-9a-f]{{{2 * LOCK_ID_BYTES}}}")
SHA256_HEX_PATTERN = re.compile(r"[0-9a-f]{64}")
# A channel process's start time: /proc/<pid>/stat field 22 (clock ticks since boot).
CHANNEL_START_PATTERN = re.compile(r"[0-9]{1,20}")
MAX_PID = 2**31 - 1
# A Mac lock's binding to the link it was handed over: the link key's
# OpenSSH fingerprint (SHA-256, unpadded base64) and the hello's machine id.
LINK_KEY_PATTERN = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
MACHINE_HEX_LENGTH = 32
MACHINE_PATTERN = re.compile(rf"[0-9a-f]{{{MACHINE_HEX_LENGTH}}}")
# How much of a Mac lock's machine id `desk status` shows.
MACHINE_PREFIX_LENGTH = 8


def is_desk_host(value) -> bool:
    """`pi` (the Pi's own sessions) or a Mac's host name."""
    return isinstance(value, str) and (value == HOST or _HOST_NAME.fullmatch(value) is not None)


def valid_channel_identity(pid, start) -> bool:
    """The (pid, start time) a lock records for the channel it was handed to."""
    return (isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid <= MAX_PID
            and isinstance(start, str) and CHANNEL_START_PATTERN.fullmatch(start) is not None)


class ChannelProcess(str, Enum):
    """What the process tree says about the channel a lock's event was handed to."""
    # No process with that pid, or one with another start time (the pid was reused).
    GONE = "gone"
    RUNNING = "running"
    # The process entry exists but its start time can't be read.
    UNVERIFIABLE = "unverifiable"


def is_request_id(value) -> bool:
    return isinstance(value, str) and REQUEST_ID_PATTERN.fullmatch(value) is not None


class RequestState(str, Enum):
    PENDING = "pending"
    HANDED_OFF = "handed_off"
    ANSWERED = "answered"
    UNKNOWN = "unknown"
    EXPIRED = "expired"


# States a request can still leave; the others are final.
OUTSTANDING_STATES = frozenset({RequestState.PENDING, RequestState.HANDED_OFF})


class ConfirmMode(str, Enum):
    """How a send was confirmed: a tap on the reviewed text (the default), or a
    spoken "send it" or Send tap inside a conversation (desk/grants.py). The page mirrors
    these in static/conversation_logic.js."""
    TAP = "tap"
    VOICE = "voice"


# A voice send's text limit (the page's draft limit too): spoken drafts stay short.
MAX_VOICE_TEXT_BYTES = 1024


class RegistrationState(str, Enum):
    # A desk reply was received on this connection at some point. Historical:
    # the hub can't see Claude's current model or readiness.
    REPLIED = "replied"
    REGISTERED = "registered"
    NONE = "none"
    AMBIGUOUS = "ambiguous"


class ReplyRefusal(StrEnum):
    """Why the hub refused a channel's `reply`: the reason its `reply_result`
    carries back to the channel (never an HTTP answer, so not a `Refusal`).
    The Mac link maps each to a wire code (link_protocol.LINK_CODES)."""
    BAD_REPLY = "bad reply"
    NOT_UTF8 = "reply not valid UTF-8"
    TOO_LARGE = "reply too large"
    UNKNOWN_REQUEST = "unknown request"
    WRONG_CONNECTION = "wrong connection"
    NOT_OUTSTANDING = "request not outstanding"
    LOCK_STORE_ERROR = "lock store error"
    # The connection failed its recheck at reply time (/clear, resume).
    SESSION_CHANGED = "session changed"


class WriteOutcome(StrEnum):
    """What a connection knows about one event frame it was asked to write
    (docs/voice-desk.md, "Writers: one outcome per frame")."""
    # No byte reached the kernel, so nothing can emit it.
    NOT_BEGUN = "not_begun"
    # The kernel accepted every byte, the final newline included.
    WRITTEN = "written"
    # Part, all or none of it may have gone: it counts as attempted.
    UNFINISHED = "unfinished"


class LockStoreError(Exception):
    """The lock file can't be trusted or written; args[0] is a short reason,
    shown as the hub's lock_store_error. Every send is refused while it holds."""


class TokenStoreError(Exception):
    """The token file can't be read, fails validation, or can't be written;
    args[0] is a short reason, shown as `desk status`'s token_store_error."""


class DeskError(Exception):
    """A refusal with the HTTP status it maps to; `reason` goes back as
    `{"error": reason}` and into logs (never prompt or reply text)."""

    def __init__(self, status: int, reason: str, fields: dict | None = None):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        # Machine-readable extras sent beside `error` (ids and states, never text).
        self.fields = dict(fields or {})


def valid_launch_id(host, session_id, launch_id) -> bool:
    """Only a temporary Pi conversation may name a second, distinct busy key."""
    return host == HOST and isinstance(launch_id, str) and is_session_id(launch_id) and launch_id != session_id


class LaunchScope:
    session_id: str
    launch_id: str | None

    @property
    def busy_keys(self) -> frozenset[str]:
        # Extra exclusion only: the destination for delivery, reply and clear is never the launch id.
        return frozenset((self.session_id, self.launch_id) if self.launch_id else (self.session_id,))


@dataclass
class Registration(LaunchScope):
    conn_id: int
    session_id: str
    generation: int
    # The peer.PeerIdentity the channel was verified as; rechecked every 5 s.
    identity: object
    # A request handed to this connection was answered through `reply`.
    replied: bool = False
    # The session's host: HOST for a Pi channel, the link's host for a Mac one.
    host: str = HOST
    # A Mac registration's link key fingerprint and machine, which its
    # locks record (None for a Pi channel).
    link_key: str | None = None
    machine: str | None = None
    launch_id: str | None = None
    command_state: "CommandChannelState | None" = None
    command_outstanding: str = ""
    command_claude_version: str = ""
    command_state_deadline: float | None = None
    command_managed_pane: "LaunchIdentity | None" = None


@dataclass(frozen=True)
class RemoteIdentity:
    """A Mac channel's identity as its link reported it at `register`: the
    `Registration.identity` of a remote registration (a Pi channel's is a
    peer.PeerIdentity). The relay checked it on the Mac; the hub rechecks
    only that `link_id` is still its host's live link."""
    host: str
    link_id: str
    chan: int
    channel_pid: int
    channel_start: str
    claude_pid: int
    claude_start: str
    session_id: str


@dataclass
class Ticket:
    ticket_hash: str
    session_id: str
    generation: int
    expires_at: float
    consumed: bool = False
    # The target's host when the ticket was issued; a send needs the same.
    host: str = HOST


@dataclass
class Request(LaunchScope):
    request_id: str
    session_id: str
    generation: int
    conn_id: int
    text: str
    created: float
    ticket_hash: str
    # The token that sent it and the page activation it was admitted under,
    # both rechecked at handoff (revocation and a newer page load win).
    token_hash: str = ""
    activation: str = ""
    state: RequestState = RequestState.PENDING
    lock_id: str | None = None
    # When it left the outstanding states; history ages out from here.
    finished: float | None = None
    # A voice send names the conversation grant it was sent under; both are
    # checked again at handoff.
    confirm: ConfirmMode = ConfirmMode.TAP
    grant_id: str | None = None
    host: str = HOST
    launch_id: str | None = None


@dataclass(frozen=True)
class Reply:
    request_id: str
    text: str
    spoken: str

    @property
    def size(self) -> int:
        return len(self.text.encode()) + len(self.spoken.encode())


@dataclass(frozen=True)
class Lock(LaunchScope):
    """One persisted target lock; never holds prompt or reply text. The
    channel's pid and start time say which process might still write the
    event to Claude, after a hub restart too."""

    lock_id: str
    host: str
    session_id: str
    request_id: str
    ticket_hash: str
    since: float
    channel_pid: int
    channel_start: str
    # Only for a lock handed over the Mac link (any host but HOST): the
    # link's verified key fingerprint and machine id, so presence about it
    # is taken only from a link with both (docs/voice-desk.md, "Locks bound
    # to the Mac that wrote them"). None for a Pi lock.
    link_key: str | None = None
    machine: str | None = None
    launch_id: str | None = None

    def to_json(self) -> dict:
        data = {"lock_id": self.lock_id, "host": self.host, "session_id": self.session_id,
                "request_id": self.request_id, "ticket_hash": self.ticket_hash, "since": self.since,
                "channel_pid": self.channel_pid, "channel_start": self.channel_start}
        if self.host != HOST:
            data["link_key"] = self.link_key
            data["machine"] = self.machine
        elif self.launch_id is not None:
            data["launch_id"] = self.launch_id
        return data


@dataclass
class Pairing:
    pair_id: str
    code: str
    secret_hash: str
    expires_at: float
    confirmed: bool = False
    failures: int = 0


@dataclass(frozen=True)
class Revoked:
    """What `HubState.revoke` did: how many tokens it deleted; whether every
    acknowledgement running on a revoked token had finished (False: the wait
    ran out, so an Enter may still follow); and whether the token file was
    written (False: a revoked token may return at the next hub restart)."""
    count: int
    settled: bool
    stored: bool = True


@dataclass(frozen=True)
class Token:
    token_id: str
    token_hash: str
    # Unix seconds when it was paired; tokens.json keeps it as an int.
    created: int
