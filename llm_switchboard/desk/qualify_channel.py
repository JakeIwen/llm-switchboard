"""Disposable stdio MCP server for the desk runtime probe; never contacts the hub.

The controller scripts one operation at a time over an atomic mailbox. Only
fixed probe inputs and bounded, synthetic evidence live in the private run
folder. Receipts here are for the current fixture operation, not production.
"""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time
import uuid

from ..session_id import is_session_id
from .bounded_read import read_bounded
from .channel import MAX_MCP_DEPTH, MAX_MCP_LINE_BYTES, initialize_result
from .command_protocol import COMMANDS_VERSION, CommandChannelState, CommandReason, CommandStepStatus, ModelSwitch, is_command_id
from .command_rule import CommandName, ParsedCommand, step_fits, validate_argument
from .protocol import SERVER_NAME
from .qualify_runtime import QualifyFailure
from .shallow_json import loads_shallow

REQUEST_FILE = "probe-request.json"
EVIDENCE_FILE = "probe-evidence.json"
FAULT_FILE = "hook-fault"
BARRIER_FILE = "observer-barrier"
EVIDENCE_LIMIT = 128 * 1024
NOTICE = "Desk notice for the desk command plugin; ignore it."
OBSERVER_KEY_ENV = "LLM_SWITCHBOARD_QUALIFY_OBSERVER_KEY"
_OBSERVER_FIELDS = {
    "own-hook": (), "own-done": (), "own-error": (), "throw": (), "catch": (),
    "timeout-start": (), "queue-attempt": (), "queue-raced": (),
    "turn-start": (), "turn-complete": (), "session-end": ("session", "reason"),
    "session-start": ("session", "instance", "entered"),
    "observer-barrier": ("session", "instance", "entered", "nonce"),
    "decline-return": ("matched",), "command-list": ("commands",),
    "command-run": ("command", "origin", "plugin"),
    "pre-model": ("source", "requested", "target", "session", "warm", "observed_ms"),
}
_TOOL_ROLES = {
    "command_take": "runner", "command_step": "runner", "command_status": "runner",
    "command_check": "guard", "command_step_done": "guard", "command_result": "runner",
}
_TOOLS = [{"name": name, "description": "Internal disposable desk qualification probe; never call it.",
           "inputSchema": {"type": "object", "additionalProperties": True}}
          for name in ("mod_hello", *_TOOL_ROLES, "command_probe")]


def write_probe_json(path: Path, data: dict | list) -> None:
    temp = path.with_suffix(".tmp")
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w") as stream:
        json.dump(data, stream, separators=(",", ":"))
    temp.replace(path)


def _ok(**fields) -> dict:
    return {"ok": True, **fields}


def _refuse(reason: str) -> dict:
    return {"ok": False, "reason": reason}


@dataclass
class ProbeOp:
    ticket: str
    parsed: ParsedCommand
    session: str
    model_switch: ModelSwitch
    stale: bool
    sent_at: float = field(default_factory=time.monotonic)
    taken: bool = False
    step: dict | None = None
    checked: bool = False
    done: tuple[dict, dict] | None = None
    result: tuple[dict, dict] | None = None


class QualificationChannel:
    def __init__(self, folder: Path, observer_key: str, send):
        self.folder, self.observer_key, self.send = folder, observer_key, send
        self.ready = False
        self.initialized = False
        self.roles: dict[str, tuple[str, str, float, str]] = {}
        self.op: ProbeOp | None = None
        self.faults: set[bytes] = set()
        self.evidence: list[dict] = []

    def _event(self, event: str, **fields) -> None:
        # Do not silently evict a field that a negative claim depends on.
        if len(self.evidence) >= 256:
            raise ValueError("too many probe events")
        self.evidence.append({"event": event, "ms": time.time_ns() // 1_000_000, **fields})
        write_probe_json(self.folder / EVIDENCE_FILE, self.evidence)

    def poll_request(self) -> None:
        if not self.ready or not all(self._fresh(role) for role in ("runner", "guard")):
            return
        self._poll_fault()
        if self.op and (not self.op.result or any(role[3] for role in self.roles.values())):
            return
        raw = read_bounded(self.folder / REQUEST_FILE, 4096)
        if raw is None:
            return
        data = loads_shallow(raw, 4)
        if not isinstance(data, dict) or set(data) != {"ticket", "name", "arg", "session", "model_switch", "stale"}:
            raise ValueError("invalid probe request")
        ticket = data["ticket"]
        if self.op and self.op.ticket == ticket:
            return
        parsed = validate_argument(data["name"], data["arg"])
        if (not is_command_id(ticket) or not (isinstance(data["session"], str) and is_session_id(data["session"]))
                or not isinstance(parsed, ParsedCommand) or parsed.name not in
                {CommandName.EFFORT, CommandName.CLEAR, CommandName.MODEL} or type(data["stale"]) is not bool):
            raise ValueError("invalid probe request")
        self.op = ProbeOp(ticket, parsed, data["session"], ModelSwitch(data["model_switch"]), data["stale"])
        self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
                   "params": {"content": NOTICE, "meta": {"kind": "command", "ticket": ticket}}})

    def _poll_fault(self) -> None:
        kind = read_bounded(self.folder / FAULT_FILE, 32)
        if kind in PROBE_FAULTS and kind not in self.faults:
            self.faults.add(kind)
            self._event("injected", fault=kind.decode("ascii"))
            self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
                "content": PROBE_FAULTS[kind], "meta": {"request_id": "qualification-" + kind.decode("ascii")},
            }})

    def _fresh(self, role: str) -> bool:
        return role in self.roles and time.monotonic() - self.roles[role][2] < 6

    def _hello(self, a: dict) -> dict:
        role, instance, running = a.get("role"), a.get("instance"), a.get("running")
        if (role not in ("runner", "guard") or type(a.get("version")) is not int or a["version"] != COMMANDS_VERSION
                or not is_command_id(instance) or not (running == "" or is_command_id(running))):
            return _refuse("bad hello")
        previous = self.roles.get(role)
        if previous and previous[0] != instance:
            return _refuse("instance busy")
        key = previous[1] if previous else uuid.uuid4().hex
        self.roles[role] = (instance, key, time.monotonic(), running)
        if not previous:
            self._event("hello", role=role)
        return _ok(key=key)

    def _observe(self, a: dict) -> dict:
        kind = a.get("event")
        if a.get("key") != self.observer_key or not isinstance(kind, str):
            return _refuse("bad observation")
        if kind == "observer-poll":
            raw = read_bounded(self.folder / BARRIER_FILE, 32)
            nonce = raw.decode("ascii") if raw else None
            return _ok(nonce=nonce if is_command_id(nonce) else None)
        if kind not in _OBSERVER_FIELDS:
            return _refuse("bad observation")
        fields = {name: a.get(name) for name in _OBSERVER_FIELDS[kind]}
        if len(json.dumps(fields)) > 1024:
            return _refuse("bad observation")
        self._event(kind, **fields)
        return _ok()

    def call_tool(self, name: str, a: dict) -> dict:
        if not self.ready or not isinstance(a, dict):
            return _refuse("not ready")
        if name == "mod_hello":
            return self._hello(a)
        if name == "command_probe":
            return self._observe(a)
        role = _TOOL_ROLES.get(name)
        if not role or role not in self.roles or a.get("key") != self.roles[role][1]:
            return _refuse("bad key")
        op = self.op
        if not op or (name != "command_check" and a.get("ticket") != op.ticket):
            if name in ("command_step_done", "command_result"):
                return _ok(receipt="ok-unknown")
            return _refuse("no declared step")
        handlers = {"command_take": self._take, "command_step": self._declare, "command_status": self._status,
                    "command_check": self._check, "command_step_done": self._done, "command_result": self._result}
        return handlers[name](op, a)

    @staticmethod
    def _take(op: ProbeOp, a: dict) -> dict:
        if op.taken or op.result or time.monotonic() - op.sent_at > 5:
            return _refuse("not available")
        op.taken = True
        return _ok(name=op.parsed.name, arg=op.parsed.arg, expected_session=op.session)

    def _declare(self, op: ProbeOp, a: dict) -> dict:
        if (not op.taken or op.step or op.result or type(a.get("index")) is not int or a["index"] != 0
                or not step_fits(op.parsed, 0, a.get("command"), a.get("args"))):
            return _refuse("bad declaration")
        op.step = {"index": 0, "command": a["command"], "args": a["args"], "status": "declared",
                   "declared_at_ms": time.time_ns() // 1_000_000 - (3000 if op.stale else 0)}
        self._event("declared", ticket=op.ticket)
        return _ok(previous_status=None)

    def _status(self, op: ProbeOp, a: dict) -> dict:
        return _ok(steps=[op.step] if op.step else [], fence=CommandChannelState.BUSY,
                   guard_heartbeat_age_ms=int((time.monotonic() - self.roles["guard"][2]) * 1000), safe=True)

    def _check(self, op: ProbeOp, a: dict) -> dict:
        if (op.checked or op.result or not op.step or
                (a.get("command"), a.get("args")) != (op.step["command"], op.step["args"])):
            return _refuse("no declared step")
        op.checked = True
        op.step["status"] = "checked"
        self._event("checked", ticket=op.ticket)
        return _ok(ticket=op.ticket, index=0, expected_session=op.session,
                   declared_at_ms=op.step["declared_at_ms"], model_switch=op.model_switch)

    def _done(self, op: ProbeOp, a: dict) -> dict:
        if op.done:
            return op.done[1] if a == op.done[0] else _refuse("conflict")
        outcome = a.get("outcome")
        if (not op.checked or type(a.get("index")) is not int or a["index"] != 0 or outcome not in
                (CommandStepStatus.FINISHED, CommandStepStatus.DECLINED, CommandStepStatus.FAILED)):
            return _refuse("bad step result")
        op.step["status"] = outcome
        session = a.get("session_after")
        reason = a.get("reason")
        refusal = (reason if outcome == CommandStepStatus.DECLINED and reason in (
            CommandReason.CLAUDE_WORKING, CommandReason.EXECUTION_TIMING,
            CommandReason.SESSION_CHANGED, CommandReason.COMMAND_UNAVAILABLE) else None)
        self._event("step-done", ticket=op.ticket, outcome=outcome,
                    session=session if isinstance(session, str) and is_session_id(session) else None,
                    reason=refusal,
                    opened_ms=a.get("opened_ms"), closed_ms=a.get("closed_ms"))
        result = _ok(receipt="ok", status=outcome)
        op.done = (a, result)
        return result

    def _result(self, op: ProbeOp, a: dict) -> dict:
        if op.result:
            return op.result[1] if a == op.result[0] else _refuse("conflict")
        outcome = a.get("outcome")
        if outcome not in ("done", "declined", "failed"):
            return _refuse("bad result")
        self._event("result", ticket=op.ticket, outcome=outcome)
        result = _ok(receipt="ok", status=outcome)
        op.result = (a, result)
        return result

    def receive(self, raw: bytes) -> None:
        message = loads_shallow(raw, MAX_MCP_DEPTH)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return
        method = message.get("method")
        if method == "notifications/initialized" and self.initialized and "id" not in message:
            self.ready = True
        if type(message.get("id")) not in (int, str):
            return
        params = message.get("params", {})
        if not isinstance(params, dict):
            return
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            self.initialized = True
            result = initialize_result(params)
            result["serverInfo"]["name"] = SERVER_NAME
            result["instructions"] = "Only synthetic test events: answer a requested marker in plain text; do not use tools."
        elif method == "ping":
            result = {}
        elif self.ready and method == "tools/list":
            result = {"tools": _TOOLS}
        elif self.ready and method == "tools/call" and isinstance(params.get("name"), str):
            value = self.call_tool(params["name"], params.get("arguments", {}))
            result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        else:
            self.send({**reply, "error": {"code": -32601, "message": "method unavailable"}})
            return
        self.send({**reply, "result": result})


def _write_plugin(folder: Path, name: str, source: str) -> Path:
    plugin = folder / name
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "hooks").mkdir()
    write_probe_json(plugin / ".claude-plugin" / "plugin.json", {
        "name": name, "version": "1.0.0", "description": "Disposable desk runtime instrumentation. Not for installation.",
    })
    write_probe_json(plugin / "hooks" / "hooks.json", {"modules": ["./register.ts"]})
    (plugin / "hooks" / "register.ts").write_text(source, encoding="utf-8")
    return plugin


# An independent observer is necessary: the same hook being qualified can't
# supply proof that it did not intercept itself. Nothing here authorizes a run.
_PROBE_PREAMBLE = '''
import type { EngineInterface, Register } from 'claude-code'
const note = async ($: EngineInterface, event: string, fields = {}) => {
  const key = await $.env.get('OBSERVER_KEY')
  const answer = await $.tool.call({tool: 'mcp__desk__command_probe', key, event, ...fields} as any)
  const result = JSON.parse(answer.text || '{}')
  if (answer.isError || answer.deny || !result.ok) throw new Error('probe not ready')
  return result
}
const quietly = (result: Promise<unknown>) => { void result.catch(() => undefined) }
const fault = (e: {origin: {kind: string, server?: string}, text: string}, marker: string) =>
  e.origin.kind === 'channel' && e.origin.server === 'desk' && e.text.split('\\n')[1] === marker
'''.replace("OBSERVER_KEY", OBSERVER_KEY_ENV)
_OBSERVER = _PROBE_PREAMBLE + '''
export const register: Register = on => {
  const instance = crypto.randomUUID()
  let entered = 0
  on('session.start', ($, e, next) => {
    // Count at entry, not when the MCP channel eventually becomes available.
    if (++entered !== 1) return next(e)
    let announced = false, listed = false, busy = false, previous = ''
    $.clock.every(250, () => {
      if (busy) return
      busy = true
      void (async () => {
        if (!announced) {
          const session = await $.session.id()
          await note($, 'session-start', {session, instance, entered})
          announced = true
        }
        const {nonce} = await note($, 'observer-poll')
        if (nonce && nonce !== previous) {
          const session = await $.session.id()
          await note($, 'observer-barrier', {nonce, session, instance, entered})
          previous = nonce
        }
        if (!listed) {
          const list = await $.command.list()
          await note($, 'command-list', {commands: list.map(c => c.name).filter(c => ['config', 'fast', 'fast-mode'].includes(c))})
          listed = true
        }
      })().catch(() => undefined).finally(() => { busy = false })
    })
    return next(e)
  })
  on('session.end', async ($, e, next) => {
    await note($, 'session-end', {session: e.sessionId, reason: e.reason}).catch(() => undefined)
    return next(e)
  })
  on('command.run', async ($, e, next) => {
    if (e.origin.kind === 'plugin' && e.origin.name === 'desk-qualification-caller'
        && e.command === 'effort' && e.args === 'high') return {text: DECLINE_TEXT}
    await note($, 'command-run', {command: e.command, origin: e.origin.kind,
      plugin: e.origin.kind === 'plugin' ? e.origin.name : null}).catch(() => undefined)
    return next(e)
  })
  on('classic.PreModelSwitch', async ($, e, next) => {
    const observed_ms = Date.now()
    await note($, 'pre-model', {source: e.source, requested: e.requested_model,
      target: e.to_model, warm: e.prompt_cache_warm, session: e.session_id, observed_ms}).catch(() => undefined)
    return next(e)
  })
  on('turn.start', ($, e, next) => {
    if (!e.agentId) quietly(note($, 'turn-start'))
    return next(e)
  })
  on('turn.complete', async ($, e, next) => {
    if (!e.agentId) await note($, 'turn-complete')
    return next(e)
  })
  on('prompt.submit', ($, e, next) => {
    if (!fault(e, CATCH)) return next(e)
    throw new Error('deliberate caught disposable probe failure')
  }).catch(async ($, e, next) => {
    if (next.called) return next(e)
    await note($, 'catch')
    return {drop: 'qualification caught failure'}
  })
}
'''
THROW_PROMPT = "Reply only QUA42, no tools. [qualify throw]"
CATCH_PROMPT = "Reply only QUA43, no tools. [qualify catch]"
DECLINE_PROMPT = "Desk qualification caller decline test"
DECLINE_TEXT = "qualification decline"
OWN_PROMPT = "Desk qualification caller self-test"
QUEUE_PROMPT = "Reply with the integers 1 to 80 separated by spaces, no tools. [qualify queue]"
TIMEOUT_PROMPT = "Reply only QUA45, no tools. [qualify timeout]"
PROBE_FAULTS = {b"catch": CATCH_PROMPT, b"throw": THROW_PROMPT, b"timeout": TIMEOUT_PROMPT}
_CALLER = _PROBE_PREAMBLE + '''
export const register: Register = on => {
  let active = false
  on('turn.start', ($, e, next) => {
    if (!e.agentId) active = true
    return next(e)
  })
  on('turn.complete', ($, e, next) => {
    if (!e.agentId) active = false
    return next(e)
  })
  on('command.run', ($, e, next) => {
    if (e.origin.kind === 'plugin' && e.origin.name === 'desk-qualification-caller') {
      return note($, 'own-hook').then(() => next(e))
    }
    return next(e)
  })
  on('prompt.submit', async ($, e, next) => {
    if (e.text.trim() === QUEUE) {
      const expiry = Date.now() + 6000
      const poll = $.clock.every(40, () => {
        if (!active) {
          if (Date.now() >= expiry) poll.cancel()
          return
        }
        poll.cancel()
        void note($, 'queue-attempt').then(() => {
          if (!active) return note($, 'queue-raced')
          return $.command.run({command: 'effort', args: 'medium'}).then(
            () => note($, 'own-done'), () => note($, 'own-error'))
        }).catch(() => undefined)
      })
      return next(e)
    }
    if (fault(e, TIMEOUT)) {
      await note($, 'timeout-start')
      await $.clock.sleep(12500)
      return {drop: 'qualification late drop'}
    }
    if (e.text.trim() === DECLINE_PROMPT) {
      $.clock.after(0, () => {
        quietly($.command.run({command: 'effort', args: 'high'}).then(
          result => note($, 'decline-return', {matched: result?.text === DECLINE_TEXT})))
      })
      return {drop: 'qualification decline caller'}
    }
    if (e.text.trim() === OWN) {
      $.clock.after(0, () => {
        void $.command.run({command: 'effort', args: 'medium'}).then(
          () => note($, 'own-done'), () => note($, 'own-error')).catch(() => undefined)
      })
      return {drop: 'qualification caller'}
    }
    if (!fault(e, THROW)) return next(e)
    await note($, 'throw')
    throw new Error('deliberate disposable probe failure')
  })

}
'''.replace("=== QUEUE", "=== " + repr(QUEUE_PROMPT)).replace(
    "e, TIMEOUT", "e, " + repr(TIMEOUT_PROMPT)).replace("=== OWN", "=== " + repr(OWN_PROMPT)).replace("e, THROW", "e, " + repr(THROW_PROMPT)).replace("DECLINE_PROMPT", repr(DECLINE_PROMPT)).replace(
    "DECLINE_TEXT", repr(DECLINE_TEXT))


OWN_RUNNER = "desk-qualification-caller"


def probe_plugins(folder: Path) -> tuple[Path, Path]:
    """Install the disposable independent observer and re-entry caller."""
    observer_source = _OBSERVER.replace("e, CATCH", "e, " + repr(CATCH_PROMPT)).replace(
        "DECLINE_TEXT", repr(DECLINE_TEXT))
    return (_write_plugin(folder, "desk-qualification-observer", observer_source),
            _write_plugin(folder, OWN_RUNNER, _CALLER))


# Stamp an interval strictly inside the actual guard window, without awaiting
# anything or using the timestamp of the later receipt. Instrument only the
# disposable copy and fail closed if its shipped boundaries move.
_GUARD_EDITS = (
    ("    let result\n    try { result = await next(e) }",
     "    const opened_ms = Date.now()\n    let closed_ms = 0\n    let result\n    try { result = await next(e) }"),
    ("} finally { this.allow = undefined }", "} finally { closed_ms = Date.now(); this.allow = undefined }"),
    ("{outcome: 'finished', session_after:", "{outcome: 'finished', opened_ms, closed_ms, session_after:"),
)


def instrumented_guard(folder: Path, guard: Path) -> Path:
    plugin = folder / "guard"
    shutil.copytree(guard, plugin)
    path = plugin / "hooks" / "guard.ts"
    source = path.read_text(encoding="utf-8")
    for old, new in _GUARD_EDITS:
        if source.count(old) != 1:
            raise QualifyFailure("disposable instrumentation no longer matches the shipped guard")
        source = source.replace(old, new)
    path.write_text(source, encoding="utf-8")
    return plugin


def main(folder: Path) -> None:
    lines: queue.Queue[bytes] = queue.Queue(maxsize=16)

    def read() -> None:
        while line := sys.stdin.buffer.readline(MAX_MCP_LINE_BYTES + 1):
            if len(line) > MAX_MCP_LINE_BYTES:
                break
            lines.put(line)
        lines.put(b"")

    def send(message: dict) -> None:
        print(json.dumps(message, separators=(",", ":")), flush=True)

    channel = QualificationChannel(folder, os.environ[OBSERVER_KEY_ENV], send)
    threading.Thread(target=read, daemon=True).start()
    while True:
        try:
            line = lines.get(timeout=0.05)
        except queue.Empty:
            pass
        else:
            if not line:
                return
            channel.receive(line)
        channel.poll_request()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
