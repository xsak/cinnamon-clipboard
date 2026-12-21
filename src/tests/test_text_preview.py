"""Previews and search look only at what they need of a long text."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import time
import unittest

from cinnamon_clipboard.ui.text_display import (
    EXPANDED_TEXT_MAX_CHARS,
    expanded_text,
    item_matches,
    text_preview,
)

MILLION = 1_000_000


class TestTextPreview(unittest.TestCase):
    def test_short_text_is_shown_whole(self):
        self.assertEqual(text_preview("  one\ntwo\n\n", 3, 500), ("one\ntwo", False))

    def test_more_lines_are_left_out(self):
        self.assertEqual(text_preview("a\nb\nc\nd", 3, 500), ("a\nb\nc", True))

    def test_trailing_blank_lines_are_not_more(self):
        self.assertEqual(text_preview("a\nb\nc\n \n\t", 3, 500), ("a\nb\nc", False))

    def test_every_kind_of_line_break_counts(self):
        self.assertEqual(text_preview("a\r\nb\rc\u2028d", 4, 500), ("a\nb\nc\nd", False))

    def test_windows_line_breaks_anywhere(self):
        for length in range(498, 506):
            preview, _left_out = text_preview("x" * length + "\r\nnext", 3, 500)
            self.assertEqual(preview.split("\n")[1:], ["next"], length)
            preview, _left_out = text_preview("x" * length + "\r\nnext", 3, 70, wrap=True)
            self.assertEqual(len(preview.split("\n")), 3, length)

    def test_long_line_is_cut(self):
        self.assertEqual(text_preview("x" * 600, 3, 500), ("x" * 500, True))

    def test_long_lines_are_wrapped_into_lines(self):
        preview, left_out = text_preview("x" * 100 + "\ny", 3, 70, wrap=True)
        self.assertEqual(preview.split("\n"), ["x" * 70, "x" * 30, "y"])
        self.assertFalse(left_out)

        preview, left_out = text_preview("x" * 250, 3, 70, wrap=True)
        self.assertEqual(preview.split("\n"), ["x" * 70] * 3)
        self.assertTrue(left_out)

    def test_empty_text(self):
        self.assertEqual(text_preview("", 3, 500), ("", False))
        self.assertEqual(text_preview(" \n ", 3, 500), ("", False))

    def test_a_million_characters_cost_about_nothing(self):
        # The main window used to make 14,286 pieces of a 1,000,000-character line.
        texts = ["x" * MILLION, "line\n" * (MILLION // 5), " " * MILLION + "x"]
        start = time.perf_counter()
        for _ in range(10):
            for text in texts:
                text_preview(text, 3, 70, wrap=True)
                text_preview(text, 3, 500)
        self.assertLess(time.perf_counter() - start, 0.5)


class TestExpandedTextIsStripped(unittest.TestCase):
    def test_surrounding_space_is_not_shown_or_counted(self):
        self.assertEqual(expanded_text("\n  hello  \n"), "hello")
        shown = expanded_text("  " + "a" * (EXPANDED_TEXT_MAX_CHARS + 10) + "   ")
        self.assertTrue(shown.startswith("a"))
        self.assertIn("10 more characters not shown", shown)


class TestItemMatches(unittest.TestCase):
    def test_text_ignores_case(self):
        item = {"type": "text", "data": "Hello World", "preview": "Hello World"}
        self.assertTrue(item_matches(item, "WORLD"))
        self.assertFalse(item_matches(item, "planet"))

    def test_empty_query_matches_everything(self):
        self.assertTrue(item_matches({"data": "x"}, ""))

    def test_special_characters_are_plain_text(self):
        self.assertTrue(item_matches({"data": "a+b (c)"}, "+B (C"))
        self.assertFalse(item_matches({"data": "ab"}, "a.b"))

    def test_file_paths_and_previews_are_searched(self):
        item = {"type": "files", "data": ["/home/me/Report.pdf", "/tmp/x"], "preview": "Report.pdf and 1 more"}
        self.assertTrue(item_matches(item, "/tmp"))
        self.assertTrue(item_matches(item, "1 MORE"))
        self.assertFalse(item_matches(item, "['"))  # not the list's repr

    def test_image_without_a_file_matches_its_preview_only(self):
        item = {"type": "image", "data": None, "preview": "Image (2×2 px)"}
        self.assertTrue(item_matches(item, "image"))
        self.assertFalse(item_matches(item, "none"))

    def test_search_in_a_million_characters_makes_no_copies(self):
        item = {"data": "x" * MILLION + "Needle", "preview": ""}
        start = time.perf_counter()
        for _ in range(20):
            self.assertTrue(item_matches(item, "needle"))
        self.assertLess(time.perf_counter() - start, 0.5)


if __name__ == "__main__":
    unittest.main()
