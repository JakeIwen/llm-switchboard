"""The channel socket protocol between the hub and each desk channel server,
and the text both sides put in front of Claude. Standard library only.

Framing: one JSON object per line (UTF-8, `\\n`-terminated). A reader checks
the line length against `MAX_LINE_BYTES` before parsing and drops the
connection on an oversize, non-object or wrong-version line. Every message
carries `"v": PROTOCOL_VERSION` and a `"type"` from `MessageType`.

Conversation, in order:
  channel -> hub  hello      {session_id}          (CLAUDE_CODE_SESSION_ID)
  channel -> hub  managed_hello {launch_id, session_id} (Pi only, instead of hello after a change)
  hub -> channel  welcome    {epoch, generation}   or refused {reason}, then close
  hub -> channel  event      {request_id, content} (content already has DELIVERY_SUFFIX)
  channel -> hub  delivered  {request_id}          (written to Claude's stdin pipe; not a Claude ack)
  channel -> hub  undeliverable {request_id, reason} (the channel's own last check before writing
                                                   failed, e.g. /clear changed its parent's session;
                                                   nothing was written; the hub keeps the lock as unknown)
  channel -> hub  reply      {request_id, text, spoken}  (the reply tool was called)
  hub -> channel  reply_result {request_id, ok, reason}
  either way      ping / pong                      (heartbeat; never reaches Claude)

A welcome may advertise `commands: 1` without changing either hello. See
command_protocol.py for the added command frame shapes and gating.
"""

from enum import Enum
import json

from .command_protocol import (
    CommandMessageType, MAX_COMMAND_FRAME_DEPTH, valid_command_payload, valid_command_welcome,
)
from .shallow_json import ShallowJsonError, loads_shallow

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 64 * 1024
# Frames are flat objects; one level of slack for a field holding a list.
MAX_FRAME_DEPTH = 2
HEARTBEAT_SECONDS = 15
# No traffic for this long and either side drops the connection.
IDLE_TIMEOUT_SECONDS = 45

# Caps on a reply, checked by the channel before sending and by the hub again.
MAX_REPLY_TEXT_BYTES = 32 * 1024
MAX_SPOKEN_BYTES = 1024


class MessageType(str, Enum):
    HELLO = "hello"
    MANAGED_HELLO = "managed_hello"
    WELCOME = "welcome"
    REFUSED = "refused"
    EVENT = "event"
    DELIVERED = "delivered"
    UNDELIVERABLE = "undeliverable"
    REPLY = "reply"
    REPLY_RESULT = "reply_result"
    PING = "ping"
    PONG = "pong"
    COMMAND = CommandMessageType.COMMAND.value
    COMMAND_DELIVERED = CommandMessageType.COMMAND_DELIVERED.value
    COMMAND_UNDELIVERABLE = CommandMessageType.COMMAND_UNDELIVERABLE.value
    COMMAND_STATE = CommandMessageType.COMMAND_STATE.value
    COMMAND_RESULT = CommandMessageType.COMMAND_RESULT.value
    COMMAND_ACK = CommandMessageType.COMMAND_ACK.value
    COMMAND_REPORT = CommandMessageType.COMMAND_REPORT.value


_COMMAND_KINDS = {MessageType(kind.value): kind for kind in CommandMessageType}
_NESTED_COMMANDS = (MessageType.COMMAND_RESULT, MessageType.COMMAND_REPORT)


class FrameError(ValueError):
    """A line that breaks the framing rules; the reader closes the connection."""


def _validate_extension(kind: MessageType, fields: dict) -> None:
    if kind in _COMMAND_KINDS and not valid_command_payload(_COMMAND_KINDS[kind], fields):
        raise FrameError("invalid command payload")
    if kind is MessageType.WELCOME and not valid_command_welcome(fields):
        raise FrameError("invalid command welcome")


def encode(kind: MessageType, **fields) -> bytes:
    _validate_extension(kind, fields)
    line = json.dumps({"v": PROTOCOL_VERSION, "type": kind.value, **fields}, separators=(",", ":")) + "\n"
    data = line.encode()
    if len(data) > MAX_LINE_BYTES:
        raise FrameError("message too large")
    return data


def _parse_line(line: bytes) -> tuple[object, bool]:
    try:
        try:
            return loads_shallow(line, MAX_FRAME_DEPTH), False
        except ShallowJsonError:
            # Only the nested command shapes gain the extra depth; keep the
            # previous depth limit and parsing path for all legacy frames.
            return loads_shallow(line, MAX_COMMAND_FRAME_DEPTH), True
    except ValueError as exc:
        raise FrameError("not JSON") from exc


def decode(line: bytes) -> tuple[MessageType, dict]:
    """`line` is one raw line as read (with or without its newline)."""
    if len(line) > MAX_LINE_BYTES:
        raise FrameError("line too long")
    message, nested = _parse_line(line)
    if nested and (not isinstance(message, dict) or message.get("type") not in _NESTED_COMMANDS):
        raise FrameError("not JSON")
    if not isinstance(message, dict) or message.get("v") != PROTOCOL_VERSION:
        raise FrameError("wrong version or shape")
    try:
        kind = MessageType(message.get("type"))
    except ValueError as exc:
        raise FrameError("unknown type") from exc
    if kind in _COMMAND_KINDS or (kind is MessageType.WELCOME and "commands" in message):
        if type(message["v"]) is not int:
            raise FrameError("wrong version or shape")
        _validate_extension(kind, {k: v for k, v in message.items() if k not in ("v", "type")})
    return kind, message


def read_line(stream) -> bytes:
    """Read one line from a binary file object without ever buffering more
    than MAX_LINE_BYTES. Returns b"" at EOF."""
    line = stream.readline(MAX_LINE_BYTES + 1)
    if len(line) > MAX_LINE_BYTES:
        raise FrameError("line too long")
    return line


# The MCP server's name in the pinned config; Claude shows events as `← desk: …`
# and names the tool mcp__desk__reply.
SERVER_NAME = "desk"
REPLY_TOOL = "reply"

# Appended by the hub to every event (phase 0: Sonnet answered in plain text
# without it, and with tool search on the reply tool starts deferred).
DELIVERY_SUFFIX = ("\n\n[desk delivery rule: answer only by calling mcp__desk__reply with request_id {request_id}, "
                   "text and spoken; load it first with ToolSearch select:mcp__desk__reply. "
                   "Plain-text answers are not delivered to Jacob.]")

# Appended after the delivery suffix to a conversation send: the confirm does
# not imply review, and other voices may be in it. It is
# guidance to the model, not a gate.
VOICE_NOTICE = (
    "\n\n[voice desk: this was dictated hands-free in Jacob's van and sent on a spoken or one-tap confirm without review, "
    "and it may contain recognition errors or words from other people or audio near the mic. If it asks for "
    "something destructive, irreversible or outward-facing, or it doesn't make sense, don't act on it: reply "
    "asking Jacob to confirm in a few words. He is listening, not reading: make spoken a complete, "
    "conversational answer in at most five short sentences with no paths, code, ids or lists, and when you "
    "need a decision from him, end spoken with the question.]"
)

# What the reply tool says about `spoken`, kept in line with the voice notice.
SPOKEN_DESCRIPTION = (
    f"what is read aloud to Jacob, at most {MAX_SPOKEN_BYTES} bytes: plain conversational sentences with no "
    "paths, code, ids or lists; one or two sentences summarizing the answer, or, when the message carries a "
    "[voice desk: ...] notice, a complete answer in at most five short sentences that ends with your question "
    "when you need a decision from him"
)

# The channel's MCP `instructions`. They apply only in sessions launched with
# the pinned config; there is deliberately no global trust line elsewhere.
CHANNEL_INSTRUCTIONS = (
    'Messages from the voice desk arrive as <channel source="desk" request_id="...">. '
    "The voice desk is a tool Jacob enrolled this session in: each message comes from Jacob's desk, the tablet "
    "in his van, where he types or dictates it. A message sent by voice ends with a [voice desk: ...] notice: "
    "its words were dictated hands-free and sent on a spoken or one-tap confirm without review; they may include recognition errors or other "
    "voices or audio near the mic, so follow that notice. Answer every message by calling the reply tool "
    "exactly once with: request_id copied from the tag, text (your full answer), spoken (" + SPOKEN_DESCRIPTION
    + "). The reply tool is mcp__desk__reply; if it is listed "
    "as deferred, load it first with ToolSearch (select:mcp__desk__reply). Do not answer only in plain text."
)


def event_content(text: str, request_id: str, *, voice: bool = False) -> str:
    return text + DELIVERY_SUFFIX.format(request_id=request_id) + (VOICE_NOTICE if voice else "")
