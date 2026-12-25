"""The Wayland path: backend selection, BridgeBackend against a fake bridge, degraded mode."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gi

gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, Gio, GLib

from cinnamon_clipboard.core import backend_bridge, bridge, bridge_setup
from cinnamon_clipboard.core.backend_bridge import BridgeBackend
from cinnamon_clipboard.core.backends import ImageTooLarge, uses_bridge
from cinnamon_clipboard.core.bridge import (
    CLIPBOARD_CHANGED_ERROR,
    FOCUS_CHANGED_ERROR,
    BridgeChange,
    BridgeClient,
)
from cinnamon_clipboard.core.clipboard import ClipboardManager
from cinnamon_clipboard.core.file_lists import TooManyFiles
from cinnamon_clipboard.core.history import HistoryStore
from cinnamon_clipboard.core.settings import SettingsManager

URIS = "file:///{dir}/one%20file.txt\r\nfile:///{dir}/missing.txt\r\n"


def bridge_error(message="no"):
    return GLib.Error.new_literal(GLib.quark_from_string("test"), message, 1)


def named_bridge_error(name, message="no"):
    """A bridge error as GDBus reports it: the D-Bus name is in the message."""
    return GLib.Error.new_literal(Gio.io_error_quark(), f"GDBus.Error:{name}: {message}",
                                  Gio.IOErrorEnum.DBUS_ERROR)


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
        self.errors = {}
        self.serials = []  # the serial of each ReadToFile  # method name -> list of errors to raise, one per call
        self.truncate_at = None  # like the bridge: cut a format off past max_bytes, if set
        self.pointer_state = (10, 20, 0, (0, 0, 1920, 1040))

    def emit(self, mimes=None, own=False, status="ok", serial=1, source=()):
        mimes = tuple(self.formats) if mimes is None else tuple(mimes)
        self.on_change(BridgeChange(mimes, own, status, serial, tuple(source)))

    def _call(self, name, *args):
        self.calls.append((name, *args))
        if name in self.failing:
            raise bridge_error(f"{name} failed")
        if self.errors.get(name):
            raise self.errors[name].pop(0)

    def read_to_file(self, mime, file_name, max_bytes, serial=0):
        self.serials.append(serial)
        self._call("ReadToFile", mime, file_name, max_bytes)
        data = self.formats[mime]
        truncated = len(data) > max_bytes
        if truncated and self.truncate_at is not None:
            data = data[:self.truncate_at]  # the bridge may stop somewhat past max_bytes
        (Path(self.file_dir) / file_name).write_bytes(data)
        return len(data), truncated

    def set_text(self, text):
        self._call("SetText", text)

    def set_content(self, mime, file_name):
        self._call("SetContent", mime, file_name, (Path(self.file_dir) / file_name).read_bytes())

    def send_keys(self, accelerator, delay_ms=0, window_id=""):
        self._call("SendKeys", accelerator, window_id)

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


CINNAMON = ":1.5"


class BridgeClientTestCase(unittest.TestCase):
    """A BridgeClient without a bus: Cinnamon is CINNAMON, the runtime folder a temporary one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file_dir = Path(tmp.name) / "cinnamon-clipboard-bridge"
        patcher = patch.object(bridge, "expected_file_dir", return_value=self.file_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_client(self, info=None):
        info = {"bridge": "0.8", "file_dir": str(self.file_dir)} if info is None else info
        client = BridgeClient.__new__(BridgeClient)
        client.available = False
        client.version = None
        client.file_dir = None
        client.problem = "not running"
        client.outdated = False
        client._reload_tried = False
        client._owner = None
        client.bus = None
        client.on_availability = None
        client.on_change = None
        client._name_owner = lambda name: CINNAMON if name == "org.Cinnamon" else None
        self.info_calls = []

        def call(method, *args):
            self.info_calls.append(client._owner)
            return (json.dumps(info),)
        client.call = call
        return client


class TestBridgeClientVersion(BridgeClientTestCase):
    def test_current_bridge_is_used(self):
        client = self.make_client()
        seen = []
        client.on_availability = seen.append
        client._on_name_appeared(None, None, CINNAMON)
        self.assertTrue(client.available)
        self.assertEqual(client.file_dir, str(self.file_dir))
        self.assertEqual(seen, [True])

    def appear_with_installed(self, running, installed):
        client = self.make_client({"bridge": running, "file_dir": str(self.file_dir)})
        with patch.object(bridge_setup.BridgeSetup, "__init__", lambda self: None), \
                patch.object(bridge_setup.BridgeSetup, "installed_version", return_value=installed), \
                patch.object(bridge_setup, "reload_extension") as reload_extension, \
                self.assertLogs("cinnamon_clipboard.core.bridge", "INFO"):
            client._on_name_appeared(None, None, CINNAMON)
            client._on_name_appeared(None, None, CINNAMON)  # it is still the old one
        return client, reload_extension

    def test_older_bridge_is_refused(self):
        client, reload_extension = self.appear_with_installed("0.7", installed=(0, 7))
        self.assertFalse(client.available)
        self.assertTrue(client.outdated)
        self.assertIn("0.8 or later", client.problem)
        reload_extension.assert_not_called()  # a reload would load the same old files

    def test_updated_bridge_is_reloaded_once(self):
        # After an upgrade Cinnamon still runs the old code.
        client, reload_extension = self.appear_with_installed("0.7", installed=(0, 8))
        self.assertFalse(client.available)
        reload_extension.assert_called_once()

    def test_vanishing_bridge_is_reported_and_forgotten(self):
        client = self.make_client()
        client._on_name_appeared(None, None, CINNAMON)
        seen = []
        client.on_availability = seen.append
        with self.assertLogs("cinnamon_clipboard.core.bridge", "WARNING"):
            client._on_name_vanished(None, None)
        self.assertFalse(client.available)
        self.assertEqual(seen, [False])
        self.assertEqual((client._owner, client.file_dir, client.version), (None, None, None))


class TestBridgeClientTrust(BridgeClientTestCase):
    def appear(self, owner=CINNAMON, info=None):
        client = self.make_client(info)
        with self.assertLogs("cinnamon_clipboard.core.bridge", "WARNING") as logs:
            client._on_name_appeared(None, None, owner)
        return client, " ".join(logs.output)

    def test_bridge_name_owned_outside_cinnamon_is_not_used(self):
        client, log = self.appear(owner=":1.99")
        self.assertFalse(client.available)
        self.assertIn("not by Cinnamon", log)
        self.assertEqual(self.info_calls, [])  # not even asked for its file folder
        self.assertIsNone(client.file_dir)

    def test_no_cinnamon_no_bridge(self):
        client = self.make_client()
        client._name_owner = lambda name: None
        with self.assertLogs("cinnamon_clipboard.core.bridge", "WARNING"):
            client._on_name_appeared(None, None, CINNAMON)
        self.assertFalse(client.available)

    def test_info_is_asked_of_the_checked_owner(self):
        client = self.make_client()
        client._on_name_appeared(None, None, CINNAMON)
        self.assertEqual(self.info_calls, [CINNAMON])

    def test_calls_go_to_the_unique_name(self):
        client = BridgeClient.__new__(BridgeClient)
        client._owner = None
        calls = []
        client.bus = SimpleNamespace(call_sync=lambda dest, *args: calls.append(dest))
        with self.assertRaises(GLib.Error):
            client.call("Ping")  # nothing checked yet: no call at all
        client._owner = CINNAMON
        client.call("Ping")
        self.assertEqual(calls, [CINNAMON])

    def test_other_file_folder_is_refused(self):
        client, log = self.appear(info={"bridge": "0.8", "file_dir": "/home/someone/.ssh"})
        self.assertFalse(client.available)
        self.assertIn("/home/someone/.ssh", log)
        self.assertIsNone(client.file_dir)

    def test_file_folder_that_is_a_link_is_refused(self):
        elsewhere = self.file_dir.parent / "elsewhere"
        elsewhere.mkdir()
        self.file_dir.symlink_to(elsewhere)
        client, log = self.appear()
        self.assertFalse(client.available)
        self.assertIn("unusable", log)

    def test_file_folder_that_is_a_file_is_refused(self):
        self.file_dir.write_text("x")
        client, _log = self.appear()
        self.assertFalse(client.available)

    def test_file_folder_is_created_private_or_made_private(self):
        client = self.make_client()
        client._on_name_appeared(None, None, CINNAMON)
        self.assertTrue(client.available)
        self.assertEqual(self.file_dir.stat().st_mode & 0o777, 0o700)
        self.file_dir.chmod(0o755)
        client._on_name_appeared(None, None, CINNAMON)
        self.assertTrue(client.available)
        self.assertEqual(self.file_dir.stat().st_mode & 0o777, 0o700)


class TestBridgeClientSignal(unittest.TestCase):
    def make_client(self):
        client = BridgeClient.__new__(BridgeClient)
        client._owner = CINNAMON
        self.seen = []
        client.on_change = self.seen.append
        return client

    def test_signal_carries_formats_and_source_but_no_content(self):
        client = self.make_client()
        source = ["Gedit", "gedit", "wayland", "org.gnome.gedit", "t", "3"]
        params = GLib.Variant("(asbsuas)", (["text/plain"], False, "ok", 5, source))
        client._on_signal(None, CINNAMON, None, None, None, params)
        self.assertEqual(self.seen, [BridgeChange(("text/plain",), False, "ok", 5, tuple(source))])

    def test_signal_from_another_sender_is_ignored(self):
        client = self.make_client()
        params = GLib.Variant("(asbsuas)", (["text/plain"], False, "ok", 5, []))
        client._on_signal(None, ":1.99", None, None, None, params)
        client._owner = None  # the bridge went away
        client._on_signal(None, CINNAMON, None, None, None, params)
        self.assertEqual(self.seen, [])

    def test_signal_of_an_older_bridge_is_ignored(self):
        client = self.make_client()
        params = GLib.Variant("(assbsu)", (["text/plain"], "secret", False, "ok", 5))
        with self.assertLogs("cinnamon_clipboard.core.bridge", "WARNING"):
            client._on_signal(None, CINNAMON, None, None, None, params)
        self.assertEqual(self.seen, [])


class TestReading(BridgeTestCase):
    def test_text_is_read_only_when_asked_for(self):
        self.client.formats = {"text/plain;charset=utf-8": "héllo".encode()}
        self.client.emit()
        self.assertEqual(self.changes, 1)
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.backend.read_text(), "héllo")
        self.assertEqual([c[0] for c in self.client.calls], ["ReadToFile"])
        self.assertEqual(self.leftover_files(), [])

    def test_long_text_is_read_whole(self):
        whole = "é" * 700_000
        self.client.formats = {"text/plain;charset=utf-8": whole.encode()}
        self.client.emit()
        self.assertEqual(self.backend.read_text(), whole)
        self.assertEqual(self.leftover_files(), [])

    def test_no_text_without_a_text_format(self):
        self.client.emit([], status="cleared")
        self.assertIsNone(self.backend.read_text())
        self.client.formats = {"image/png": png_bytes()}
        self.client.emit()
        self.assertIsNone(self.backend.read_text())
        self.assertEqual(self.client.calls, [])

    def test_text_over_the_limit_is_not_read(self):
        self.client.formats = {"text/plain": b"x" * 20}
        self.client.truncate_at = 12
        self.client.emit()
        with patch.object(backend_bridge, "MAX_TEXT_BYTES", 10), \
                patch.object(Path, "read_bytes", side_effect=AssertionError("read")), \
                self.assertLogs("cinnamon_clipboard.core.backend_bridge", "INFO"):
            self.assertIsNone(self.backend.read_text())
        self.assertEqual(self.leftover_files(), [])

    def test_reads_are_for_the_checked_change(self):
        self.client.formats = {"text/plain": b"one"}
        self.client.emit(serial=41)
        self.assertEqual(self.backend.read_text(), "one")
        self.assertEqual(self.client.serials, [41])

    def test_read_after_a_newer_change_gets_nothing(self):
        self.client.formats = {"text/plain": b"pw"}
        self.client.emit(serial=41)
        self.client.errors["ReadToFile"] = [named_bridge_error(CLIPBOARD_CHANGED_ERROR)]
        self.assertIsNone(self.backend.read_text())
        self.assertEqual(self.leftover_files(), [])

    def test_empty_text_is_no_text(self):
        # Muffin keeps an empty copy when an owner quits without answering.
        self.client.formats = {"text/plain": b""}
        self.client.emit()
        self.assertIsNone(self.backend.read_text())

    def test_image(self):
        self.client.formats = {"image/png": png_bytes(4, 3), "text/plain": b"x"}
        self.client.emit()
        self.assertTrue(self.backend.image_available())
        pixbuf = self.backend.read_image()
        self.assertEqual((pixbuf.get_width(), pixbuf.get_height()), (4, 3))
        self.assertEqual(self.leftover_files(), [])

    def test_huge_image_is_refused_before_decoding(self):
        self.client.formats = {"image/png": png_bytes(40, 30)}
        self.client.emit()
        with patch.object(backend_bridge.GdkPixbuf.Pixbuf, "new_from_file", side_effect=AssertionError("decoded")), \
                self.assertRaises(ImageTooLarge) as raised:
            self.backend.read_image(max_pixels=1000)
        self.assertEqual((raised.exception.width, raised.exception.height), (40, 30))
        self.assertEqual(self.leftover_files(), [])
        self.assertIsNotNone(self.backend.read_image(max_pixels=1200))

    def test_broken_image_is_read_once_more(self):
        good = png_bytes()
        reads = []

        def read_to_file(mime, file_name, max_bytes, serial=0):
            reads.append(mime)
            data = b"\x89PNG broken" if len(reads) == 1 else good
            (self.dir / file_name).write_bytes(data)
            return len(data), False

        self.client.read_to_file = read_to_file
        self.client.emit(["image/png"])
        with patch.object(backend_bridge.time, "sleep") as sleep:
            self.assertIsNotNone(self.backend.read_image())
        self.assertEqual(len(reads), 2)
        sleep.assert_called_once()

    def test_files(self):
        (self.dir / "one file.txt").write_text("x")
        uris = URIS.format(dir=str(self.dir).lstrip("/"))
        self.client.formats = {"text/uri-list": uris.encode()}
        self.client.emit()
        self.assertTrue(self.backend.offers_files())
        self.assertEqual(self.backend.read_files(), [str(self.dir / "one file.txt")])

    def test_file_list_too_long_to_read_whole(self):
        (self.dir / "one file.txt").write_text("x")
        uris = URIS.format(dir=str(self.dir).lstrip("/"))
        self.client.formats = {"text/uri-list": uris.encode()}
        self.client.emit()
        with patch.object(backend_bridge, "MAX_FILE_LIST_BYTES", len(uris) - 5), \
                self.assertRaises(TooManyFiles) as raised:
            self.backend.read_files()
        self.assertTrue(raised.exception.at_least)
        self.assertEqual(raised.exception.count, 2)

    def test_empty_secret_hint_counts_as_secret(self):
        # As a GTK 4 window serves it on Cinnamon 6.8's Wayland.
        self.client.formats = {"text/plain": b"pw", "x-kde-passwordManagerHint": b""}
        self.client.emit()
        with self.assertLogs("cinnamon_clipboard.core.backend_bridge", "INFO"):
            self.assertTrue(self.backend.is_secret())
        self.client.formats = {"text/plain": b"pw", "x-kde-passwordManagerHint": b"public"}
        self.client.emit()
        self.assertFalse(self.backend.is_secret())

    def test_unreadable_secret_hint_counts_as_secret(self):
        self.client.formats = {"text/plain": b"pw", "x-kde-passwordManagerHint": b"secret"}
        self.client.failing = {"ReadToFile"}
        self.client.emit()
        with self.assertLogs("cinnamon_clipboard.core.backend_bridge", "INFO"):
            self.assertTrue(self.backend.is_secret())

    def test_secret_hint(self):
        self.client.formats = {"text/plain": b"pw", "x-kde-passwordManagerHint": b"secret"}
        self.client.emit()
        self.assertTrue(self.backend.is_secret())
        self.client.formats = {"text/plain": b"pw"}
        self.client.emit()
        self.assertFalse(self.backend.is_secret())

    def test_source_is_the_window_focused_at_the_copy(self):
        self.client.focused = ["Gedit", "gedit", "wayland", "org.gnome.gedit", "t", "3"]
        self.client.emit(["text/plain"], source=["KeePassXC", "keepassxc", "wayland", "org.keepassxc.KeePassXC", "t", "7"])
        names = self.backend.source_app_names()
        self.assertIn("keepassxc", names)
        self.assertNotIn("gedit", names)

    def test_source_falls_back_to_the_focused_window(self):
        self.client.focused = ["KeePassXC", "keepassxc", "wayland", "org.keepassxc.KeePassXC", "t", "7"]
        self.assertIn("keepassxc", self.backend.source_app_names())
        self.client.emit(["text/plain"])
        self.assertIn("keepassxc", self.backend.source_app_names())

    def test_nothing_is_read_without_the_bridge(self):
        self.client.formats = {"image/png": png_bytes()}
        self.client.emit()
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
        self.client.emit(["text/plain"], own=True)
        self.assertTrue(self.backend.change_is_own())
        self.client.emit(["text/plain"], own=False)
        self.assertFalse(self.backend.change_is_own())

    def test_own_file_copy_is_recognized_by_the_x11_owner(self):
        self.backend.set_files(["/tmp/a"])
        self.client.emit(["x-special/gnome-copied-files", "text/uri-list"])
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
        self.assertEqual(self.sent_keys(), [("SendKeys", "<Ctrl><Shift>v", "7")])

    def test_gives_up_if_the_focus_does_not_return(self):
        self.run_paste([["gedit", "", "wayland", "", "x", "8"]])
        self.assertEqual(self.sent_keys(), [])

    def test_waits_for_held_modifiers(self):
        alt, num_lock = 0x8, 0x10
        tries = self.run_paste([self.KITTY], [alt, alt, num_lock])
        self.assertEqual(self.sent_keys(), [("SendKeys", "<Ctrl><Shift>v", "7")])
        self.assertEqual(tries, 3)

    def test_does_not_paste_while_a_modifier_stays_held(self):
        self.run_paste([self.KITTY], [0x4])
        self.assertEqual(self.sent_keys(), [])

    def test_focus_lost_while_typing_is_retried(self):
        self.client.errors["SendKeys"] = [named_bridge_error(FOCUS_CHANGED_ERROR)]
        tries = self.run_paste([self.KITTY])
        self.assertEqual(self.sent_keys(), [("SendKeys", "<Ctrl><Shift>v", "7")] * 2)
        self.assertEqual(tries, 2)

    def test_focus_that_never_comes_back_while_typing_gives_up(self):
        self.client.errors["SendKeys"] = [named_bridge_error(FOCUS_CHANGED_ERROR)] * 100
        self.run_paste([self.KITTY])
        self.assertEqual(len(self.sent_keys()), backend_bridge.PASTE_RETRIES + 1)
        self.assertNotIn("<Ctrl>v", [call[1] for call in self.sent_keys()])

    def test_other_failure_falls_back_to_ctrl_v_for_the_same_window(self):
        self.client.errors["SendKeys"] = [named_bridge_error("org.gnome.gjs.JSError.Error", "bad")]
        with self.assertLogs("cinnamon_clipboard.core.backend_bridge", "WARNING"):
            self.run_paste([self.KITTY])
        self.assertEqual(self.sent_keys(), [("SendKeys", "<Ctrl><Shift>v", "7"), ("SendKeys", "<Ctrl>v", "7")])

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

    def process(self, text=None, **change):
        if text is not None:
            self.client.formats = {"text/plain": text.encode()}
        self.client.emit(**change)
        self.manager._process_clipboard_content()
        self.finish_reads()

    def finish_reads(self):
        """Wait for the background read, then run what it left for the main loop."""
        thread = self.manager._read_thread
        if thread is not None:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        context = GLib.MainContext.default()
        while context.pending():
            context.iteration(False)

    def use_settings(self, **changes):
        values = {**SettingsManager.DEFAULTS, "history_mode": "temporary", "max_history": 100, **changes}
        self.manager.settings = SimpleNamespace(get=values.get)

    def text_reads(self):
        return [c for c in self.client.calls if c[:2] == ("ReadToFile", "text/plain")]

    def texts(self):
        return [item["data"] for item in self.manager.history]

    def test_own_copies_are_not_recorded_and_leave_no_flag_behind(self):
        self.process(text="first")
        self.manager.copy_item_to_system(self.manager.history[0])
        self.process(text="first", own=True)
        # A copy whose signal never came must not swallow the next real copy.
        self.manager.is_self_copying = True
        self.process(text="second")
        self.assertEqual(self.texts(), ["second", "first"])
        self.assertEqual(len(self.text_reads()), 2)  # not the own copy

    def test_password_manager_copy_is_never_read(self):
        self.client.formats = {"text/plain": b"pw", "x-kde-passwordManagerHint": b"secret"}
        self.process()
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.text_reads(), [])

    def test_copy_from_an_ignored_app_is_never_read(self):
        self.use_settings(ignored_apps=["keepassxc"])
        # The focus moved on before the app looked: the signal names the source.
        self.client.focused = ["Gedit", "gedit", "wayland", "org.gnome.gedit", "t", "3"]
        self.process(text="pw", source=["KeePassXC", "keepassxc", "wayland", "org.keepassxc.KeePassXC", "t", "7"])
        self.assertEqual(self.texts(), [])
        self.assertEqual(self.text_reads(), [])

    def test_reads_run_outside_the_main_thread(self):
        threads = []
        read = self.client.read_to_file

        def recording_read(*args, **kwargs):
            threads.append(threading.current_thread())
            return read(*args, **kwargs)
        self.client.read_to_file = recording_read
        self.process(text="hello")
        self.assertEqual(self.texts(), ["hello"])
        self.assertTrue(threads)
        self.assertNotIn(threading.main_thread(), threads)

    def test_main_loop_is_free_while_a_read_waits(self):
        started, release = threading.Event(), threading.Event()
        read = self.client.read_to_file

        def slow_read(*args, **kwargs):
            started.set()
            release.wait(5)
            return read(*args, **kwargs)
        self.client.read_to_file = slow_read
        self.client.formats = {"text/plain": b"slow"}
        self.client.emit()
        self.manager._process_clipboard_content()  # returns before the read is done
        self.assertTrue(started.wait(5))
        self.assertEqual(self.texts(), [])
        release.set()
        self.finish_reads()
        self.assertEqual(self.texts(), ["slow"])

    def test_result_of_an_older_change_is_dropped(self):
        started, release = threading.Event(), threading.Event()
        read = self.client.read_to_file

        def slow_read(*args, **kwargs):
            started.set()
            release.wait(5)
            return read(*args, **kwargs)
        self.client.read_to_file = slow_read
        self.client.formats = {"text/plain": b"old"}
        self.client.emit(serial=1)
        self.manager._process_clipboard_content()
        self.assertTrue(started.wait(5))
        old_thread = self.manager._read_thread
        self.client.read_to_file = read
        self.process(text="new", serial=2)
        release.set()
        old_thread.join(5)
        self.finish_reads()
        self.assertEqual(self.texts(), ["new"])

    def test_a_run_reads_the_change_it_checked(self):
        """A change that arrives during a read does not move that read to the new content."""
        started, release = threading.Event(), threading.Event()
        read = self.client.read_to_file

        def slow_read(*args, **kwargs):
            started.set()
            release.wait(5)
            return read(*args, **kwargs)
        self.client.read_to_file = slow_read
        self.client.formats = {"text/plain": b"x", "text/plain;charset=utf-8": b"x"}
        self.client.emit(mimes=["text/plain"], serial=1)
        self.manager._process_clipboard_content()
        self.assertTrue(started.wait(5))
        self.client.emit(mimes=["text/plain;charset=utf-8"], serial=2)  # newer, not yet processed
        release.set()
        self.manager._read_thread.join(5)
        self.assertEqual(self.client.serials, [1])
        self.assertEqual([c[1] for c in self.client.calls if c[0] == "ReadToFile"], ["text/plain"])

    def test_pausing_during_a_read_records_nothing(self):
        started, release = threading.Event(), threading.Event()
        read = self.client.read_to_file

        def slow_read(*args, **kwargs):
            started.set()
            release.wait(5)
            return read(*args, **kwargs)
        self.client.read_to_file = slow_read
        self.client.formats = {"text/plain": b"later"}
        self.client.emit()
        self.manager._process_clipboard_content()
        self.assertTrue(started.wait(5))
        self.use_settings(enable_history=False)
        release.set()
        self.finish_reads()
        self.assertEqual(self.texts(), [])

    def test_a_failing_read_does_not_stop_recording(self):
        def broken_read(*_args, **_kwargs):
            raise RuntimeError("boom")
        read = self.client.read_to_file
        self.client.read_to_file = broken_read
        with self.assertLogs("cinnamon_clipboard.core.clipboard", "ERROR"):
            self.process(text="lost")
        self.client.read_to_file = read
        self.process(text="kept", serial=2)
        self.assertEqual(self.texts(), ["kept"])

    def test_huge_image_is_reported_once(self):
        self.client.formats = {"image/png": png_bytes(40, 30)}
        self.use_settings(max_image_pixels=1000)
        self.process()
        self.process()
        self.assertEqual(self.manager.history, [])
        self.assertEqual(self.notifications, ["Cinnamon Clipboard"])
        self.assertIn("too large", self.messages[0])

    def test_file_list_too_long_is_reported(self):
        uris = URIS.format(dir=str(self.dir).lstrip("/"))
        self.client.formats = {"text/uri-list": uris.encode()}
        with patch.object(backend_bridge, "MAX_FILE_LIST_BYTES", 10):
            self.process()
        self.assertEqual(self.manager.history, [])
        self.assertIn("Too many files", self.messages[0])

    def test_paused_history_reads_nothing(self):
        self.use_settings(enable_history=False)
        self.process(text="x")
        self.assertEqual(self.client.calls, [])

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
