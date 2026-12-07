"""Read the status footer from a plain `tmux capture-pane -p` string.

Only a Claude editor bracketed by two full-width rules counts. A screen
without that editor (including a modal) supplies no status. No I/O here.
"""

MAX_STATUS_ROWS = 4
MAX_STATUS_COLUMNS = 200
_EDITOR = "❯"
_RULE = "─"


def status_rows(capture: str, pane_width: int) -> list[str] | None:
    """Return the last matching editor's bounded footer, or None without an editor."""
    if type(pane_width) is not int or pane_width < 1:
        return None
    rows = capture.split("\n")
    for i in range(len(rows) - 2, 0, -1):
        if (rows[i].startswith(_EDITOR)
                and all(len(row) == pane_width and row.count(_RULE) == pane_width
                        for row in (rows[i - 1], rows[i + 1]))):
            footer = [row[:MAX_STATUS_COLUMNS] for row in rows[i + 2:i + 2 + MAX_STATUS_ROWS]]
            while footer and not footer[-1].strip():
                footer.pop()
            return footer
    return None
