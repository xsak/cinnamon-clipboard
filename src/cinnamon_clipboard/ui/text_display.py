"""Helpers for showing clipboard text in labels and searching the history.

A text item can be 1,000,000 characters long. These helpers look only at the
part of it they show, and search without making lowercase copies, so drawing
or filtering the list does not slow down with the size of the items.
"""

import re

from ..i18n import _

# The line breaks str.splitlines() knows.
_LINE_BREAK = re.compile("\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]")
_LEADING_SPACE = re.compile(r"\s*")
_ONLY_SPACE = re.compile(r"\s*\Z")

# An expanded text item shows at most this many characters. GTK lays out a
# label's whole text on the main thread: in the quick menu that costs about
# 40 ms per 1,000 characters, and 1,000,000 characters froze the app for
# minutes. 5,000 characters (over 100 lines) take about 0.2 s. Pasting the
# item always uses the full text.
EXPANDED_TEXT_MAX_CHARS = 5_000


def _line_end(text: str, pos: int, window: int) -> tuple[int, int]:
    """Where the line starting at pos ends, and where the next one starts.

    Every line break str.splitlines() knows is looked for within window
    characters; past that the line is cut in the preview anyway, so a fast
    search for \\n or \\r finds its end.
    """
    line_break = _LINE_BREAK.search(text, pos, pos + window)
    if line_break:
        end = line_break.end()
        if line_break.group() == "\r" and text.startswith("\n", end):  # \r\n split by the window
            end += 1
        return line_break.start(), end
    ends = [i for i in (text.find("\n", pos), text.find("\r", pos)) if i >= 0]
    if not ends:
        return len(text), len(text)
    end = min(ends)
    return end, end + (2 if text.startswith("\r\n", end) else 1)


def text_preview(text: str, max_lines: int, line_chars: int, wrap: bool = False) -> tuple[str, bool]:
    """The first lines of a text, without its leading and trailing white space.

    Each line is cut to line_chars characters, or with wrap, split into pieces
    of line_chars characters that count as lines. Returns the preview and
    whether it leaves anything out. Only the part shown is copied.
    """
    pos = _LEADING_SPACE.match(text).end()
    lines = []
    left_out = False
    while len(lines) < max_lines and pos < len(text):
        window = (max_lines - len(lines)) * line_chars + 2 if wrap else line_chars + 2
        line_end, next_start = _line_end(text, pos, window)
        if wrap and line_end - pos > line_chars:
            while pos < line_end and len(lines) < max_lines:
                lines.append(text[pos:min(pos + line_chars, line_end)])
                pos += line_chars
            if pos < line_end:
                left_out = True
                break
        else:
            lines.append(text[pos:min(line_end, pos + line_chars)])
            if line_end - pos > line_chars:
                left_out = True
        pos = next_start
    if not left_out:
        left_out = _ONLY_SPACE.match(text, pos) is None
    return "\n".join(lines).rstrip(), left_out


def item_matches(item: dict, query: str) -> bool:
    """Whether a history item's preview or content contains query, ignoring case."""
    if not query:
        return True
    query = query.lower()
    # A query without letters needs no lowercase copy of the item.
    if query == query.upper():
        def contains(value):
            return query in str(value)
    else:
        def contains(value):
            return query in str(value).lower()
    if contains(item.get("preview", "")):
        return True
    data = item.get("data")
    if isinstance(data, (list, tuple)):  # files: their paths
        return any(contains(path) for path in data)
    return data is not None and contains(data)


def expanded_text(full_text: str) -> str:
    """Return the text shown when an item is expanded, cut short if it is very long."""
    start = _LEADING_SPACE.match(full_text).end()
    if len(full_text) - start <= EXPANDED_TEXT_MAX_CHARS:
        return full_text.strip()

    hidden = len(full_text.rstrip()) - start - EXPANDED_TEXT_MAX_CHARS
    if hidden <= 0:
        return full_text.strip()
    return (
        full_text[start:start + EXPANDED_TEXT_MAX_CHARS].rstrip()
        + "…\n\n"
        # ":n" groups digits the way the desktop language does (980,000 or 980.000).
        + _("(%(count)s more characters not shown)") % {"count": f"{hidden:n}"}
    )
