"""Very large clipboard texts and images are not recorded, and long texts are shown cut short."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import json
import locale
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cinnamon_clipboard.core.settings import SettingsManager
from cinnamon_clipboard.ui.text_display import EXPANDED_TEXT_MAX_CHARS, expanded_text
from tests.test_image_duplicate_capture import FakePixbuf, make_manager


class TestTextSizeLimit(unittest.TestCase):
    def test_text_over_the_limit_is_skipped_with_one_notification(self):
        manager = make_manager(max_text_length=100)
        manager.clipboard.text = "x" * 101

        manager._process_clipboard_content()
        manager._process_clipboard_content()

        self.assertEqual(manager.history, [])
        self.assertEqual(manager.change_count, 0)
        self.assertEqual(len(manager.notifications), 1)
        self.assertIn("too large", manager.notifications[0])

    def test_text_at_the_limit_is_recorded(self):
        manager = make_manager(max_text_length=100)
        manager.clipboard.text = "x" * 100

        manager._process_clipboard_content()

        self.assertEqual(len(manager.history), 1)
        self.assertEqual(manager.notifications, [])

    def test_too_large_text_does_not_keep_a_copy_in_the_signature(self):
        manager = make_manager(max_text_length=100)
        manager.clipboard.text = "x" * 10_000

        manager._process_clipboard_content()

        self.assertLess(len(repr(manager._last_content_signature)), 200)

    def test_text_copied_again_after_a_skipped_one_is_recorded(self):
        manager = make_manager(max_text_length=100)
        manager.clipboard.text = "small"
        manager._process_clipboard_content()
        manager.clipboard.text = "x" * 101
        manager._process_clipboard_content()
        manager.clipboard.text = "small"
        manager._process_clipboard_content()

        self.assertEqual([item["data"] for item in manager.history], ["small", "small"])


class TestImageSizeLimit(unittest.TestCase):
    def test_image_over_the_limit_is_skipped_without_reading_pixels(self):
        manager = make_manager(max_image_pixels=100)
        pixbuf = FakePixbuf(b"unused", width=11, height=10)
        pixbuf.get_pixels = lambda: self.fail("pixels of a too large image were read")
        manager.clipboard.pixbuf = pixbuf
        manager.clipboard.text = "text form"

        manager._process_clipboard_content()
        manager._process_clipboard_content()

        # Neither the image nor its text form is recorded.
        self.assertEqual(manager.history, [])
        self.assertEqual(len(manager.notifications), 1)

    def test_image_at_the_limit_is_recorded(self):
        manager = make_manager(max_image_pixels=100)
        manager.clipboard.pixbuf = FakePixbuf(b"pixels", width=10, height=10)

        manager._process_clipboard_content()

        self.assertEqual([item["type"] for item in manager.history], ["image"])


class TestSizeLimitSettings(unittest.TestCase):
    def load_settings(self, data):
        with tempfile.TemporaryDirectory() as home:
            config_dir = Path(home) / ".config" / "cinnamon-clipboard"
            config_dir.mkdir(parents=True)
            (config_dir / "config.json").write_text(json.dumps(data), encoding="utf-8")
            with patch("pathlib.Path.home", return_value=Path(home)):
                return SettingsManager()

    def test_custom_limits_are_loaded(self):
        settings = self.load_settings({"max_text_length": 5000, "max_image_pixels": 1000})

        self.assertEqual(settings.get("max_text_length"), 5000)
        self.assertEqual(settings.get("max_image_pixels"), 1000)

    def test_invalid_limits_fall_back_to_defaults_without_a_reset(self):
        settings = self.load_settings(
            {"max_text_length": 0, "max_image_pixels": True, "max_history": 25}
        )

        self.assertEqual(
            settings.get("max_text_length"), SettingsManager.DEFAULTS["max_text_length"]
        )
        self.assertEqual(
            settings.get("max_image_pixels"), SettingsManager.DEFAULTS["max_image_pixels"]
        )
        self.assertEqual(settings.get("max_history"), 25)
        self.assertFalse(settings.config_was_reset)


class TestExpandedText(unittest.TestCase):
    def test_short_text_is_unchanged(self):
        text = "a" * EXPANDED_TEXT_MAX_CHARS
        self.assertEqual(expanded_text(text), text)

    def test_long_text_is_cut_and_says_how_much_is_hidden(self):
        shown = expanded_text("a" * (EXPANDED_TEXT_MAX_CHARS + 1234))

        self.assertTrue(shown.startswith("a" * EXPANDED_TEXT_MAX_CHARS))
        self.assertLess(len(shown), EXPANDED_TEXT_MAX_CHARS + 100)
        self.assertIn("1234 more characters not shown", shown)

    def test_hidden_count_uses_the_locale_digit_grouping(self):
        try:
            previous = locale.setlocale(locale.LC_NUMERIC)
            locale.setlocale(locale.LC_NUMERIC, "en_US.UTF-8")
        except locale.Error:
            self.skipTest("en_US.UTF-8 locale is not installed")
        try:
            shown = expanded_text("a" * (EXPANDED_TEXT_MAX_CHARS + 1234))
        finally:
            locale.setlocale(locale.LC_NUMERIC, previous)

        self.assertIn("1,234 more characters not shown", shown)


if __name__ == "__main__":
    unittest.main()
