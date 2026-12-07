"""Desk qualification CLI flags and interruption handling; no runtime on import."""

import os
import signal
import sys


def register(subparsers, dispatch) -> None:
    parser = subparsers.add_parser("qualify-claude", help="Pi: test the installed Claude version in a disposable scope")
    parser.add_argument("--keep", action="store_true", help="keep the disposable run directory on failure")
    parser.add_argument("--if-unqualified", action="store_true", help="skip a version already qualified for commands")
    dispatch["qualify-claude"] = run


def run(args, config) -> int:
    return run_qualification(config, keep=args.keep, if_unqualified=args.if_unqualified)


def run_qualification(config, *, keep=False, if_unqualified=False, install_check=None) -> int:
    if sys.platform != "linux":
        print("FAIL qualification: requires Linux with a systemd user manager", file=sys.stderr)
        return 2
    from .qualify import qualify

    cancelled = False

    def interrupt(_signal, _frame):
        nonlocal cancelled
        cancelled = True

    before = {signum: signal.signal(signum, interrupt) for signum in (signal.SIGINT, signal.SIGTERM)}
    try:
        return qualify(config, keep=keep, if_unqualified=if_unqualified, interrupted=lambda: cancelled,
                       report=lambda text: print(text, flush=True), install_check=install_check)
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)


def qualification_lock(config):
    return config.runtime_dir / "qualify.lock"


def run_downgrade(argv) -> int:
    """Hold the same lock as manual qualification across the checkout change."""
    from .config import DeskConfig
    from .run_lock import RunLockHeld, hold_for_process

    try:
        lock = hold_for_process(qualification_lock(DeskConfig.from_env()))
        os.set_inheritable(lock.fd, True)
        os.execv("/bin/bash", ("bash", "-eu", "-o", "pipefail", "-c",
                               'remove_qualification && "$@"', "desk-units", *argv))
    except RunLockHeld:
        print("desk-units: qualification is running; no checkout change made", file=sys.stderr)
    except OSError:
        print("desk-units: could not hold the qualification lock for the downgrade", file=sys.stderr)
    return 1
