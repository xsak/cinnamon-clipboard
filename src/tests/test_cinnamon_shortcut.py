"""The global shortcut on Wayland: Cinnamon's custom shortcuts, and `--menu`."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cinnamon_clipboard import app as app_module
from cinnamon_clipboard.core import cinnamon_keybinding
from cinnamon_clipboard.core.cinnamon_keybinding import (
    ENTRY_NAME,
    CinnamonShortcut,
    cinnamon_accelerator,
)


class FakeSettings:
    """Stands in for Gio.Settings: values in `values`, every write in `writes`."""

    def __init__(self, **values):
        self.values = dict(values)
        self.writes = []

    def get_strv(self, key):
        return list(self.values.get(key, []))

    def get_string(self, key):
        return self.values.get(key, "")

    def set_strv(self, key, value):
        self.writes.append((key, list(value)))
        self.values[key] = list(value)

    def set_string(self, key, value):
        self.writes.append((key, value))
        self.values[key] = value

    def reset(self, key):
        self.writes.append((key, None))
        self.values.pop(key, None)


def make_shortcut(custom_list=("custom0",), **entry):
    shortcut = CinnamonShortcut(FakeSettings(**{"custom-list": list(custom_list)}), FakeSettings(**entry))
    return shortcut, shortcut.list_settings, shortcut.entry_settings


class TestCinnamonShortcut(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(cinnamon_keybinding.Gio.Settings, "sync")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_accelerator_in_cinnamon_form(self):
        self.assertEqual(cinnamon_accelerator("<Ctrl><Alt>v"), "<Primary><Alt>v")
        self.assertIsNone(cinnamon_accelerator("<Ctrl>"))
        self.assertIsNone(cinnamon_accelerator(""))

    def test_key_that_types_needs_a_modifier(self):
        for shortcut in ("v", "<Shift>v", "space", "<Shift>1"):
            self.assertIsNone(cinnamon_accelerator(shortcut), shortcut)
        self.assertEqual(cinnamon_accelerator("<Super>v"), "<Super>v")
        self.assertEqual(cinnamon_accelerator("<Alt>v"), "<Alt>v")
        # Keys that type nothing may stand alone.
        self.assertEqual(cinnamon_accelerator("F12"), "F12")
        self.assertEqual(cinnamon_accelerator("<Shift>F12"), "<Shift>F12")

    def test_set_refuses_a_key_that_types(self):
        shortcut, _list_settings, entry = make_shortcut()
        with self.assertLogs("cinnamon_clipboard.core.cinnamon_keybinding", "WARNING"):
            self.assertFalse(shortcut.set("v", command="cinnamon-clipboard --menu"))
        self.assertNotIn("binding", entry.values)

    def test_set_adds_the_entry_and_keeps_the_others(self):
        shortcut, list_settings, entry = make_shortcut()
        self.assertTrue(shortcut.set("<Ctrl><Alt>v", command="cinnamon-clipboard --menu"))
        self.assertEqual(entry.values["binding"], ["<Primary><Alt>v"])
        self.assertEqual(entry.values["command"], "cinnamon-clipboard --menu")
        self.assertEqual(list_settings.values["custom-list"], ["custom0", ENTRY_NAME])
        # Cinnamon reloads only when the list changes: written without, then with it.
        self.assertEqual(list_settings.writes[-2:], [
            ("custom-list", ["custom0"]), ("custom-list", ["custom0", ENTRY_NAME])])

    def test_changing_the_shortcut_makes_cinnamon_reload(self):
        shortcut, list_settings, entry = make_shortcut()
        shortcut.set("<Ctrl><Alt>v", command="c")
        list_settings.writes.clear()
        shortcut.set("<Super>v", command="c")
        self.assertEqual(entry.values["binding"], ["<Super>v"])
        self.assertEqual(list_settings.writes, [
            ("custom-list", ["custom0"]), ("custom-list", ["custom0", ENTRY_NAME])])

    def test_the_same_shortcut_is_not_written_again(self):
        shortcut, list_settings, entry = make_shortcut()
        shortcut.set("<Ctrl><Alt>v", command="c")
        list_settings.writes.clear()
        entry.writes.clear()
        self.assertTrue(shortcut.set("<Ctrl><Alt>v", command="c"))
        self.assertEqual((list_settings.writes, entry.writes), ([], []))

    def test_invalid_shortcut_is_refused(self):
        shortcut, list_settings, _entry = make_shortcut()
        with self.assertLogs("cinnamon_clipboard.core.cinnamon_keybinding", "WARNING"):
            self.assertFalse(shortcut.set("<Ctrl>", command="c"))
        self.assertEqual(list_settings.writes, [])

    def test_remove(self):
        shortcut, list_settings, entry = make_shortcut()
        self.assertFalse(shortcut.remove())
        shortcut.set("<Ctrl><Alt>v", command="c")
        self.assertTrue(shortcut.remove())
        self.assertEqual(list_settings.values["custom-list"], ["custom0"])
        self.assertNotIn("binding", entry.values)

    def test_without_cinnamon_nothing_happens(self):
        with patch.object(cinnamon_keybinding, "_schemas_installed", return_value=False):
            shortcut = CinnamonShortcut()
        self.assertFalse(shortcut.available)
        self.assertFalse(shortcut.remove())
        with self.assertLogs("cinnamon_clipboard.core.cinnamon_keybinding", "WARNING"):
            self.assertFalse(shortcut.set("<Ctrl><Alt>v"))

    def test_menu_command(self):
        with patch.object(cinnamon_keybinding.shutil, "which", return_value="/usr/bin/cinnamon-clipboard"):
            self.assertEqual(cinnamon_keybinding.menu_command(), "/usr/bin/cinnamon-clipboard --menu")
        with patch.object(cinnamon_keybinding.shutil, "which", return_value=None):
            command = cinnamon_keybinding.menu_command()
        self.assertIn("-m cinnamon_clipboard.app --menu", command)
        self.assertTrue(command.startswith("env PYTHONPATH="))


class TestAppShortcut(unittest.TestCase):
    def make_app(self, uses_bridge):
        app = app_module.ClipboardApp()
        app.clipboard_manager = SimpleNamespace(uses_bridge=uses_bridge)
        app._cinnamon_shortcut = MagicMock()
        return app

    def test_wayland_uses_a_cinnamon_shortcut(self):
        app = self.make_app(uses_bridge=True)
        with patch.object(app_module, "Keybinder", create=True) as keybinder:
            app._setup_global_shortcut("<Ctrl><Alt>v")
        app._cinnamon_shortcut.set.assert_called_once_with("<Ctrl><Alt>v")
        keybinder.bind.assert_not_called()
        app._setup_global_shortcut("")
        app._cinnamon_shortcut.remove.assert_called_once()

    def test_x11_removes_a_cinnamon_shortcut_left_by_wayland(self):
        app = self.make_app(uses_bridge=False)
        with patch.object(app_module, "KEYBINDER_AVAILABLE", False), \
                self.assertLogs("cinnamon_clipboard.app", "WARNING"):
            app._setup_global_shortcut("<Ctrl><Alt>v")
        app._cinnamon_shortcut.remove.assert_called_once()
        app._cinnamon_shortcut.set.assert_not_called()

    def test_show_menu_before_the_app_is_ready_opens_it_once_ready(self):
        app = self.make_app(uses_bridge=True)
        with patch.object(app, "activate") as activate:
            app._on_show_menu(None, None)
        self.assertTrue(app._open_menu_when_ready)
        activate.assert_called_once()

    def test_show_menu_toggles_the_quick_menu(self):
        app = self.make_app(uses_bridge=True)
        app.quick_menu = MagicMock()
        with patch.object(app_module.GLib, "idle_add") as idle_add:
            app._on_show_menu(None, None)
        idle_add.assert_called_once_with(app.quick_menu.toggle_window, True)


class TestMenuOption(unittest.TestCase):
    def test_menu_goes_to_the_running_instance(self):
        with patch("sys.argv", ["cinnamon-clipboard", "--menu"]), \
                patch.object(app_module, "open_menu_in_running_instance", return_value=True), \
                patch.object(app_module, "ClipboardApp") as app_class:
            self.assertEqual(app_module.main(), 0)
        app_class.assert_not_called()

    def test_menu_starts_the_app_if_none_runs(self):
        with patch("sys.argv", ["cinnamon-clipboard", "--menu"]), \
                patch.object(app_module, "open_menu_in_running_instance", return_value=False), \
                patch.object(app_module, "ClipboardApp") as app_class:
            app_module.main()
        app_class.assert_called_once_with(open_menu=True)


if __name__ == "__main__":
    unittest.main()
