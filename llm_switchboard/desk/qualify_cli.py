"""Desk qualification CLI flags and interruption handling; no runtime on import."""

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
