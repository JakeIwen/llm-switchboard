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
_CWD_PREFIX_BYTES = 64 * 1024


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


def _recorded_cwd_prefix(path: Path) -> str:
    """A positive answer uses the same first recorded cwd as the picker."""
    with path.open("rb") as stream:
        remaining = _CWD_PREFIX_BYTES
        while remaining:
            line = stream.readline(remaining + 1)
            if not line or len(line) > remaining:
                break  # No positive answer from an incomplete line.
            remaining -= len(line)
            if transcripts._CWD in line:
                cwd = str(transcripts._loads(line).get("cwd") or "")
                if cwd:
                    return cwd
    return ""


def _claude_names_in_folder(projects: Path, cwd: str, entries: list[Entry]):
    """Resolve all copies of every ID that may contribute a name to the folder."""
    target = project_dir(projects, cwd)
    target_paths = set(_target_paths(target))
    paths = [path for path in projects.glob("*/*.jsonl") if is_session_id(path.stem)]
    paths.extend(target_paths.difference(paths))
    candidates = {path.stem for path in target_paths} | {entry.session_id for entry in entries}
    fallback: dict[Path, transcripts.Transcript | None] = {}
    strict = set(target_paths)
    for path in paths:
        if path in target_paths:
            continue
        # The project directory is not evidence of cwd. When the prefix
        # says nothing, a complete summary is the only safe fallback.
        found = _recorded_cwd_prefix(path)
        if not found:
            row = fallback[path] = transcripts.summarize(path)
            found = row.cwd if row else ""
        if found == cwd:
            candidates.add(path.stem)
            strict.add(path)

    newest: dict[str, transcripts.Transcript] = {}
    for path in paths:
        if path.stem not in candidates:
            continue
        row = fallback[path] if path in fallback else transcripts.summarize(path)
        if path in strict and (row is None or not row.cwd):
            raise NameCheckUnavailable
        if row is not None and (row.session_id not in newest or row.mtime > newest[row.session_id].mtime):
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
    try:
        rows = tuple(_claude_names_in_folder(projects, cwd, entries))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        raise NameCheckUnavailable from None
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
