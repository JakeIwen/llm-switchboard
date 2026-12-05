"""Claude process argv: parse the session chooser without reading any host state."""

# Options that choose which conversation claude opens (Claude Code
# 2.1.330's `--help`: `-r` is `--resume`'s short form, `-c` `--continue`'s).
# Exactly one may appear, and it must be one of SESSION_OPTIONS followed by
# the session id.
SESSION_OPTIONS = frozenset({"--resume", "--session-id"})
_SESSION_CHOOSERS = SESSION_OPTIONS | {"-r", "-c", "--continue", "--fork-session", "--from-pr", "--teleport",
                                       "--cloud"}


def option_names(arg: str) -> frozenset[str]:
    """Every option one argument may set, as Claude Code's parser could
    read it: `--name=value` sets `--name`, and a single-dash argument may be
    a cluster (`-cr`) or a short option with its value attached (`-r<id>`),
    so each of its letters counts. Counting too many only refuses. Every
    conflict and duplicate test goes through this, never the raw spelling."""
    if arg.startswith("--"):
        return frozenset({arg.split("=", 1)[0]}) if len(arg) > 2 else frozenset()
    if arg.startswith("-") and len(arg) > 1:
        return frozenset("-" + letter for letter in arg[1:])
    return frozenset()


def session_choice(argv: tuple[str, ...]) -> str | None:
    """No chooser, its one explicit id, or an ambiguous/unsupported chooser."""
    options = argv[1:argv.index("--")] if "--" in argv else argv[1:]
    choosers = [i for i, arg in enumerate(options) if option_names(arg) & _SESSION_CHOOSERS]
    if not choosers:
        return None
    at = choosers[0]
    if len(choosers) != 1 or options[at] not in SESSION_OPTIONS or at + 1 >= len(options):
        return ""  # no valid explicit id; distinct from the absence of a chooser
    return options[at + 1]


def ordinary_destination(argv: tuple[str, ...], marker: str | None, session_id: str) -> bool:
    """A nested manual claude can inherit the launch marker, but not the managed parent's argv."""
    return marker in (None, session_id) or session_choice(argv) in (None, session_id)
