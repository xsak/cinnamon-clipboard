"""Helpers for showing clipboard text in labels."""

from ..i18n import _

# An expanded text item shows at most this many characters. GTK lays out a
# label's whole text on the main thread: 300,000 characters still take
# milliseconds, but 1,000,000 froze the app for minutes. Pasting the item
# always uses the full text.
EXPANDED_TEXT_MAX_CHARS = 20_000


def expanded_text(full_text: str) -> str:
    """Return the text shown when an item is expanded, cut short if it is very long."""
    if len(full_text) <= EXPANDED_TEXT_MAX_CHARS:
        return full_text

    hidden = len(full_text) - EXPANDED_TEXT_MAX_CHARS
    return (
        full_text[:EXPANDED_TEXT_MAX_CHARS].rstrip()
        + "…\n\n"
        + _("(%(count)s more characters not shown)") % {"count": f"{hidden:,}"}
    )
