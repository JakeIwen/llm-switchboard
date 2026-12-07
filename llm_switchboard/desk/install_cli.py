"""Installer entry points; keep runtime qualification imports on the TLS path."""

import sys
import time

from .enrollment import COMMANDS_KEY
from .operator import HubAbsent, HubUnavailable, OperatorOp, operator_request

HUB_START_SECONDS = 20


def register(subparsers, dispatch):
    subparsers.add_parser("install-drain", help="prove the desk command cutoff before install or downgrade")
    subparsers.add_parser("install-commands", help="check the updated desk before enabling terminal commands")
    dispatch.update({"install-drain": run_drain, "install-commands": run_commands})


def run_drain(args, config) -> int:
    from .install_drain import DrainRefused, drain

    try:
        print(f"desk install-drain: {drain(config)}")
    except DrainRefused as exc:
        print(f"desk install-drain: stopped: {exc}", file=sys.stderr)
        return 1
    return 0


def _started_off(config, *, wait=False):
    # Type=simple declares startup before the operator socket starts listening.
    deadline = time.monotonic() + HUB_START_SECONDS
    while True:
        try:
            status = operator_request(config.operator_socket, OperatorOp.STATUS)
        except HubAbsent:
            if not wait or time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
            continue
        epoch = status.get("epoch")
        if status["ok"] is not True or status.get(COMMANDS_KEY) is not False or not isinstance(epoch, str) or not epoch:
            raise HubUnavailable("desk status did not confirm the updated hub is running with commands off")
        return epoch


def run_commands(args, config) -> int:
    from .qualify_cli import run_qualification

    if sys.platform != "linux":
        print("desk install-commands: requires Linux with a systemd user manager", file=sys.stderr)
        return 2
    from .install_probe import enrolled_probe

    try:
        epoch = _started_off(config, wait=True)
        result = run_qualification(config, install_check=enrolled_probe)
        if result:
            return result
        if _started_off(config) != epoch:
            raise HubUnavailable("the installed desk hub changed during qualification")
        result = operator_request(config.operator_socket, OperatorOp.COMMANDS, enabled=True)
        if result["ok"] is not True or result.get(COMMANDS_KEY) is not True:
            raise HubUnavailable("desk commands on was not confirmed")
    except HubUnavailable as exc:
        print(f"desk install-commands: stopped: {exc}", file=sys.stderr)
        return 1
    print("desk install-commands: checks passed; commands on durably")
    return 0
