"""The two halves split out of ClipboardManager: HistoryStore and X11Backend."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cinnamon_clipboard.core.backend_x11 import X11Backend
from cinnamon_clipboard.core.history import (
    HistoryStore,
    format_files_preview,
    text_preview,
)
from cinnamon_clipboard.core.settings import SettingsManager


def make_store(**settings):
    values = {**SettingsManager.DEFAULTS, "history_mode": "temporary", **settings}
    store = HistoryStore(SimpleNamespace(get=values.get))  # not opened: in memory only
    store.notify_changed = lambda: None
    return store


class TestHistoryStore(unittest.TestCase):
    def test_new_items_go_after_pinned_ones(self):
        store = make_store()
        store.add_text("first")
        store.toggle_pin(store.history[0]["id"])
        store.add_text("second")

        self.assertEqual([item["data"] for item in store.history], ["first", "second"])
        self.assertTrue(store.history[0]["pinned"])

    def test_oldest_unpinned_item_is_dropped_over_the_limit(self):
        store = make_store(max_history=2)
        store.add_text("pinned")
        store.toggle_pin(store.history[0]["id"])
        for text in ("a", "b", "c"):
            store.add_text(text)

        self.assertEqual([item["data"] for item in store.history], ["pinned", "c", "b"])

    def test_temporary_ids_are_negative_and_unique(self):
        store = make_store()
        store.add_text("a")
        store.add_text("b")
        self.assertEqual(sorted(item["id"] for item in store.history), [-2, -1])

    def test_clear_keeps_pinned_items(self):
        store = make_store()
        store.add_text("keep")
        store.toggle_pin(store.history[0]["id"])
        store.add_text("drop")

        store.clear()

        self.assertEqual([item["data"] for item in store.history], ["keep"])

    def test_constructor_touches_no_files(self):
        with tempfile.TemporaryDirectory() as home, \
                patch.object(Path, "home", return_value=Path(home)):
            values = {**SettingsManager.DEFAULTS, "history_mode": "persistent"}
            store = HistoryStore(SimpleNamespace(get=values.get))
            self.assertIsNone(store.db)
            self.assertEqual(list(Path(home).iterdir()), [])

    def test_previews(self):
        self.assertEqual(text_preview("a\nb"), "a b")
        self.assertEqual(text_preview("x" * 61), "x" * 60 + "...")
        self.assertEqual(format_files_preview(["/tmp/one%20two.txt"]), "File: one two.txt")
        self.assertEqual(format_files_preview(["/a/x", "/a/y", "/a/z"]), "x and 2 more file(s)")


class FakeSelectionData:
    def __init__(self, data):
        self.data = data

    def get_data(self):
        return self.data


class FakeClipboard:
    """GTK clipboard offering some targets with fixed contents."""

    def __init__(self, contents):
        self.contents = contents

    def wait_for_targets(self):
        return True, [SimpleNamespace(name=lambda n=name: n) for name in self.contents]

    def wait_for_contents(self, atom):
        data = self.contents.get(atom.name())
        return FakeSelectionData(data) if data is not None else None


class TestX11BackendFiles(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.file = Path(self.temp_dir.name) / "a file.txt"
        self.file.write_text("x")
        self.uri = "file://" + str(self.file).replace(" ", "%20")

    def backend(self, contents):
        return X11Backend(clipboard=FakeClipboard(contents), file_clipboard=SimpleNamespace(display=None))

    def test_text_is_not_a_file_list(self):
        self.assertFalse(self.backend({"UTF8_STRING": b"hello"}).offers_files())

    def test_gnome_copied_files_are_read(self):
        backend = self.backend({"x-special/gnome-copied-files": f"copy\n{self.uri}".encode()})
        self.assertTrue(backend.offers_files())
        self.assertEqual(backend.read_files(), [str(self.file)])

    def test_uri_list_with_comments_and_missing_files(self):
        data = f"# comment\r\n{self.uri}\r\nfile:///nonexistent/x\r\n".encode()
        backend = self.backend({"text/uri-list": data})
        self.assertEqual(backend.read_files(), [str(self.file)])

    def test_only_missing_files_gives_none(self):
        backend = self.backend({"text/uri-list": b"file:///nonexistent/x\n"})
        self.assertIsNone(backend.read_files())


if __name__ == "__main__":
    unittest.main()
