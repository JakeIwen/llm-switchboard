"""The light `name-check` child used before the desk sends `/rename`.

Run the picker's per-folder duplicate rule with a stricter transcript index:
no transcript in the target project may fail or be skipped. Codex is included
when configured and catalog errors are fatal. This is a read-only check, not
a reservation; the hub bounds the child process's time and output.
"""

import argparse
from pathlib import Path
import sys

from . import paths, transcripts
from .codex_client import CodexClient
from .codex_threads import CodexCatalog, codex_names
from .conflict import Conflict
from .desk.command_protocol import CommandReason
from .desk.command_rule import CommandName, ParsedCommand, validate_argument
from .names import Names
from .relocate import project_dir
from .session_id import is_session_id
from .session_names import MAX_TITLE_LEN
from .store import Entry, Store

FREE = 0
TAKEN = 3
UNAVAILABLE = 4


class NameCheckUnavailable(ValueError):
    """A name source could not be checked; its contents are not an answer."""


def _target_paths(directory: Path) -> list[Path]:
    try:
        return [path for path in directory.iterdir() if path.suffix == ".jsonl" and is_session_id(path.stem)]
    except FileNotFoundError:
        # No project directory yet is normal for a newly created session.
        # A dangling link, by contrast, is a project that could not be read.
        if directory.is_symlink():
            raise
        return []


def _claude_names_in_folder(projects: Path, cwd: str, entries: list[Entry]):
    """Strictly read this project and only resolve external copies of its IDs.

    Include store-only candidates: a transcript in another project can
    supersede the store's provisional name in the picker.
    """
    target = project_dir(projects, cwd)
    target_paths = _target_paths(target)
    candidates = {path.stem for path in target_paths} | {entry.session_id for entry in entries}
    other_paths = (path for path in projects.glob("*/*.jsonl")
                   if path.parent != target and path.stem in candidates) if candidates else ()
    newest: dict[str, transcripts.Transcript] = {}
    for paths_to_scan, strict in ((target_paths, True), (other_paths, False)):
        for path in paths_to_scan:
            try:
                row = transcripts.summarize(path)
            except (OSError, ValueError, TypeError, AttributeError, RecursionError):
                if strict:
                    raise NameCheckUnavailable from None
                continue
            if row is None or not row.cwd:
                if strict:
                    raise NameCheckUnavailable
                if row is None:
                    continue
            if row.session_id not in newest or row.mtime > newest[row.session_id].mtime:
                newest[row.session_id] = row
    yield from ((row.session_id, row.cwd, row.title)
                for row in sorted(newest.values(), key=lambda row: row.mtime, reverse=True))
    yield from ((entry.session_id, entry.cwd, entry.title) for entry in entries if entry.session_id not in newest)


def check_name(cwd: str, session_id: str, title: str, *, projects: Path, store: Store,
               codex: CodexCatalog | None = None) -> None:
    """Return when free; raise Conflict if taken or fail when evidence is missing."""
    parsed = validate_argument(CommandName.RENAME, title)
    if (not isinstance(parsed, ParsedCommand) or not is_session_id(session_id)
            or not Path(cwd).is_absolute() or not Path(cwd).is_dir()):
        raise NameCheckUnavailable
    entries = [entry for entry in store.load().values() if entry.cwd == cwd]
    rows = tuple(_claude_names_in_folder(projects, cwd, entries))
    names = Names(lambda: rows)
    if codex is not None:
        # Check the catalog before duplicate detection, even if Claude would
        # otherwise return early. Do not accept Codex's stale cached rows.
        source = codex_names(codex)
        codex_rows = tuple(source())
        if codex.error:
            raise NameCheckUnavailable
        names.add_source(lambda: codex_rows)
    names.refuse_duplicate(cwd, parsed.arg, exclude=session_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="llm-switchboard name-check", description="Check a session title on stdin.")
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args(sys.argv[2:] if argv is None else argv)
    try:
        # Read no more than a legal ASCII title, optional LF and one excess byte.
        title = sys.stdin.buffer.read(MAX_TITLE_LEN + 2).decode("ascii").removesuffix("\n")
        codex = CodexCatalog(CodexClient(paths.CODEX_SOCKET)) if paths.CODEX_SOCKET is not None else None
        check_name(args.cwd, args.session, title, projects=paths.PROJECTS_DIR, store=Store(), codex=codex)
    except Conflict as exc:
        print(exc)
        return TAKEN
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        print(CommandReason.NAME_CHECK_UNAVAILABLE, file=sys.stderr)
        return UNAVAILABLE
    return FREE
