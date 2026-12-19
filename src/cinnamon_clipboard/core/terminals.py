"""Terminal applications and the keyboard shortcut each one pastes with.

The "terminal_apps" setting is a list of entries, each a window class name,
optionally followed by "=" and a paste shortcut in GTK accelerator format:
"alacritty" or "kitty=<Ctrl><Super>v". Entries without a shortcut paste
with DEFAULT_PASTE_SHORTCUT.
"""

import gi

gi.require_version("Gtk", "3.0")

from gi.repository import Gtk

DEFAULT_PASTE_SHORTCUT = "<Ctrl><Shift>v"

# Window class names; WezTerm's "org.wezfurlong.wezterm" also matches
# "wezterm", and Warp's "dev.warp.Warp" matches "warp" (see window_class_names).
DEFAULT_TERMINAL_APPS = [
    "alacritty",
    "foot",
    "ghostty",
    "gnome-terminal",
    "gnome-terminal-server",
    "guake",
    "kitty",
    "konsole",
    "lxterminal",
    "mate-terminal",
    "ptyxis",
    "qterminal",
    "rio",
    "sakura",
    "terminator",
    "terminology",
    "tilix",
    "uxterm",
    "warp",
    "wezterm",
    "xfce4-terminal",
    "xterm",
    "yakuake",
]


def window_class_names(names):
    """Return the lower-case window class names, adding the last part of dotted names.

    Some applications use reverse-DNS class names, such as
    "org.wezfurlong.wezterm"; that also matches the entry "wezterm".
    """
    result = set()
    for name in names:
        name = name.lower()
        result.add(name)
        if "." in name:
            result.add(name.rsplit(".", 1)[1])
    return result


def is_valid_shortcut(shortcut):
    """Return True if shortcut is a GTK accelerator for a key, such as "<Ctrl><Shift>v"."""
    keyval, _mods = Gtk.accelerator_parse(shortcut)
    return keyval != 0


def parse_terminal_apps(text):
    """Parse a comma-separated list of terminal entries.

    Returns (entries, invalid): the clean entries, with lower-case names and
    without duplicates, and the entries whose shortcut is not valid.
    """
    entries = []
    invalid = []
    seen = set()
    for part in text.split(","):
        name, has_shortcut, shortcut = part.partition("=")
        name = name.strip().lower()
        shortcut = shortcut.strip()
        if not name:
            continue
        if has_shortcut and not is_valid_shortcut(shortcut):
            invalid.append(part.strip())
            continue
        if name in seen:
            continue
        seen.add(name)
        entries.append(f"{name}={shortcut}" if has_shortcut else name)
    return entries, invalid


def find_paste_shortcut(class_names, entries):
    """Return the paste shortcut of the first entry matching one of the window class names.

    class_names should come from window_class_names. Returns None when no entry matches.
    """
    for entry in entries:
        name, has_shortcut, shortcut = entry.partition("=")
        if name.strip().lower() in class_names:
            return shortcut.strip() if has_shortcut else DEFAULT_PASTE_SHORTCUT
    return None
