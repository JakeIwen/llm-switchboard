"""The desk channel server: an MCP server over stdio (newline-delimited
JSON-RPC 2.0, written by hand so every Claude launch stays fast) plus a
client of the hub's channel socket.

Claude starts one per enrolled session. Events from the hub become
`notifications/claude/channel`; the `reply` tool sends Claude's answer back to
the hub. It never declares the permission-relay capability. Prompt and reply
text is never logged: stderr carries ids and reasons only.
Standard library only (`bin/desk-channel` runs it under `python -I`).
"""

from enum import StrEnum
import json
import os
import signal
import socket
import sys
import threading
import time

from pathlib import Path

from . import channel_commands, protocol
from .command_protocol import COMMANDS_VERSION, CommandReason
from .channel_parent import ChannelHello, ChannelParent
from .config import DeskConfig
from .launch_options import desk_mods
from .linux_process import read_process
from .model import valid_channel_identity
from .session_identity import installed_claude_path
from .protocol import MessageType
from .shallow_json import loads_shallow

VERSION = "0.1.0"
FALLBACK_PROTOCOL_VERSION = "2025-06-18"
REPLY_WAIT_SECONDS = 10
BACKOFF_FIRST_SECONDS = 1
BACKOFF_MAX_SECONDS = 30
# How long to wait for the hub's welcome or refusal after sending hello.
WELCOME_WAIT_SECONDS = 5
# Socket read granularity: bounds how late a heartbeat or idle check can run.
POLL_SECONDS = 0.5
COMMAND_RESULT_RETRY_SECONDS = 2
# Concurrent tools/call handlers (each can wait REPLY_WAIT_SECONDS); more are refused.
MAX_CONCURRENT_CALLS = 8
# Claude's JSON-RPC messages (initialize's capabilities, a tool call's
# arguments) nest a few levels; anything far deeper is not a request we answer.
MAX_MCP_DEPTH = 64
JSONRPC_BUSY = -32000
# Cap on one MCP request line from Claude. Larger than the hub protocol's line cap
# because a valid reply (32 KiB text) is JSON-escaped up to 6x on the way in, so
# this must not turn a refusable reply into a silently dropped request.
MAX_MCP_LINE_BYTES = 1024 * 1024

REPLY_TOOL_SCHEMA = {
    "name": protocol.REPLY_TOOL,
    "description": "Send the answer to a voice desk message back to Jacob's desk. Call it exactly once per message.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "request_id": {"type": "string", "description": "request_id from the channel tag"},
            "text": {"type": "string", "description": "your full answer"},
            "spoken": {"type": "string", "description": protocol.SPOKEN_DESCRIPTION},
        },
        "required": ["request_id", "text", "spoken"],
    },
}


class UndeliverableReason(StrEnum):
    """Why the channel did not write an event to Claude's stdin: the reason
    its `undeliverable` frame carries to the hub. The Mac relay classifies
    each into a wire code (link_protocol.LINK_CODES)."""
    SESSION_FILE = "the parent's session file is missing or unreadable"
    SESSION_CHANGED = "the parent's session changed since hello"
    STDOUT_CLOSED = "stdout closed"


def log(message: str) -> None:
    print(f"desk-channel: {message}", file=sys.stderr, flush=True)


class StdoutWriter:
    """Events and responses come from different threads; one lock keeps lines whole."""

    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, message: dict) -> bool:
        return self.send_guarded(message, None) is None

    def send_guarded(self, message: dict, guard) -> str | None:
        """Writes the line unless `guard()` (run under the write lock, right before the
        write) returns a refusal reason. None when written, else the reason."""
        def write_if_allowed(write):
            reason = guard() if guard is not None else None
            if reason is not None:
                return reason
            return None if write() else UndeliverableReason.STDOUT_CLOSED

        return self.transact(message, write_if_allowed)

    def transact(self, message: dict, decide):
        """Invoke a decision with a single write of the prepared line, under stdout's lock."""
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode()
        with self._lock:
            def write() -> bool:
                try:
                    count = self._stream.write(data)
                    self._stream.flush()
                    return count == len(data)
                except (OSError, ValueError):
                    return False

            return decide(write)


class HubLink:
    """The socket to the hub: reconnects for as long as the process lives."""

    def __init__(self, config: DeskConfig, session_id: str, writer: StdoutWriter,
                 heartbeat_seconds: float = protocol.HEARTBEAT_SECONDS,
                 idle_timeout_seconds: float = protocol.IDLE_TIMEOUT_SECONDS, *, platform: str | None = None):
        self._socket_path = str(config.channel_socket)
        self._parent = ChannelParent(config, session_id)
        self._writer = writer
        self._heartbeat = heartbeat_seconds
        self._idle_timeout = idle_timeout_seconds
        self._lock = threading.Lock()  # guards _sock, _welcomed, _pending and sends
        self._sock: socket.socket | None = None
        self._welcomed = False
        self._pending: dict[str, dict] = {}
        self._commands = self._start_commands(config) if _is_linux(platform) else None
        # Only the socket loop changes this, including across failed attempts.
        self._last_command_welcome = False

    def _start_commands(self, config: DeskConfig) -> channel_commands.ChannelCommands:
        parent = read_process(config.proc_dir, self._parent.pid)
        if parent is None or parent.start != self._parent.start:
            return channel_commands.ChannelCommands(mods=False)
        mods = desk_mods(parent.argv, config.launch_flags, config.mod_flags) is True
        version = ""
        if installed_claude_path(parent.exe, config.claude_versions_dir.resolve()):
            name = Path(parent.exe).name
            version = name if len(name) <= 64 else ""
        return channel_commands.ChannelCommands(mods=mods, claude_version=version)

    # --- used by the MCP side ---

    def start(self) -> None:
        threading.Thread(target=self._run, name="hub-link", daemon=True).start()

    def call_command(self, name: str, arguments: object) -> dict:
        if self._commands is None:
            return {"ok": False, "reason": CommandReason.COMMAND_UNAVAILABLE}
        return self._commands.call(name, arguments)

    def send_reply(self, request_id: str, text: str, spoken: str) -> str | None:
        """None when the hub confirmed the delivery, else the reason it didn't."""
        waiter = {"done": threading.Event(), "ok": False, "reason": ""}
        with self._lock:
            if not self._welcomed or self._sock is None:
                return "not connected to the desk hub; the reply was not delivered"
            if request_id in self._pending:
                # The hub's reply_result is matched by request id, so a second call
                # would steal or overwrite the first call's answer.
                return "a reply for this request is already in flight; wait for its result"
            self._pending[request_id] = waiter
            sock = self._sock
        try:
            self._send(sock, MessageType.REPLY, request_id=request_id, text=text, spoken=spoken)
        except OSError:
            self._forget(request_id, waiter)
            return "not connected to the desk hub; the reply was not delivered"
        if not waiter["done"].wait(REPLY_WAIT_SECONDS):
            self._forget_and_reset_link(request_id, waiter, sock)
            return "the desk hub did not confirm the reply in time; delivery unconfirmed; the hub link was reset"
        self._forget(request_id, waiter)
        return None if waiter["ok"] else (waiter["reason"] or "the desk hub refused the reply")

    def _forget_and_reset_link(self, request_id: str, waiter: dict, sock: socket.socket) -> None:
        """Drop the hub link after an uncertain reply. The hub's reply_result carries only
        the request id, so a late ack from this attempt could otherwise be taken for a
        retry's; the hub marks the request unknown on disconnect and refuses a retry
        from the new connection."""
        # One critical section: a concurrent call must not register a waiter between
        # removing ours and retiring the socket, or it would ride the doomed link.
        with self._lock:
            if self._pending.get(request_id) is waiter:
                del self._pending[request_id]
            if self._sock is sock:
                self._sock, self._welcomed = None, False
        try:
            sock.shutdown(socket.SHUT_RDWR)  # wakes the serve loop; it closes and reconnects
        except OSError:
            pass

    # --- connection loop ---

    def _forget(self, request_id: str, waiter: dict) -> None:
        """Removes the call's own waiter only; a replacement under the same id stays."""
        with self._lock:
            if self._pending.get(request_id) is waiter:
                del self._pending[request_id]

    def _send(self, sock: socket.socket, kind: MessageType, **fields) -> None:
        data = protocol.encode(kind, **fields)
        with self._lock:
            sock.sendall(data)

    def _run(self) -> None:
        backoff = BACKOFF_FIRST_SECONDS
        while True:
            welcomed = False
            try:
                welcomed = self._connect_and_serve()
            except (OSError, protocol.FrameError) as exc:
                log(f"hub link ended: {type(exc).__name__}")
            if welcomed:
                backoff = BACKOFF_FIRST_SECONDS
            time.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX_SECONDS)

    def _connect_and_serve(self) -> bool:
        hello = self._parent.propose()
        self._report_without_registration(hello)
        if hello is None:
            return False
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        welcomed = False
        try:
            sock.settimeout(WELCOME_WAIT_SECONDS)
            sock.connect(self._socket_path)
            kind, fields = hello.frame()
            sock.sendall(protocol.encode(kind, **fields))
            reader = LineReader(sock)
            kind, message = protocol.decode(reader.read_line(WELCOME_WAIT_SECONDS))
            if kind is MessageType.REFUSED:
                log(f"hub refused this session: {str(message.get('reason', ''))[:80]}")
                return False
            if kind is not MessageType.WELCOME:
                log("hub answered hello with something else")
                return False
            commands = self._commands is not None and message.get("commands") == COMMANDS_VERSION
            self._last_command_welcome = commands
            frames = _CommandFrames() if commands else None
            if frames is not None:
                # Publish neither replies nor pings before the first command state.
                self._sync_commands(sock, frames)
            with self._lock:
                self._sock, self._welcomed = sock, True
            welcomed = True
            log("connected to the desk hub")
            self._serve(sock, reader, hello, frames)
        finally:
            with self._lock:
                self._sock, self._welcomed = None, False
                waiting = list(self._pending.values())
                self._pending.clear()
            for waiter in waiting:
                waiter["reason"] = "connection to the desk hub dropped; delivery unconfirmed"
                waiter["done"].set()
            sock.close()
            if not welcomed:
                self._report_without_registration(hello, after_failed_hello=True)
        return welcomed

    def _command_snapshot(self):
        session = None
        if self._commands.waiting_for_clear():
            entry = self._parent.entry()
            if entry and self._parent.matches_start(entry) and isinstance(entry.get("sessionId"), str):
                session = entry["sessionId"]
        return self._commands.snapshot(session)

    def _sync_commands(self, sock: socket.socket, frames: "_CommandFrames") -> None:
        state, pending = self._command_snapshot()
        if state != frames.state:
            self._send(sock, MessageType.COMMAND_STATE, **state)
            frames.state = state
        frames.results = {item.payload["op_id"]: frames.results.get(item.payload["op_id"], 0)
                          for item in pending}
        for result in pending:
            op_id = result.payload["op_id"]
            if time.monotonic() >= frames.results[op_id]:
                kind = MessageType.COMMAND_RESULT if result.notice_written else MessageType.COMMAND_UNDELIVERABLE
                self._send(sock, kind, **result.payload)
                frames.results[op_id] = time.monotonic() + COMMAND_RESULT_RETRY_SECONDS

    def _report_without_registration(self, hello: ChannelHello | None, *, after_failed_hello: bool = False) -> None:
        if (not self._last_command_welcome
                or not valid_channel_identity(self._parent.pid, self._parent.start)):
            return
        _, pending = self._command_snapshot()
        for result in pending:
            # Prefer the registered path for a written notice in the same session.
            # If hello fails, the verified report socket can still settle it.
            wait_for_hello = (result.notice_written and hello is not None
                              and (hello.launch_id is None or result.session == hello.session_id))
            if wait_for_hello != after_failed_hello:
                continue  # Try each piece of evidence only once per connection attempt.
            evidence = {"result" if result.notice_written else "undeliverable": result.payload}
            # This socket never publishes a registration. An older hub may close
            # it without a response; retain the evidence for a later retry.
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(WELCOME_WAIT_SECONDS)
                    sock.connect(self._socket_path)
                    self._send(sock, MessageType.COMMAND_REPORT, parent_pid=self._parent.pid,
                               parent_start=self._parent.start, **evidence)
                    kind, message = protocol.decode(LineReader(sock).read_line(WELCOME_WAIT_SECONDS))
                    if kind is MessageType.COMMAND_ACK and message["op_id"] == result.payload["op_id"]:
                        self._commands.acknowledge(message["op_id"])
            except (OSError, protocol.FrameError):
                return

    def _serve(self, sock: socket.socket, reader: "LineReader", hello: ChannelHello,
               frames: "_CommandFrames | None") -> None:
        last_rx = last_tx = time.monotonic()
        while True:
            now = time.monotonic()
            if now - last_rx > self._idle_timeout:
                log("hub link idle; reconnecting")
                return
            if frames is not None:
                self._sync_commands(sock, frames)
            if now - last_tx >= self._heartbeat:
                self._send(sock, MessageType.PING)
                last_tx = now
            try:
                line = reader.read_line(POLL_SECONDS)
            except TimeoutError:
                continue
            last_rx = time.monotonic()
            kind, message = protocol.decode(line)
            if not self._handle(sock, kind, message, hello, frames):
                return

    def _handle(self, sock: socket.socket, kind: MessageType, message: dict, hello: ChannelHello,
                frames: "_CommandFrames | None") -> bool:
        """False when the link must be dropped."""
        if kind is MessageType.PING:
            self._send(sock, MessageType.PONG)
        elif kind is MessageType.EVENT:
            return self._deliver_event(sock, message, hello)
        elif kind is MessageType.COMMAND and frames is not None:
            return self._deliver_command(sock, message, hello, frames)
        elif kind is MessageType.COMMAND_ACK and frames is not None and message["op_id"] in frames.results:
            self._commands.acknowledge(message["op_id"])
            del frames.results[message["op_id"]]
        elif kind is MessageType.REPLY_RESULT:
            with self._lock:
                waiter = self._pending.get(message.get("request_id"))
            if waiter is not None:
                waiter["ok"] = message.get("ok") is True
                waiter["reason"] = str(message.get("reason") or "")
                waiter["done"].set()
        return True

    def _session_still_ours(self, hello: ChannelHello) -> str | None:
        """None while our parent's registry entry names the session we said hello with.
        /clear keeps this process alive but moves the parent to a new session, and
        the hub's earlier check cannot see that."""
        entry = self._parent.entry()
        if entry is None or (hello.launch_id is not None and not self._parent.matches_start(entry)):
            return UndeliverableReason.SESSION_FILE
        if entry.get("sessionId") != hello.session_id:
            return UndeliverableReason.SESSION_CHANGED
        return None

    def _deliver_command(self, sock: socket.socket, message: dict, hello: ChannelHello, frames: "_CommandFrames") -> bool:
        ticket = channel_commands.new_ticket()

        def reserve_then_write(write):
            if message["expected_session"] != hello.session_id or self._session_still_ours(hello):
                return False, CommandReason.SESSION_CHANGED
            return self._commands.notice(message, ticket, write)

        written, reason = self._writer.transact({
            "jsonrpc": "2.0", "method": "notifications/claude/channel",
            "params": {"content": channel_commands.NOTICE_CONTENT, "meta": {"kind": "command", "ticket": ticket}},
        }, reserve_then_write)
        op_id = message["op_id"]
        if reason is not None:
            if not self._commands.retain_non_delivery(message, reason):
                return False
            self._send(sock, MessageType.COMMAND_UNDELIVERABLE, op_id=op_id, reason=reason)
            frames.results[op_id] = time.monotonic() + COMMAND_RESULT_RETRY_SECONDS
            return reason is not CommandReason.SESSION_CHANGED
        if written:
            self._send(sock, MessageType.COMMAND_DELIVERED, op_id=op_id)
        # A write error does not prove non-delivery. Report the unsafe fence,
        # not undeliverable; the hub keeps its durable unresolved record.
        return True

    def _event_guard(self, hello: ChannelHello) -> str | None:
        if self._commands is not None and self._commands.event_refused():
            return CommandReason.COMMAND_IN_PROGRESS
        return self._session_still_ours(hello)

    def _deliver_event(self, sock: socket.socket, message: dict, hello: ChannelHello) -> bool:
        request_id, content = message.get("request_id"), message.get("content")
        if not isinstance(request_id, str) or not isinstance(content, str):
            log("ignored a malformed event")
            return True
        refusal = self._writer.send_guarded({
            "jsonrpc": "2.0",
            "method": "notifications/claude/channel",
            "params": {"content": content, "meta": {"request_id": request_id}},
        }, lambda: self._event_guard(hello))
        if refusal is not None:
            log(f"event {request_id} not written: {refusal}")
            self._send(sock, MessageType.UNDELIVERABLE, request_id=request_id, reason=refusal)
            # A busy fence does not make this socket's destination stale.
            return refusal is CommandReason.COMMAND_IN_PROGRESS
        self._send(sock, MessageType.DELIVERED, request_id=request_id)
        return True


class _CommandFrames:
    """Last state sent on this socket and the next retry for unacked results."""

    def __init__(self):
        self.state: dict | None = None
        self.results: dict[str, float] = {}


def _is_linux(platform: str | None) -> bool:
    return (sys.platform if platform is None else platform).startswith("linux")


class LineReader:
    """Reads protocol lines from a socket with a deadline, never buffering past one line's cap."""

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._buffer = b""

    def read_line(self, timeout: float) -> bytes:
        """Raises TimeoutError when no whole line arrived in time; OSError on close."""
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buffer:
            if len(self._buffer) > protocol.MAX_LINE_BYTES:
                raise protocol.FrameError("line too long")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout as exc:
                raise TimeoutError from exc
            if not chunk:
                raise ConnectionResetError("hub closed the connection")
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line


# --- MCP side ---------------------------------------------------------------


def initialize_result(params: dict) -> dict:
    requested = params.get("protocolVersion") if isinstance(params, dict) else None
    return {
        "protocolVersion": requested if isinstance(requested, str) and requested else FALLBACK_PROTOCOL_VERSION,
        # No claude/channel/permission: this channel never relays permission prompts.
        "capabilities": {"experimental": {"claude/channel": {}}, "tools": {}},
        "serverInfo": {"name": protocol.SERVER_NAME, "version": VERSION},
        "instructions": protocol.CHANNEL_INSTRUCTIONS,
    }


def tool_error(reason: str) -> dict:
    return {"content": [{"type": "text", "text": reason}], "isError": True}


def validate_reply_arguments(arguments) -> tuple[str, str, str] | str:
    """The three strings, or the reason the call is refused."""
    if not isinstance(arguments, dict):
        return "arguments must be an object"
    values = [arguments.get(name) for name in ("request_id", "text", "spoken")]
    if not all(isinstance(value, str) for value in values):
        return "request_id, text and spoken must all be strings"
    request_id, text, spoken = values
    if not request_id:
        return "request_id is empty"
    try:
        text_bytes, spoken_bytes = len(text.encode("utf-8")), len(spoken.encode("utf-8"))
        request_id.encode("utf-8")
    except UnicodeEncodeError:
        return "request_id, text and spoken must be valid UTF-8 (no lone surrogates)"
    if text_bytes > protocol.MAX_REPLY_TEXT_BYTES:
        return f"text is over {protocol.MAX_REPLY_TEXT_BYTES} bytes; shorten it and call reply again"
    if spoken_bytes > protocol.MAX_SPOKEN_BYTES:
        return f"spoken is over {protocol.MAX_SPOKEN_BYTES} bytes; shorten it and call reply again"
    try:
        # JSON escaping can grow a text past the line cap even when its raw bytes fit.
        protocol.encode(MessageType.REPLY, request_id=request_id, text=text, spoken=spoken)
    except (protocol.FrameError, ValueError):
        return "the reply is too large once framed for the hub; shorten it and call reply again"
    return request_id, text, spoken


def call_reply(link: HubLink, arguments) -> dict:
    checked = validate_reply_arguments(arguments)
    if isinstance(checked, str):
        return tool_error(checked)
    request_id, text, spoken = checked
    reason = link.send_reply(request_id, text, spoken)
    if reason is not None:
        return tool_error(reason)
    return {"content": [{"type": "text", "text": "Delivered to Jacob's desk."}]}


class _Handshake(StrEnum):
    WAIT_INITIALIZE = "waiting for MCP initialize"
    WAIT_INITIALIZED = "initialize answered; waiting for MCP initialized"
    READY = "MCP initialized; starting hub link"


def _handshake_envelope(message: dict) -> bool:
    params = message.get("params", {})
    return (message.get("jsonrpc") == "2.0" and "result" not in message and "error" not in message
            and isinstance(params, dict) and isinstance(params.get("_meta", {}), dict))


def _valid_initialize(message: dict) -> bool:
    if not _handshake_envelope(message) or type(message["id"]) not in (str, int):
        return False
    params = message.get("params", {})
    info = params.get("clientInfo")
    return (isinstance(params.get("protocolVersion", FALLBACK_PROTOCOL_VERSION), str)
            and isinstance(params.get("capabilities", {}), dict)
            and ("clientInfo" not in params or (isinstance(info, dict)
                 and isinstance(info.get("name"), str) and isinstance(info.get("version"), str))))


class McpServer:
    def __init__(self, link: HubLink, writer: StdoutWriter, *, platform: str | None = None):
        self._link = link
        self._writer = writer
        self._has_commands = _is_linux(platform)
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_CALLS)
        # Only the stdin reader advances this; hub reconnects don't restart MCP.
        self._handshake = _Handshake.WAIT_INITIALIZE

    def handle_line(self, line: bytes) -> None:
        try:
            message = loads_shallow(line, MAX_MCP_DEPTH)
        except ValueError:
            return
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return
        if "id" not in message:
            if (self._handshake is _Handshake.WAIT_INITIALIZED
                    and message["method"] == "notifications/initialized" and _handshake_envelope(message)):
                self._handshake = _Handshake.READY
                log(self._handshake)
                self._link.start()
            return  # notifications need no answer
        if message["method"] != "tools/call":
            self._answer(message)  # instant; stays responsive when every call slot is busy
            return
        if not self._slots.acquire(blocking=False):
            self._error(message["id"], JSONRPC_BUSY, "too many calls in flight; retry shortly")
            return
        threading.Thread(target=self._answer_call, args=(message,), daemon=True).start()

    def _answer_call(self, message: dict) -> None:
        try:
            self._answer(message)
        finally:
            self._slots.release()

    def _answer(self, message: dict) -> None:
        try:
            self._dispatch(message)
        except Exception as exc:  # a tool call must always get an answer
            log(f"internal error: {type(exc).__name__}")
            self._error(message["id"], -32603, "internal error")

    def _initialize(self, message: dict) -> None:
        # Before readiness a retry must earn its own flushed response. After
        # readiness a repeat still gets an answer, never another link thread.
        previous = self._handshake
        if previous is not _Handshake.READY:
            self._handshake = _Handshake.WAIT_INITIALIZE
        if not _valid_initialize(message):
            rpc_id = message["id"] if type(message["id"]) in (str, int) else None
            self._error(rpc_id, -32600, "invalid request")
            return
        result = initialize_result(message.get("params", {}))
        written = self._writer.send({"jsonrpc": "2.0", "id": message["id"], "result": result})
        if written and previous is not _Handshake.READY:
            self._handshake = _Handshake.WAIT_INITIALIZED
            if previous is not self._handshake:
                log(self._handshake)

    def _dispatch(self, message: dict) -> None:
        request_id, method = message["id"], message["method"]
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if method == "initialize":
            self._initialize(message)
            return
        if method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [REPLY_TOOL_SCHEMA, *(channel_commands.tool_schemas() if self._has_commands else [])]}
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments")
            if name == protocol.REPLY_TOOL:
                result = call_reply(self._link, arguments)
            elif self._has_commands and channel_commands.is_command_tool(name):
                answer = self._link.call_command(name, arguments)
                result = {"content": [{"type": "text", "text": json.dumps(answer, separators=(",", ":"))}]}
            else:
                self._error(request_id, -32602, "unknown tool")
                return
        else:
            self._error(request_id, -32601, "method not found")
            return
        self._writer.send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id, code: int, text: str) -> None:
        self._writer.send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}})


def read_capped_line(stream) -> bytes | None:
    """One stdin line; b"" at EOF; None for an oversize line, whose remainder is
    discarded as it is read so no memory grows with it. The bound is the same
    idea as `protocol.read_line`, which cannot resume after refusing a line."""
    line = stream.readline(MAX_MCP_LINE_BYTES + 1)
    if len(line) <= MAX_MCP_LINE_BYTES or line.endswith(b"\n"):
        return line
    log("discarded an oversize line from stdin")
    while line and not line.endswith(b"\n"):
        line = stream.readline(MAX_MCP_LINE_BYTES)
    return None


def main() -> int:
    config = DeskConfig.from_env()
    if sys.platform == "darwin" and (reason := config.mac_relay_location_error()):
        log(reason)
        return 2
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda *_: sys.exit(0))
    writer = StdoutWriter(sys.stdout.buffer)
    link = HubLink(config, os.environ.get("CLAUDE_CODE_SESSION_ID", ""), writer)
    server = McpServer(link, writer)
    log(_Handshake.WAIT_INITIALIZE)
    stdin = sys.stdin.buffer
    while True:
        line = read_capped_line(stdin)
        if line is None:
            continue
        if not line:
            return 0
        server.handle_line(line)
