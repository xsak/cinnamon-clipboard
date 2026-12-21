try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from Xlib import XK, X

from cinnamon_clipboard.core import backend_x11
from cinnamon_clipboard.core.backend_x11 import X11Backend
from cinnamon_clipboard.core.clipboard import ClipboardManager
from cinnamon_clipboard.core.history import HistoryStore
from cinnamon_clipboard.core.settings import SettingsManager

KEYCODES = {
    XK.XK_Control_L: 37,
    XK.XK_Shift_L: 50,
    XK.XK_Alt_L: 64,
    XK.XK_Super_L: 133,
    XK.XK_v: 55,
    XK.XK_Insert: 118,
}


class FakeWindow:
    """python-xlib window with a parent, enough for query_tree and get_wm_class."""

    def __init__(self, xid, parent=None, wm_class=None):
        self.id = xid
        self.parent = parent
        self.wm_class = wm_class

    def query_tree(self):
        root = self
        while root.parent is not None:
            root = root.parent
        # The root window has no parent; python-xlib reports that as 0.
        return SimpleNamespace(root=root, parent=self.parent or 0)

    def get_wm_class(self):
        return self.wm_class


class FakeDisplay:
    """Display whose focus follows a prepared list, one entry per get_input_focus call."""

    def __init__(self, focus_sequence, held_keycode=None):
        self.focus_sequence = list(focus_sequence)
        self.held_keycode = held_keycode

    def get_input_focus(self):
        focus = self.focus_sequence[0]
        if len(self.focus_sequence) > 1:
            self.focus_sequence.pop(0)
        return SimpleNamespace(focus=focus)

    def query_keymap(self):
        keymap = [0] * 32
        if self.held_keycode:
            keymap[self.held_keycode >> 3] |= 1 << (self.held_keycode & 7)
        return keymap

    def keysym_to_keycode(self, keysym):
        return KEYCODES.get(keysym, 0)

    def flush(self):
        pass


ROOT = FakeWindow(1)
TARGET = FakeWindow(100, parent=ROOT)          # Muffin frame of the app we were typing in
TARGET_CHILD = FakeWindow(101, parent=TARGET)  # the app's own window that really has focus
OTHER = FakeWindow(200, parent=ROOT)           # e.g. a chat window that popped up
MENU = FakeWindow(300, parent=ROOT)            # the quick menu itself


def make_manager(disp, **settings):
    values = {**SettingsManager.DEFAULTS, **settings}
    fake_settings = SimpleNamespace(get=values.get)
    backend = X11Backend(clipboard=object(), file_clipboard=SimpleNamespace(display=disp))
    return ClipboardManager(settings=fake_settings, backend=backend, store=HistoryStore(fake_settings))


def run_paste(manager, target, item_type="text"):
    """Run paste_to_active_window with GLib timers executed immediately; return the keys sent."""
    sent = []
    timers = []

    def fake_timeout_add(delay, callback):
        timers.append(callback)
        return len(timers)

    def fake_fake_input(disp, event_type, keycode):
        sent.append((event_type, keycode))

    with patch.object(backend_x11.GLib, "timeout_add", side_effect=fake_timeout_add), \
            patch.object(backend_x11.xtest, "fake_input", side_effect=fake_fake_input):
        manager.paste_to_active_window(item_type=item_type, target=target)
        while timers:
            timers.pop(0)()
    return sent


CTRL_V = [
    (X.KeyPress, 37),
    (X.KeyPress, 55),
    (X.KeyRelease, 55),
    (X.KeyRelease, 37),
]


class TestToplevelXid(unittest.TestCase):
    def test_child_window_resolves_to_its_toplevel(self):
        manager = make_manager(FakeDisplay([TARGET_CHILD]))
        self.assertEqual(manager.get_focused_window(), TARGET.id)

    def test_no_application_window_gives_none(self):
        # No focus (0), PointerRoot (1) and the root window itself.
        for focus in (0, 1, ROOT):
            manager = make_manager(FakeDisplay([focus]))
            self.assertIsNone(manager.get_focused_window(), focus)


class TestPasteOnSelect(unittest.TestCase):
    def test_pastes_when_focus_is_on_target(self):
        manager = make_manager(FakeDisplay([TARGET_CHILD]))
        self.assertEqual(run_paste(manager, TARGET.id), CTRL_V)

    def test_waits_until_focus_returns_to_target(self):
        manager = make_manager(FakeDisplay([MENU, MENU, OTHER, TARGET_CHILD]))
        self.assertEqual(run_paste(manager, TARGET.id), CTRL_V)

    def test_cancels_when_focus_stays_on_another_window(self):
        manager = make_manager(FakeDisplay([OTHER]))
        self.assertEqual(run_paste(manager, TARGET.id), [])

    def test_cancels_when_keys_stay_held(self):
        manager = make_manager(FakeDisplay([TARGET_CHILD], held_keycode=KEYCODES[XK.XK_Control_L]))
        self.assertEqual(run_paste(manager, TARGET.id), [])

    def test_no_target_copies_only(self):
        manager = make_manager(FakeDisplay([TARGET_CHILD]))
        self.assertEqual(run_paste(manager, None), [])

    def test_terminal_target_gets_ctrl_shift_v(self):
        terminal = FakeWindow(400, parent=ROOT, wm_class=("gnome-terminal-server", "Gnome-terminal"))
        manager = make_manager(FakeDisplay([terminal]))
        self.assertEqual(run_paste(manager, terminal.id), [
            (X.KeyPress, 37),
            (X.KeyPress, 50),
            (X.KeyPress, 55),
            (X.KeyRelease, 55),
            (X.KeyRelease, 50),
            (X.KeyRelease, 37),
        ])


def press(*keycodes):
    """The events for pressing keycodes in order and releasing them in reverse."""
    return [(X.KeyPress, k) for k in keycodes] + [(X.KeyRelease, k) for k in reversed(keycodes)]


class TestTerminalPasteShortcuts(unittest.TestCase):
    def paste_into(self, wm_class, item_type="text", **settings):
        window = FakeWindow(400, parent=ROOT, wm_class=wm_class)
        manager = make_manager(FakeDisplay([window]), **settings)
        return run_paste(manager, window.id, item_type)

    def test_reverse_dns_class_name_is_recognised(self):
        # WezTerm's class is "org.wezfurlong.wezterm".
        sent = self.paste_into(("org.wezfurlong.wezterm", "org.wezfurlong.wezterm"))
        self.assertEqual(sent, press(37, 50, 55))

    def test_files_use_the_terminal_shortcut(self):
        sent = self.paste_into(("Alacritty", "Alacritty"), item_type="files")
        self.assertEqual(sent, press(37, 50, 55))

    def test_images_get_ctrl_v_in_terminals(self):
        sent = self.paste_into(("Alacritty", "Alacritty"), item_type="image")
        self.assertEqual(sent, CTRL_V)

    def test_custom_shortcut_from_settings(self):
        sent = self.paste_into(
            ("kitty", "kitty"), terminal_apps=["kitty=<Ctrl><Super>v"]
        )
        self.assertEqual(sent, press(37, 133, 55))

    def test_custom_shortcut_with_another_key(self):
        sent = self.paste_into(
            ("xterm", "XTerm"), terminal_apps=["xterm=<Ctrl><Alt>Insert"]
        )
        self.assertEqual(sent, press(37, 64, 118))

    def test_application_removed_from_the_list_gets_ctrl_v(self):
        sent = self.paste_into(("Alacritty", "Alacritty"), terminal_apps=["kitty"])
        self.assertEqual(sent, CTRL_V)

    def test_invalid_shortcut_in_config_falls_back_to_ctrl_shift_v(self):
        # Ctrl+V would insert a control character in a terminal.
        with self.assertLogs("cinnamon_clipboard.core.clipboard", "WARNING"):
            sent = self.paste_into(("kitty", "kitty"), terminal_apps=["kitty=<Ctrl>"])
        self.assertEqual(sent, press(37, 50, 55))


    def test_unsupported_modifier_in_config_falls_back_to_ctrl_shift_v(self):
        # Meta cannot be typed: before, only the V of "<Meta>v" was sent.
        with self.assertLogs("cinnamon_clipboard.core.clipboard", "WARNING"):
            sent = self.paste_into(("kitty", "kitty"), terminal_apps=["kitty=<Meta>v"])
        self.assertEqual(sent, press(37, 50, 55))

    def test_velocitty_gets_ctrl_shift_v(self):
        # Linux Mint 27's terminal; its class is "org.x.velocitty".
        sent = self.paste_into(("org.x.velocitty", "org.x.velocitty"))
        self.assertEqual(sent, press(37, 50, 55))

if __name__ == "__main__":
    unittest.main()
