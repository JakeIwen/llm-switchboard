"""Pi hub command admission, hand-off, frame settlement and bounded terminal reads."""

from concurrent.futures import Future, TimeoutError as FutureTimeout
import contextlib
import copy
import logging
import os
from pathlib import Path
import threading
import time

from ..name_check import FREE, TAKEN
from ..session_id import is_session_id
from ..tmux import Tmux
from .child_process import run_bounded
from .command_fence import FILE_NAME, CommandFence, CommandFenceWriteError, FenceStatus
from .command_ops import COMMAND_REQUEST_SECONDS, CommandRequestDeadline, registration_parent
from .command_protocol import (LOGGED_COMMAND_REASONS, CommandOpState, CommandReason, CommandStepStatus, CommandTransition,
                               is_command_id, validate_command_result)
from .command_rule import CommandName, ParsedCommand, parse_command
from .linux_process import read_process
from .managed_marker import read_managed_marker
from .managed_pane import ManagedPane, TMUX_ERRORS
from .model import ChannelProcess, DeskError, valid_channel_identity
from .peer import ManagedIdentity, PeerRefused
from .protocol import MessageType, encode
from .qualification import QualificationError, read_qualifications
from .refusals import Refusal
from .session_identity import read_session_file
from .startup_identity import StartupRefusal
from .terminal_status import status_rows

log = logging.getLogger("llm_switchboard.desk")
_NAME_SECONDS = 5
_NAME_BYTES = 4096
_CAPTURE_SECONDS = 3
_CAPTURE_BYTES = 64 * 1024
_STATUS_NOTE = "status line not visible right now"
_MAX_COMMAND_JOBS = 8


def _settlement_proved(result, name) -> bool:
    if result.get("not_taken") or result.get("proof"):
        return True  # validate_command_result already checked the evidence.
    if name == CommandName.CLEAR:
        return result.get("transition") == CommandTransition.OBSERVED
    return (result["outcome"] in (CommandOpState.RAN, CommandOpState.PARTIAL) or
            result["outcome"] == CommandOpState.FAILED and
            any(step["status"] == CommandStepStatus.FAILED or step.get("reason") == CommandReason.CALLER_FAILED
                for step in result["steps"]))


class HubCommand:
    def _init_command_hub(self):
        self.command_fence = CommandFence(self.config.config_dir / FILE_NAME)
        # Keep disk transitions and the resulting routing views in the same order.
        # No reader ever takes this lock while holding the state mutex.
        self._command_ledger_lock = threading.Lock()
        self._command_jobs = threading.BoundedSemaphore(_MAX_COMMAND_JOBS)
        self._command_timers_lock = threading.Lock()
        self._command_timers: dict[int, threading.Timer] = {}
        self._command_switch_uncertain = False
        self._refresh_command_fence()

    def _initialize_command_fence(self):
        with self._command_ledger_lock:
            self.command_fence.initialize()
            self.state.set_command_fence(self._read_command_fence())

    def _read_command_fence(self):
        try:
            return self.command_fence.read()
        except OSError:
            return None

    def _refresh_command_fence(self):
        with self._command_ledger_lock:
            view = self._read_command_fence()
            self.state.set_command_fence(view)
            return view

    def _qualifications(self):
        try:
            return read_qualifications(self.config.qualified_claude_file)
        except QualificationError:
            return None

    def _remaining_command(self, deadline, cap=COMMAND_REQUEST_SECONDS) -> float:
        remaining = min(cap, deadline - self.state._elapsed())
        if remaining <= 0:
            raise CommandRequestDeadline()
        return remaining

    def check_command_bearer(self, bearer, end) -> None:
        self.state.check_command_bearer(bearer, end)

    def command(self, body: dict, bearer: str, *, entered: float | None = None) -> dict:
        """The HTTP handler waits on a receipt, not a policy lock or a socket writer."""
        end = (time.monotonic() if entered is None else entered) + COMMAND_REQUEST_SECONDS
        deadline = self.state._elapsed() + max(0, end - time.monotonic())
        if not self._command_jobs.acquire(blocking=False):
            self.check_command_bearer(bearer, end)
            raise DeskError(503, CommandReason.BUSY_RETRY)
        receipt = Future()
        worker = threading.Thread(target=self._command_job, args=(body, bearer, deadline, receipt),
                                  name="desk-command", daemon=True)
        try:
            worker.start()
        except BaseException:
            self._command_jobs.release()
            raise
        try:
            op = receipt.result(timeout=max(0, end - time.monotonic()))
        except FutureTimeout:
            return self.state.wait_command_answer(bearer, body.get("op_id"), end, admitted=False)
        except DeskError:
            self.check_command_bearer(bearer, end)
            raise
        return self.state.wait_command_answer(bearer, op.op_id, end, admitted=True)

    def command_op(self, body: dict, bearer: str) -> dict:
        return self.state.command_answer(bearer, body.get("op_id"), lookup=True)

    def _command_job(self, body, bearer, deadline, receipt):
        op = None
        try:
            op = self._admit_command_request(body, bearer, deadline)
            receipt.set_result(op)
            if op.command.name is CommandName.STATUS:
                self._answer_terminal_status(op, deadline)
            else:
                self._dispatch_command(op)
        except DeskError as exc:
            if op is None:
                receipt.set_exception(exc)
            else:
                self._cancel_unwritten(op, exc.reason)
        except Exception as exc:
            # Exceptions from a child/capture/transport must never print its input or output.
            log.error("desk: terminal command job failed (%s)", type(exc).__name__)
            if op is None:
                receipt.set_exception(DeskError(500, Refusal.INTERNAL_ERROR))
            else:
                self._cancel_unwritten(op, Refusal.INTERNAL_ERROR)
        finally:
            self._command_jobs.release()

    def _admit_command_request(self, body, bearer, deadline):
        self.state.resolve_bearer(bearer)
        command = parse_command(body.get("text"))
        if not isinstance(command, ParsedCommand):
            raise DeskError(400, command)
        op_id, ticket = body.get("op_id"), body.get("ticket")
        if not is_command_id(op_id):
            raise DeskError(400, "bad op_id")
        self._remaining_command(deadline)
        registration = self.state.command_target(ticket, op_id, bearer)
        if command.name is CommandName.RENAME:
            self._name_check(registration, command.arg, deadline)
        self._managed_command_pane(registration, deadline)
        return self.state.begin_command(ticket, op_id, bearer, registration, command,
                                        self._qualifications(), deadline)

    def _name_check(self, registration, title, deadline):
        self._remaining_command(deadline)
        pid, start = registration_parent(registration)
        entry = read_session_file(self.config.claude_sessions_dir, pid) if valid_channel_identity(pid, start) else None
        cwd = (entry or {}).get("cwd")
        if (entry is None or entry.get("pid") != pid or str(entry.get("procStart")) != start
                or entry.get("sessionId") != registration.session_id or not isinstance(cwd, str)
                or not Path(cwd).is_absolute()):
            raise DeskError(503, CommandReason.NAME_CHECK_UNAVAILABLE)
        argv = [str(self.config.repo / ".venv/bin/python"), "-P", "-m", "llm_switchboard", "name-check",
                "--cwd", cwd, "--session", registration.session_id]
        try:
            result = run_bounded(argv, env={**os.environ, "HOME": str(self.config.home), "PYTHONPATH": str(self.config.repo)},
                                 input=title.encode(), deadline_seconds=self._remaining_command(deadline, _NAME_SECONDS),
                                 stdout_limit=_NAME_BYTES, stderr_limit=_NAME_BYTES)
        except OSError:
            result = None
        self._remaining_command(deadline)
        if result is not None and not (result.stdout_overflow or result.stderr_overflow):
            if result.returncode == FREE:
                return
            if result.returncode == TAKEN:
                raise DeskError(409, result.stdout.decode(errors="replace").strip() or "name already taken")
        raise DeskError(503, CommandReason.NAME_CHECK_UNAVAILABLE)

    def _bounded_command_launch(self, deadline):
        launch = self.startup.launch
        remaining = self._remaining_command(deadline)
        if isinstance(launch.tmux, Tmux) and remaining < launch.tmux.timeout:
            tmux = copy.copy(launch.tmux)
            tmux.timeout = remaining
            return ManagedPane(self.config, tmux)
        return launch

    def _identify_command_pane(self, registration, pane, deadline):
        root = registration.launch_id or registration.session_id
        launch = self.startup.launch
        self._remaining_command(deadline)
        identity = launch.identify(root, pane, lambda pid: read_managed_marker(self.config.proc_dir, pid))
        if isinstance(identity, StartupRefusal) or (identity.claude_pid, identity.claude_start) != registration_parent(registration):
            raise PeerRefused("managed pane changed")
        return identity

    def _managed_command_pane(self, registration, deadline):
        self._remaining_command(deadline)
        if registration.command_managed_pane is not None:
            return
        identity = registration.identity
        root = registration.launch_id or registration.session_id
        try:
            key = ManagedIdentity(identity.channel_pid, identity.channel_start, *registration_parent(registration),
                                  registration.session_id, launch_id=root)
            with self.recoveries.proof_slot(key, False):
                pane = self._bounded_command_launch(deadline).pane_for(root)
                if isinstance(pane, StartupRefusal):
                    raise PeerRefused(pane.value)
                self._remaining_command(deadline)
                proof = self._identify_command_pane(registration, pane, deadline)
        except (AttributeError, PeerRefused, *TMUX_ERRORS, ValueError):
            self._remaining_command(deadline)
            raise DeskError(409, CommandReason.UNMANAGED) from None
        self._remaining_command(deadline)
        self.state.cache_command_pane(registration, proof)

    @contextlib.contextmanager
    def _command_policy_locks(self, deadline):
        clock = self.state._elapsed
        with self._policy_files(deadline=deadline):
            if not self._policy_lock.acquire(timeout=max(0, deadline - clock())):
                raise TimeoutError
            try:
                self.refresh_files()  # Re-entrant; no blocking lock acquisition.
                yield
            finally:
                self._policy_lock.release()

    def _dispatch_command(self, op):
        reg = op.registration
        if self._recheck(reg.identity):
            self._drop_connection(reg.conn_id, "command dispatch recheck failed")
            raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
        with self._connections_lock:
            connection = self._connections.get(reg.conn_id)
        if connection is None:
            raise DeskError(409, Refusal.TARGET_CHANGED_NOT_SENT)
        switch = None
        try:
            with self._command_policy_locks(op.deadline):
                switch = self._reserve_command(op)
        except Exception as exc:
            if switch is not None:
                # We registered authority, but couldn't release policy locks
                # cleanly. Still no frame entered the writer.
                self.state.cancel_command_authority(op)
            if isinstance(exc, TimeoutError):
                raise DeskError(409, CommandReason.TIMED_OUT) from None
            raise
        written = False
        try:
            written = connection.send_command(op_id=op.op_id, name=op.command.name, arg=op.command.arg,
                                              expected_session=reg.session_id, model_switch=switch)
        finally:
            self.state.finish_command_write(op, written)
            log.info("desk: terminal command %s %s session %s: %s", op.op_id[:8], op.command.name,
                     reg.session_id[:8], "written" if written else "write unconfirmed")
            if not written:
                self._drop_connection(reg.conn_id, "command write failed")

    def _reserve_command(self, op):
        if not self._command_ledger_lock.acquire(timeout=self._remaining_command(op.deadline)):
            raise TimeoutError
        try:
            self.state.set_command_fence(self._read_command_fence())
            entry = self.state.prepare_command_reservation(op, self._qualifications())
            try:
                view = self.command_fence.reserve(entry)
            except CommandFenceWriteError:
                self.state.set_command_fence(self._read_command_fence())
                raise DeskError(503, "command fence write not confirmed") from None
            except OSError:
                # A failed read, full ledger or conflict did not attempt a write.
                self.state.abandon_command_reservation(op)
                self.state.set_command_fence(self._read_command_fence())
                raise DeskError(503, "command fence unavailable") from None
            self.state.set_command_fence(view)
            return self.state.hand_off_command(op, self._qualifications())
        finally:
            self._command_ledger_lock.release()

    def _cancel_unwritten(self, op, reason):
        entry = self.state.cancel_command_before_write(op, reason)
        if entry is not None and self._settle_fence(entry):
            self.state.settle_command_before_write(op)

    def _settle_fence(self, entry) -> bool:
        with self._command_ledger_lock:
            try:
                view = self.command_fence.settle(entry)
            except OSError:
                self.state.set_command_fence(self._read_command_fence())
                return False
            self.state.set_command_fence(view)
            return True

    def _command_housekeeping(self):
        view = self._refresh_command_fence()
        for op in self.state.expire_commands():
            self._cancel_unwritten(op, CommandReason.TIMED_OUT)
        if view is not None:
            for entry in view.entries:
                if self._channel_process(*entry.parent) is ChannelProcess.GONE:
                    op = self.state.held_command(entry.op_id)
                    if op is not None and op.parent != entry.parent:
                        op = None
                    with self.state.command_settling(op):
                        if self._settle_fence(entry) and op is not None:
                            self.state.publish_command_result(op, CommandOpState.UNKNOWN)

    def _process_command_frame(self, connection, kind, message) -> bool:
        try:
            return self._apply_command_frame(connection, kind, message)
        except Exception as exc:
            log.error("desk: terminal command frame failed (%s)", type(exc).__name__)
            return False

    def _apply_command_frame(self, connection, kind, message) -> bool:
        reg = self.state.command_registration(connection.conn_id)
        if reg is None:
            return False
        payload = {k: v for k, v in message.items() if k not in ("v", "type")}
        if kind is MessageType.COMMAND_STATE:
            accepted = self.state.update_command_state(connection.conn_id, **payload)
            if accepted:
                self._disarm_command_state_timeout(connection.conn_id)
            return accepted
        if reg.command_state_deadline is not None:
            return False  # The initial state must precede every other command frame.
        if kind is MessageType.COMMAND_DELIVERED:
            self.state.mark_command_delivered(connection.conn_id, payload["op_id"])
        elif kind is MessageType.COMMAND_UNDELIVERABLE:
            self._command_undeliverable(registration_parent(reg), payload, connection.send)
            if payload["reason"] == CommandReason.SESSION_CHANGED:
                return False
        elif kind is MessageType.COMMAND_RESULT:
            self._command_result(registration_parent(reg), payload, connection.send)
        else:
            return False
        return True

    def _command_undeliverable(self, parent, payload, send):
        op_id = payload["op_id"]
        op = self.state.held_command(op_id)
        if op is not None and op.parent != parent:
            return
        with self.state.command_settling(op):
            view = self._refresh_command_fence()
            if view is None:
                return
            entry = next((e for e in view.entries if e.op_id == op_id), None)
            if entry is not None and (entry.parent != parent or not self._settle_fence(entry)):
                return
            if op is not None:
                self.state.publish_command_result(op, CommandOpState.REFUSED, reason=payload["reason"])
            send(MessageType.COMMAND_ACK, op_id=op_id, known=op is not None)

    def _command_result(self, parent, payload, send):
        op = self.state.held_command(payload["op_id"])
        if op is not None and op.parent != parent:
            return
        with self.state.command_settling(op):
            self._settle_reported_command(op, parent, payload, send)

    def _settle_reported_command(self, op, parent, payload, send):
        op_id = payload["op_id"]
        view = self._refresh_command_fence()
        if view is None:
            return
        entry = next((e for e in view.entries if e.op_id == op_id), None)
        if entry is not None and entry.parent != parent:
            return
        command = op.command if op is not None else None
        if entry is None and op is None:
            send(MessageType.COMMAND_ACK, op_id=op_id, known=False)
            return
        name = entry.name if entry is not None else command.name
        session = entry.expected_session if entry is not None else op.registration.session_id
        if not validate_command_result(payload, command=command, name=name, expected_session=session):
            return
        if entry is not None and (not _settlement_proved(payload, name) or not self._settle_fence(entry)):
            return
        if op is not None and _settlement_proved(payload, name):
            fields = {k: payload[k] for k in ("required", "steps", "diagnostic", "reason") if k in payload}
            if payload.get("transition") == CommandTransition.OBSERVED:
                fields["note"] = "conversation changed"
            reason = fields.get("reason")
            if reason in LOGGED_COMMAND_REASONS and op.result is None:
                log.info("desk command refusal: %s", reason)
            self.state.publish_command_result(op, CommandOpState(payload["outcome"]), **fields)
        send(MessageType.COMMAND_ACK, op_id=op_id, known=op is not None)

    def _command_report(self, pid, sock, message):
        """Use the same process checks as hello, but no new enrollment or routing."""
        parent = message["parent_pid"], message["parent_start"]
        if not self._verify_command_report(pid, parent):
            raise PeerRefused("command report peer not verified")
        try:
            def send(kind, **fields):
                sock.sendall(encode(kind, **fields))

            if "undeliverable" in message:
                self._command_undeliverable(parent, message["undeliverable"], send)
            else:
                self._command_result(parent, message["result"], send)
        except Exception as exc:
            log.error("desk: terminal command report failed (%s)", type(exc).__name__)

    def _verify_command_report(self, pid, parent) -> bool:
        process = read_process(self.config.proc_dir, pid)
        if process is None or process.ppid != parent[0]:
            return False
        entry = read_session_file(self.config.claude_sessions_dir, parent[0]) or {}
        session = entry.get("sessionId")
        if not isinstance(session, str) or not is_session_id(session):
            return False
        root = read_managed_marker(self.config.proc_dir, parent[0])
        identity = self._peer.corroborate_peer(pid, session, self.config, launch_id=root if root != session else None)
        return (identity.claude_pid, identity.claude_start) == parent

    def _answer_terminal_status(self, op, deadline):
        registration = op.registration
        try:
            rows = self._capture_terminal_status(registration, deadline)
        except (DeskError, PeerRefused, *TMUX_ERRORS, ValueError):
            rows = None
        label, folder = self.state.command_label(registration.session_id)
        fields = {"output": [registration.session_id[:8], label, folder, *(rows or [])]}
        if rows is None:
            fields["note"] = _STATUS_NOTE
        self.state.publish_command_result(op, CommandOpState.RAN, **fields)

    def _status_identity(self, reg, deadline):
        self._remaining_command(deadline)
        pane = self._bounded_command_launch(deadline).pane_for(reg.launch_id or reg.session_id)
        if (isinstance(pane, StartupRefusal)
                or self._identify_command_pane(reg, pane, deadline) != reg.command_managed_pane
                or self._peer.recheck_process(reg.identity, self.config)):
            raise PeerRefused("status target changed")
        return pane.pane_id

    def _capture_terminal_status(self, reg, deadline):
        pane = self._status_identity(reg, deadline)
        argv = [*self.startup.launch.tmux.base_argv(), "display-message", "-p", "-t", pane, "#{pane_width}", ";",
                "capture-pane", "-p", "-t", pane]
        result = run_bounded(argv, env=dict(os.environ), deadline_seconds=self._remaining_command(deadline, _CAPTURE_SECONDS),
                             stdout_limit=_CAPTURE_BYTES, stderr_limit=_CAPTURE_BYTES)
        if result.returncode != 0 or result.stdout_overflow or pane != self._status_identity(reg, deadline):
            return None
        self._remaining_command(deadline)
        width, _, content = result.stdout.decode(errors="replace").partition("\n")
        return status_rows(content, int(width))

    def _arm_command_state_timeout(self, conn_id):
        # Unenrollment can drop a channel while holding the state mutex.
        # Hold it first so cancellation cannot race the installation either.
        with self.state._mutex, self._command_timers_lock:
            reg = self.state.command_registration(conn_id)
            if reg is None or reg.command_state_deadline is None or self._stopping.is_set():
                return
            timer = threading.Timer(max(0, reg.command_state_deadline - self.state._elapsed()),
                                    self._command_state_overdue, args=(conn_id,))
            timer.daemon = True
            self._command_timers[conn_id] = timer
            timer.start()

    def _disarm_command_state_timeout(self, conn_id):
        with self._command_timers_lock:
            if timer := self._command_timers.pop(conn_id, None):
                timer.cancel()

    def _close_command_timers(self):
        with self._command_timers_lock:
            for timer in self._command_timers.values():
                timer.cancel()
            self._command_timers.clear()

    def _command_state_overdue(self, conn_id):
        reg = self.state.command_registration(conn_id)
        end = reg.command_state_deadline if reg else None
        if end is not None and self.state._elapsed() >= end:
            self._drop_connection(conn_id, "initial command state timed out")
            return True
        return False

    def _command_operator_status(self) -> dict:
        if not self._command_ledger_lock.acquire(blocking=False):
            # Even another reader may discover that the old view is invalid.
            # A skipped check must not be used as evidence of an empty ledger.
            status = self.state.status()
            status["command_unsettled"] = {"state": FenceStatus.CHECKING, "count": None}
            return status
        try:
            self.state.set_command_fence(self._read_command_fence())
            return self.state.status()
        finally:
            self._command_ledger_lock.release()

    def _op_commands(self, message: dict) -> dict:
        guarded_enable = "enable_if_off_epoch" in message
        enabled = True if guarded_enable else message.get("enabled")
        if not isinstance(enabled, bool) or guarded_enable and "enabled" in message:
            raise DeskError(400, Refusal.BAD_ENABLED)
        with self._policy_files(), self._policy_lock:
            if guarded_enable:
                if message["enable_if_off_epoch"] != self.epoch:
                    raise DeskError(409, "the installed desk hub changed during qualification")
                if (self._command_switch_uncertain or self.settings.commands_enabled()
                        or self.state.commands_enabled()):
                    raise DeskError(409, "the installed desk hub is not confirmed off")
            if not enabled:
                self.state.set_commands_enabled(False)
            try:
                self.settings.set_commands_enabled(enabled)
            except OSError:
                self._command_switch_uncertain = True
                self.state.set_commands_enabled(False)
                raise DeskError(503, "command setting write not confirmed") from None
            self._command_switch_uncertain = False
            self.state.set_commands_enabled(enabled)
        return {"commands_enabled": enabled}
