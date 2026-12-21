"""The Wayland path: backend selection, BridgeBackend against a fake bridge, degraded mode."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GLib

from cinnamon_clipboard.core import backend_bridge, bridge_setup
from cinnamon_clipboard.core.backend_bridge import BridgeBackend
from cinnamon_clipboard.core.backends import uses_bridge
from cinnamon_clipboard.core.bridge import BridgeChange, BridgeClient
from cinnamon_clipboard.core.clipboard import ClipboardManager
from cinnamon_clipboard.core.history import HistoryStore
from cinnamon_clipboard.core.settings import SettingsManager

URIS = "file:///{dir}/one%20file.txt\r\nfile:///{dir}/missing.txt\r\n"


def bridge_error(message="no"):
    return GLib.Error.new_literal(GLib.quark_from_string("test"), message, 1)


class FakeClient:
    """Stands in for BridgeClient: clipboard formats in `formats`, calls in `calls`."""

    def __init__(self, file_dir, available=True):
        self.file_dir = str(file_dir)
        self.available = available
        self.outdated = False
        self.on_change = None
        self.on_availability = None
        self.formats = {}
        self.calls = []
        self.focused = []
        self.failing = set()
        self.pointer_state = (10, 20, 0, (0, 0, 1920, 1040))

    def emit(self, mimes=None, text="", own=False, status="ok", serial=1):
        mimes = tuple(self.formats) if mimes is None else tuple(mimes)
        self.on_change(BridgeChange(mimes, text, own, status, serial))

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if name in self.failing:
            raise bridge_error(f"{name} failed")

    def read_to_file(self, mime, file_name, max_bytes):
        self._call("ReadToFile", mime, file_name, max_bytes)
        data = self.formats[mime]
        (Path(self.file_dir) / file_name).write_bytes(data)
        return len(data), False

    def set_text(self, text):
        self._call("SetText", text)

    def set_content(self, mime, file_name):
        self._call("SetContent", mime, file_name, (Path(self.file_dir) / file_name).read_bytes())

    def send_keys(self, accelerator, delay_ms=0):
        self._call("SendKeys", accelerator)

    def focused_window(self):
        return list(self.focused)

    def pointer(self):
        self._call("PointerPosition")
        return self.pointer_state

    def place_window(self, title, x, y):
        self._call("PlaceWindow", title, x, y)


class FakeFileClipboard:
    def __init__(self, succeeds=True):
        self.succeeds = succeeds
        self.paths = None
        self.window = SimpleNamespace(id=42)
        self.clipboard = "CLIPBOARD"
        self.owner = 42
        self.display = SimpleNamespace(get_selection_owner=lambda _atom: SimpleNamespace(id=self.owner))

    def set_files(self, paths):
        self.paths = paths
        return self.succeeds


class FakeGtkClipboard:
    def __init__(self):
        self.text = None
        self.image = None
        self.stored = False

    def set_text(self, text, _length):
        self.text = text

    def set_image(self, pixbuf):
        self.image = pixbuf

    def store(self):
        self.stored = True


def make_pixbuf(width=4, height=3):
    pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, width, height)
    pixbuf.fill(0x3366CCFF)
    return pixbuf


def png_bytes(width=4, height=3):
    return make_pixbuf(width, height).save_to_bufferv("png", [], [])[1]


class BridgeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.client = FakeClient(self.dir)
        self.file_clipboard = FakeFileClipboard()
        self.gtk = FakeGtkClipboard()
        self.backend = BridgeBackend(
            client=self.client,
            file_clipboard_factory=lambda: self.file_clipboard,
            gtk_clipboard=self.gtk,
        )
        self.changes = 0
        self.backend.connect(self._changed)

    def _changed(self):
        self.changes += 1

    def leftover_files(self):
        return sorted(p.name for p in self.dir.iterdir())


class TestBackendChoice(unittest.TestCase):
    def test_session_type_decides(self):
        self.assertTrue(uses_bridge({"XDG_SESSION_TYPE": "wayland"}))
        self.assertFalse(uses_bridge({"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}))
        self.assertFalse(uses_bridge({}))

    def test_wayland_display_counts_unless_the_session_says_x11(self):
        self.assertTrue(uses_bridge({"WAYLAND_DISPLAY": "wayland-0"}))
        self.assertFalse(uses_bridge({"WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "x11"}))

    def test_override(self):
        self.assertTrue(uses_bridge({"XDG_SESSION_TYPE": "x11", "CINNAMON_CLIPBOARD_BACKEND": "bridge"}))
        self.assertFalse(uses_bridge({"XDG_SESSION_TYPE": "wayland", "CINNAMON_CLIPBOARD_BACKEND": "X11"}))
        with self.assertLogs("cinnamon_clipboard.core.backends", "WARNING"):
            self.assertTrue(uses_bridge({"XDG_SESSION_TYPE": "wayland", "CINNAMON_CLIPBOARD_BACKEND": "gtk"}))


class TestBridgeClientVersion(unittest.TestCase):
    def make_client(self, info):
        client = BridgeClient.__new__(BridgeClient)
        client.available = False
        client.version = None
        client.file_dir = None
        client.problem = "not running"
        client.outdated = False
        client._reload_tried = False
        client.bus = None
        client.on_availability = None
        client.call = lambda method, *args: (json.dumps(info),)
        return client

    def test_current_bridge_is_used(self):
        client = self.make_client({"bridge": "0.7", "file_dir": "/run/user/1/x"})
        seen = []
        client.on_availability = seen.append
        client._on_name_appeared(None, None, None)
        self.assertTrue(client.available)
        self.assertEqual(client.file_dir, "/run/user/1/x")
        self.assertEqual(seen, [True])

    def appear_with_installed(self, running, installed):
        client = self.make_client({"bridge": running, "file_dir": "/run/user/1/x"})
        with patch.object(bridge_setup.BridgeSetup, "__init__", lambda self: None), \
                patch.object(bridge_setup.BridgeSetup, "installed_version", return_value=installed), \
                patch.object(bridge_setup, "reload_extension") as reload_extension, \
                self.assertLogs("cinnamon_clipboard.core.bridge", "INFO"):
            client._on_name_appeared(None, None, None)
            client._on_name_appeared(None, None, None)  # it is still the old one
        return client, reload_extension

    def test_older_bridge_is_refused(self):
        client, reload_extension = self.appear_with_installed("0.6", installed=(0, 6))
        self.assertFalse(client.available)
        self.assertTrue(client.outdated)
        self.assertIn("0.7 or later", client.problem)
        reload_extension.assert_not_called()  # a reload would load the same old files

    def test_updated_bridge_is_reloaded_once(self):
        # After an upgrade Cinnamon still runs the old code.
        client, reload_extension = self.appear_with_installed("0.6", installed=(0, 7))
        self.assertFalse(client.available)
        reload_extension.assert_called_once()

    def test_vanishing_bridge_is_reported(self):
        client = self.make_client({"bridge": "0.7"})
        client._on_name_appeared(None, None, None)
        seen = []
        client.on_availability = seen.append
        with self.assertLogs("cinnamon_clipboard.core.bridge", "WARNING"):
            client._on_name_vanished(None, None)
        self.assertFalse(client.available)
        self.assertEqual(seen, [False])


class TestReading(BridgeTestCase):
    def test_text_comes_from_the_signal(self):
        self.client.emit(["text/plain;charset=utf-8"], text="hello")
        self.assertEqual(self.changes, 1)
        self.assertEqual(self.backend.read_text(), "hello")
        self.assertEqual(self.client.calls, [])

    def test_truncated_text_is_read_whole(self):
        whole = "é" * 700_000
        self.client.formats = {"text/plain;charset=utf-8": whole.encode()}
        self.client.emit(text=whole[:524_288], status="truncated")
        self.assertEqual(self.backend.read_text(), whole)
        self.assertEqual(self.leftover_files(), [])

    def test_no_text_for_other_statuses(self):
        for status in ("cleared", "empty", "no-text", "timeout", "failed: x"):
            self.client.emit([], text="", status=status)
            self.assertIsNone(self.backend.read_text(), status)

    def test_image(self):
        self.client.formats = {"image/png": png_bytes(4, 3), "text/plain": b"x"}
        self.client.emit(status="ok", text="x")
        self.assertTrue(self.backend.image_available())
        pixbuf = self.backend.read_image()
        self.assertEqual((pixbuf.get_width(), pixbuf.get_height()), (4, 3))
        self.assertEqual(self.leftover_files(), [])

    def test_broken_image_is_read_once_more(self):
        good = png_bytes()
        reads = []

        def read_to_file(mime, file_name, max_bytes):
            reads.append(mime)
            data = b"\x89PNG broken" if len(reads) == 1 else good
            (self.dir / file_name).write_bytes(data)
            return len(data), False

        self.client.read_to_file = read_to_file
        self.client.emit(["image/png"], status="no-text")
        with patch.object(backend_bridge.time, "sleep") as sleep:
            self.assertIsNotNone(self.backend.read_image())
        self.assertEqual(len(reads), 2)
        sleep.assert_called_once()

    def test_files(self):
        (self.dir / "one file.txt").write_text("x")
        uris = URIS.format(dir=str(self.dir).lstrip("/"))
        self.client.formats = {"text/uri-list": uris.encode()}
        self.client.emit(status="no-text")
        self.assertTrue(self.backend.offers_files())
        self.assertEqual(self.backend.read_files(), [str(self.dir / "one file.txt")])

    def test_secret_hint(self):
        self.client.formats = {"text/plain": b"pw", "x-kde-passwordManagerHint": b"secret"}
        self.client.emit(text="pw")
        self.assertTrue(self.backend.is_secret())
        self.client.formats = {"text/plain": b"pw"}
        self.client.emit(text="pw")
        self.assertFalse(self.backend.is_secret())

    def test_source_is_the_focused_window(self):
        self.client.focused = ["KeePassXC", "keepassxc", "wayland", "org.keepassxc.KeePassXC", "t", "7"]
        self.assertIn("keepassxc", self.backend.source_app_names())

    def test_nothing_is_read_without_the_bridge(self):
        self.client.formats = {"image/png": png_bytes()}
        self.client.emit(status="no-text")
        self.client.available = False
        self.assertIsNone(self.backend.read_image())
        self.assertEqual(self.client.calls, [])


class TestWriting(BridgeTestCase):
    def test_text_goes_through_the_bridge(self):
        self.assertTrue(self.backend.set_text("hi"))
        self.assertEqual(self.client.calls, [("SetText", "hi")])
        self.assertIsNone(self.gtk.text)

    def test_image_goes_through_a_private_file(self):
        self.assertTrue(self.backend.set_image(make_pixbuf(5, 2)))
        name, mime, _file, data = self.client.calls[0]
        self.assertEqual((name, mime), ("SetContent", "image/png"))
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertEqual(self.leftover_files(), [])

    def test_without_the_bridge_gtk_sets_the_clipboard(self):
        self.client.available = False
        self.assertTrue(self.backend.set_text("hi"))
        self.assertEqual((self.gtk.text, self.gtk.stored), ("hi", True))
        self.assertEqual(self.client.calls, [])

    def test_a_failing_bridge_falls_back_to_gtk(self):
        self.client.failing.add("SetText")
        with self.assertLogs("cinnamon_clipboard.core.backend_bridge", "WARNING"):
            self.assertTrue(self.backend.set_text("hi"))
        self.assertEqual(self.gtk.text, "hi")

    def test_files_go_through_xwayland(self):
        self.assertTrue(self.backend.set_files(["/tmp/a"]))
        self.assertEqual(self.file_clipboard.paths, ["/tmp/a"])
        self.assertEqual(self.client.calls, [])

    def test_files_without_xwayland_become_a_uri_list(self):
        backend = BridgeBackend(client=self.client, file_clipboard_factory=lambda: None)
        self.assertTrue(backend.set_files(["/tmp/a b"]))
        name, mime, _file, data = self.client.calls[0]
        self.assertEqual((name, mime, data), ("SetContent", "text/uri-list", b"file:///tmp/a%20b\r\n"))
        self.assertEqual(self.leftover_files(), [])


class TestOwnChanges(BridgeTestCase):
    def test_the_bridge_flag_decides(self):
        self.client.emit(["text/plain"], text="a", own=True)
        self.assertTrue(self.backend.change_is_own())
        self.client.emit(["text/plain"], text="b", own=False)
        self.assertFalse(self.backend.change_is_own())

    def test_own_file_copy_is_recognized_by_the_x11_owner(self):
        self.backend.set_files(["/tmp/a"])
        self.client.emit(["x-special/gnome-copied-files", "text/uri-list"], status="no-text")
        self.assertTrue(self.backend.change_is_own())
        self.file_clipboard.owner = 99  # another X11 program copied files
        self.assertFalse(self.backend.change_is_own())


class TestPaste(BridgeTestCase):
    MENU = ("cinnamon-clipboard", "", "wayland", "", "menu", "9")
    KITTY = ("kitty", "kitty", "wayland", "", "~", "7")

    def run_paste(self, focus_sequence, modifier_sequence=(0,)):
        """Paste with the focus and the held modifiers changing as given, one entry per try."""
        def stepper(sequence):
            values = iter(sequence)
            last = [sequence[-1]]

            def step():
                last[0] = next(values, last[0])
                return last[0]
            return step

        focused = stepper(focus_sequence)
        modifiers = stepper(list(modifier_sequence))
        self.client.focused_window = focused
        self.client.pointer = lambda: (0, 0, modifiers(), (0, 0, 100, 100))
        pending = []
        with patch.object(backend_bridge.GLib, "timeout_add", lambda _ms, fn: pending.append(fn)):
            self.backend.paste("7", lambda names: "<Ctrl><Shift>v" if "kitty" in names else "<Ctrl>v")
            tries = 0
            while pending:
                tries += 1
                pending.pop(0)()
        return tries

    def sent_keys(self):
        return [call for call in self.client.calls if call[0] == "SendKeys"]

    def test_pastes_once_the_target_has_the_focus(self):
        self.run_paste([self.MENU, self.MENU, self.KITTY])
        self.assertEqual(self.sent_keys(), [("SendKeys", "<Ctrl><Shift>v")])

    def test_gives_up_if_the_focus_does_not_return(self):
        self.run_paste([["gedit", "", "wayland", "", "x", "8"]])
        self.assertEqual(self.sent_keys(), [])

    def test_waits_for_held_modifiers(self):
        alt, num_lock = 0x8, 0x10
        tries = self.run_paste([self.KITTY], [alt, alt, num_lock])
        self.assertEqual(self.sent_keys(), [("SendKeys", "<Ctrl><Shift>v")])
        self.assertEqual(tries, 3)

    def test_does_not_paste_while_a_modifier_stays_held(self):
        self.run_paste([self.KITTY], [0x4])
        self.assertEqual(self.sent_keys(), [])

    def test_focused_window_is_the_bridge_id(self):
        self.client.focused = ["a", "b", "x11", "", "t", "12"]
        self.assertEqual(self.backend.focused_window(), "12")
        self.client.available = False
        self.assertIsNone(self.backend.focused_window())


class TestPointerAndPlacement(BridgeTestCase):
    def test_pointer_and_placement_go_to_the_bridge(self):
        self.assertEqual(self.backend.pointer(), self.client.pointer_state)
        self.assertTrue(self.backend.place_window("menu", 5, 6))
        self.assertEqual(self.client.calls[-1], ("PlaceWindow", "menu", 5, 6))

    def test_nothing_without_the_bridge(self):
        self.client.available = False
        self.assertIsNone(self.backend.pointer())
        self.assertFalse(self.backend.place_window("menu", 5, 6))
        self.assertEqual(self.client.calls, [])

    def test_failures_are_not_fatal(self):
        self.client.failing = {"PointerPosition", "PlaceWindow"}
        self.assertIsNone(self.backend.pointer())
        self.assertFalse(self.backend.place_window("menu", 5, 6))


class TestManagerOnWayland(BridgeTestCase):
    def setUp(self):
        super().setUp()
        values = {**SettingsManager.DEFAULTS, "history_mode": "temporary", "max_history": 100}
        settings = SimpleNamespace(get=values.get)
        store = HistoryStore(settings)  # not opened: in memory only
        store.notify_changed = lambda: None
        self.manager = ClipboardManager(settings=settings, backend=self.backend, store=store)
        self.notifications = []
        self.messages = []

        def notify(title, message):
            self.notifications.append(title)
            self.messages.append(message)
        self.manager._show_notification = notify

    def process(self, **change):
        self.client.emit(**change)
        self.manager._process_clipboard_content()

    def texts(self):
        return [item["data"] for item in self.manager.history]

    def test_own_copies_are_not_recorded_and_leave_no_flag_behind(self):
        self.process(mimes=["text/plain"], text="first")
        self.manager.copy_item_to_system(self.manager.history[0])
        self.process(mimes=["text/plain"], text="first", own=True)
        # A copy whose signal never came must not swallow the next real copy.
        self.manager.is_self_copying = True
        self.process(mimes=["text/plain"], text="second")
        self.assertEqual(self.texts(), ["second", "first"])

    def test_manager_passes_pointer_and_placement_on(self):
        self.assertTrue(self.manager.uses_bridge)
        self.assertEqual(self.manager.pointer_position(), self.client.pointer_state)
        self.assertTrue(self.manager.place_window("menu", 1, 2))

    def test_x11_manager_has_neither(self):
        manager = ClipboardManager(settings=self.manager.settings, backend=SimpleNamespace(), store=self.manager.store)
        self.assertFalse(manager.uses_bridge)
        self.assertIsNone(manager.pointer_position())
        self.assertFalse(manager.place_window("menu", 1, 2))

    def test_missing_bridge_is_reported(self):
        self.client.available = False
        with self.assertLogs("cinnamon_clipboard.core.clipboard", "WARNING"):
            self.manager._check_bridge_started()
            self.manager._on_bridge_availability(False)
        self.assertEqual(len(self.notifications), 2)
        self.assertIn("System Settings", self.messages[0])
        self.client.available = True
        self.manager._check_bridge_started()
        self.assertEqual(len(self.notifications), 2)

    def test_outdated_bridge_is_reported_as_such(self):
        self.client.available = False
        self.client.outdated = True
        with self.assertLogs("cinnamon_clipboard.core.clipboard", "WARNING"):
            self.manager._check_bridge_started()
        self.assertIn("out of date", self.messages[0])

    def test_no_notice_while_the_app_offers_the_extension(self):
        self.client.available = False
        self.manager.bridge_notice_suppressed = True
        with self.assertLogs("cinnamon_clipboard.core.clipboard", "WARNING"):
            self.manager._check_bridge_started()
        self.assertEqual(self.notifications, [])


if __name__ == "__main__":
    unittest.main()
