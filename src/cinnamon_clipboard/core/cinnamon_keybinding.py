"""The global shortcut on Wayland: a Cinnamon custom keyboard shortcut.

Keybinder works only on X11. On Wayland the app adds its own entry to Cinnamon's
custom shortcuts (System Settings → Keyboard → Shortcuts → Custom shortcuts), which
runs `cinnamon-clipboard --menu`; the running app then opens its quick menu.
"""

import logging
import shlex
import shutil
import sys
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")

from gi.repository import Gio

logger = logging.getLogger(__name__)

LIST_SCHEMA = "org.cinnamon.desktop.keybindings"
ENTRY_SCHEMA = "org.cinnamon.desktop.keybindings.custom-keybinding"
ENTRY_PATH = "/org/cinnamon/desktop/keybindings/custom-keybindings/{}/"
# Cinnamon drops a custom shortcut on reload only if its name contains "custom".
ENTRY_NAME = "custom-cinnamon-clipboard"
TITLE = "Cinnamon Clipboard"


def menu_command():
    """The command that opens the quick menu, starting the app if needed."""
    program = shutil.which("cinnamon-clipboard")
    if program:
        return f"{shlex.quote(program)} --menu"
    # Run from a source tree: the same interpreter and package.
    package_parent = str(Path(__file__).resolve().parents[2])
    return (f"env PYTHONPATH={shlex.quote(package_parent)} "
            f"{shlex.quote(sys.executable)} -m cinnamon_clipboard.app --menu")


def cinnamon_accelerator(shortcut):
    """A GTK accelerator such as "<Ctrl><Alt>v" in the form Cinnamon stores, or None.

    None also for a key that types a character without Ctrl, Alt, Super, Meta or
    Hyper ("v", "<Shift>v", "space"): Cinnamon would take that key from all typing.
    Keys that type nothing, such as F12, may stand alone.
    """
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, Gtk

    keyval, modifiers = Gtk.accelerator_parse(shortcut or "")
    if not keyval:
        return None
    mask = Gdk.ModifierType
    non_typing = (mask.CONTROL_MASK | mask.MOD1_MASK | mask.SUPER_MASK | mask.MOD4_MASK
                  | mask.META_MASK | mask.HYPER_MASK)
    if not int(modifiers) & int(non_typing):
        char = Gdk.keyval_to_unicode(keyval)
        if char and chr(char).isprintable():
            return None
    return Gtk.accelerator_name(keyval, modifiers)


def _schemas_installed():
    source = Gio.SettingsSchemaSource.get_default()
    return source is not None and all(
        source.lookup(schema, True) is not None for schema in (LIST_SCHEMA, ENTRY_SCHEMA)
    )


class CinnamonShortcut:
    """Adds, updates and removes the app's entry in Cinnamon's custom shortcuts."""

    def __init__(self, list_settings=None, entry_settings=None):
        if list_settings is None and _schemas_installed():
            list_settings = Gio.Settings.new(LIST_SCHEMA)
            entry_settings = Gio.Settings.new_with_path(ENTRY_SCHEMA, ENTRY_PATH.format(ENTRY_NAME))
        self.list_settings = list_settings
        self.entry_settings = entry_settings

    @property
    def available(self):
        return self.list_settings is not None

    def _entries(self):
        return list(self.list_settings.get_strv("custom-list"))

    def is_set(self):
        return self.available and ENTRY_NAME in self._entries()

    def set(self, shortcut, command=None):
        """Make the shortcut open the quick menu; False if it cannot be set."""
        if not self.available:
            logger.warning("Cinnamon's keyboard settings are not installed: no global shortcut")
            return False
        accelerator = cinnamon_accelerator(shortcut)
        if accelerator is None:
            logger.warning("Not a valid shortcut: %r", shortcut)
            return False
        command = command or menu_command()
        entry = self.entry_settings
        unchanged = (
            self.is_set()
            and entry.get_string("name") == TITLE
            and entry.get_string("command") == command
            and list(entry.get_strv("binding")) == [accelerator]
        )
        if unchanged:
            return True
        entry.set_string("name", TITLE)
        entry.set_string("command", command)
        entry.set_strv("binding", [accelerator])
        # Cinnamon reloads custom shortcuts only when the list changes.
        others = [name for name in self._entries() if name != ENTRY_NAME]
        self.list_settings.set_strv("custom-list", others)
        self.list_settings.set_strv("custom-list", [*others, ENTRY_NAME])
        Gio.Settings.sync()
        logger.info("Cinnamon shortcut %s opens the quick menu", accelerator)
        return True

    def remove(self):
        """Remove the app's shortcut; True if there was one."""
        if not self.is_set():
            return False
        self.list_settings.set_strv(
            "custom-list", [name for name in self._entries() if name != ENTRY_NAME])
        self.entry_settings.reset("name")
        self.entry_settings.reset("command")
        self.entry_settings.reset("binding")
        Gio.Settings.sync()
        logger.info("Removed the Cinnamon shortcut of Cinnamon Clipboard")
        return True
