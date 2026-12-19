"""Helpers for showing clipboard text in labels."""

from ..i18n import _

# An expanded text item shows at most this many characters. GTK lays out a
# label's whole text on the main thread: in the quick menu that costs about
# 40 ms per 1,000 characters, and 1,000,000 characters froze the app for
# minutes. 5,000 characters (over 100 lines) take about 0.2 s. Pasting the
# item always uses the full text.
EXPANDED_TEXT_MAX_CHARS = 5_000


def expanded_text(full_text: str) -> str:
    """Return the text shown when an item is expanded, cut short if it is very long."""
    if len(full_text) <= EXPANDED_TEXT_MAX_CHARS:
        return full_text

    hidden = len(full_text) - EXPANDED_TEXT_MAX_CHARS
    return (
        full_text[:EXPANDED_TEXT_MAX_CHARS].rstrip()
        + "…\n\n"
        # ":n" groups digits the way the desktop language does (980,000 or 980.000).
        + _("(%(count)s more characters not shown)") % {"count": f"{hidden:n}"}
    )
