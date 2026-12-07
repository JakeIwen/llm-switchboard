"""Prove the desk command cutoff before an installer changes the checkout."""

import time
from pathlib import Path

from .command_fence import FILE_NAME, CommandFence, CommandFenceError, FenceStatus
from .enrollment import COMMANDS_KEY, DeskSettings
from .operator import HubAbsent, HubUnavailable, OPERATOR_TIMEOUT_SECONDS, OperatorOp, operator_request
from .run_lock import RunLockHeld, probe

DRAIN_SECONDS = 15 * 60
POLL_SECONDS = 2


class DrainRefused(Exception):
    """No safe install branch was proved."""


def _absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _status(config, timeout=OPERATOR_TIMEOUT_SECONDS):
    try:
        result = operator_request(config.operator_socket, OperatorOp.STATUS, timeout=timeout)
    except HubAbsent:
        return None
    if result["ok"] is not True:
        raise DrainRefused("the running hub refused desk status")
    return result


def _offline(config, path: Path) -> str:
    if _absent(path):
        branch = "fresh install: no hub and no command fence"
    else:
        try:
            fence = CommandFence(path).read()
        except CommandFenceError as exc:
            raise DrainRefused("command fence is invalid or unreadable") from exc
        if not fence.exists:
            raise DrainRefused("command fence disappeared during the check")
        if fence.entries:
            raise DrainRefused("offline command fence has unresolved entries")
        branch = "offline empty fence: no hub and an existing valid empty command fence"
    try:
        DeskSettings(config.settings_file).set_commands_enabled(False)
    except OSError as exc:
        raise DrainRefused("commands off durable write was not confirmed") from exc
    return f"{branch}; commands off durably"


def _drain_blocker(status: dict) -> str | None:
    if status.get(COMMANDS_KEY) is not False:
        raise DrainRefused("desk status did not confirm commands off")
    ops = status.get("command_ops")
    fence = status.get("command_unsettled")
    if not isinstance(ops, list) or not isinstance(fence, dict):
        raise DrainRefused("desk status did not report the command ops and fence")
    if fence.get("state") == FenceStatus.CHECKING:
        return FenceStatus.CHECKING
    if fence.get("state") in (FenceStatus.MISSING, FenceStatus.UNREADABLE):
        raise DrainRefused(f"desk status did not confirm a valid command fence: {fence['state']}")
    if fence.get("state") != FenceStatus.VALID:
        raise DrainRefused("desk status did not confirm a valid command fence")
    count = fence.get("count")
    if type(count) is not int or count < 0:
        raise DrainRefused("desk status did not report a valid command fence count")
    if ops:
        return "unfinished command ops"
    if count:
        return "unresolved command fence entries"
    return None


def _online(config, timeout, clock, sleep) -> str:
    result = operator_request(config.operator_socket, OperatorOp.COMMANDS, enabled=False)
    if result["ok"] is not True or result.get(COMMANDS_KEY) is not False:
        raise DrainRefused("desk commands off was not confirmed")
    deadline = clock() + timeout
    blocker = "no settled status"
    while (remaining := deadline - clock()) > 0:
        status = _status(config, min(remaining, OPERATOR_TIMEOUT_SECONDS))
        if status is None:
            raise DrainRefused("desk hub stopped answering during the drain")
        current = _drain_blocker(status)
        if clock() >= deadline:
            break
        if current is None:
            return "command-capable install: commands off durably; no unfinished ops or unresolved entries"
        blocker = current
        sleep(min(POLL_SECONDS, max(0, deadline - clock())))
    raise DrainRefused(f"command drain timed out: {blocker}")


def drain(config, *, timeout=DRAIN_SECONDS, clock=time.monotonic, sleep=time.sleep) -> str:
    path = config.config_dir / FILE_NAME
    try:
        try:
            with probe(config.hub_run_lock):
                status = _status(config)
                if status is None:
                    return _offline(config, path)
        except RunLockHeld:
            status = _status(config)
            if status is None:
                raise DrainRefused("hub.lock is held but no desk hub answered") from None
        if COMMANDS_KEY not in status and _absent(path):
            return "pre-command install: running hub has no command switch and no command fence"
        return _online(config, timeout, clock, sleep)
    except (HubUnavailable, OSError) as exc:
        raise DrainRefused(f"desk status, lock, or fence check not confirmed: {exc}") from exc
