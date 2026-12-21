"""The main window's rows and search, with long texts and file lists."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import unittest

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from cinnamon_clipboard.ui.main_window import MainWindow
from tests.test_main_window_pause import FakeClipboardManager


def labels(widget):
    if isinstance(widget, Gtk.Label):
        return [widget.get_text()]
    if isinstance(widget, Gtk.Container):
        return [text for child in widget.get_children() for text in labels(child)]
    return []


class TestMainWindowRows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        initialized, _ = Gtk.init_check(None)
        if not initialized:
            raise unittest.SkipTest("GTK display unavailable.")

    def make_window(self, history):
        manager = FakeClipboardManager()
        manager.history = history
        window = MainWindow(manager)
        window.show_all()
        self.addCleanup(window.destroy)
        return window

    def row_texts(self, window):
        return [labels(row) for row in window.list_box.get_children()]

    def test_long_text_shows_three_wrapped_lines(self):
        window = self.make_window([
            {"id": 1, "type": "text", "data": "  " + "x" * 1_000_000, "preview": "", "pinned": False},
            {"id": 2, "type": "text", "data": "short", "preview": "short", "pinned": False},
        ])
        window.refresh_list()

        long_row, short_row = self.row_texts(window)
        self.assertEqual(long_row[0], "\n".join(["x" * 70] * 3) + "...")
        self.assertEqual(short_row[0], "short")

    def test_search_ignores_case_and_finds_file_paths(self):
        window = self.make_window([
            {"id": 1, "type": "text", "data": "Hello World", "preview": "Hello World", "pinned": False},
            {"id": 2, "type": "files", "data": ["/home/me/Report.pdf"], "preview": "Report.pdf", "pinned": False},
        ])
        window.search_entry.set_text("WORLD")
        window.refresh_list()
        self.assertEqual(self.row_texts(window)[0][0], "Hello World")
        self.assertEqual(len(window.list_box.get_children()), 1)

        window.search_entry.set_text("/home/me")
        window.refresh_list()
        self.assertIn("Report.pdf", self.row_texts(window)[0])
        self.assertEqual(len(window.list_box.get_children()), 1)


if __name__ == "__main__":
    unittest.main()
