"""Read the status footer from a plain `tmux capture-pane -p` string.

Only a Claude editor bracketed by rules counts. The upper one may carry the
session title. A screen without that editor (including a modal) supplies no
status. No I/O here.
"""

MAX_STATUS_ROWS = 4
MAX_STATUS_COLUMNS = 200
_EDITOR = "❯"
_RULE = "─"


def _editor_rules(upper: str, lower: str, pane_width: int) -> bool:
    rule = _RULE * pane_width
    if lower != rule:
        return False
    if upper == rule:
        return True
    # A title occupies terminal cells, not necessarily the same number of
    # Unicode code points. The unbroken lower rule verifies the pane width.
    left, sep, title_edge = upper.partition(" ")
    title, end, right = title_edge.rpartition(" ")
    return (bool(sep and end and title.strip()) and 3 <= len(left) <= pane_width - 4
            and left == _RULE * len(left) and right == _RULE)


def status_rows(capture: str, pane_width: int) -> list[str] | None:
    """Return the last matching editor's bounded footer, or None without an editor."""
    if type(pane_width) is not int or pane_width < 1:
        return None
    if pane_width > len(capture):
        return None
    rows = capture.split("\n")
    for i in range(len(rows) - 2, 0, -1):
        if (rows[i].startswith(_EDITOR)
                and _editor_rules(rows[i - 1], rows[i + 1], pane_width)):
            footer = [row[:MAX_STATUS_COLUMNS] for row in rows[i + 2:i + 2 + MAX_STATUS_ROWS]]
            while footer and not footer[-1].strip():
                footer.pop()
            return footer
    return None
