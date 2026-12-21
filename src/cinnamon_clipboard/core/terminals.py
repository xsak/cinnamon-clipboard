"""Terminal applications and the keyboard shortcut each one pastes with.

The "terminal_apps" setting is a list of entries, each a window class name,
optionally followed by "=" and a paste shortcut in GTK accelerator format:
"alacritty" or "kitty=<Ctrl><Super>v". Entries without a shortcut paste
with DEFAULT_PASTE_SHORTCUT.
"""

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")

from gi.repository import Gdk, Gtk

DEFAULT_PASTE_SHORTCUT = "<Ctrl><Shift>v"

# Window class names; WezTerm's "org.wezfurlong.wezterm" also matches
# "wezterm", Warp's "dev.warp.Warp" matches "warp", and Velocitty's
# "org.x.velocitty" (Linux Mint 27's terminal) matches "velocitty"
# (see window_class_names).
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
    "velocitty",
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


# The modifiers a paste shortcut can use: the ones the app can type with XTest.
PASTE_MODIFIERS = (
    (int(Gdk.ModifierType.CONTROL_MASK), "Control"),
    (int(Gdk.ModifierType.SHIFT_MASK), "Shift"),
    (int(Gdk.ModifierType.MOD1_MASK), "Alt"),
    (int(Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.MOD4_MASK), "Super"),
)


def parse_shortcut(shortcut):
    """Parse a paste shortcut in GTK accelerator format, such as "<Ctrl><Shift>v".

    Returns (keyval, modifiers), where modifiers lists the names from
    PASTE_MODIFIERS in that order, or None if the shortcut is not a key with
    at least one modifier, or uses a modifier the app cannot type (Meta, Hyper).
    """
    keyval, mods = Gtk.accelerator_parse(shortcut)
    mods = int(mods)
    if not keyval or not mods:
        return None
    names = []
    for mask, name in PASTE_MODIFIERS:
        if mods & mask:
            names.append(name)
            mods &= ~mask
    if mods:
        return None
    return keyval, names


def is_valid_shortcut(shortcut):
    """Return True if shortcut is a paste shortcut the app can type (see parse_shortcut)."""
    return parse_shortcut(shortcut) is not None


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
