"""Regression tests: one image copy must be recorded once, even with repeated notifications.

Based on the test case reported by Pablo (Vaider13).
"""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import unittest
from collections import Counter

from cinnamon_clipboard.core.clipboard import ClipboardManager
from cinnamon_clipboard.core.settings import SettingsManager


class FakeSettings:
    def __init__(self, **overrides):
        self.values = {**SettingsManager.DEFAULTS, "max_history": 1000, **overrides}

    def get(self, key):
        return self.values.get(key)


class FakePixbuf:
    def __init__(self, pixels, width=2, height=2):
        self.pixels = pixels
        self.width = width
        self.height = height

    def get_width(self):
        return self.width

    def get_height(self):
        return self.height

    def get_pixels(self):
        return self.pixels


class FakeClipboard:
    """A clipboard that can offer an image, a text form, or both."""

    def __init__(self):
        self.pixbuf = None
        self.text = None

    def wait_for_targets(self):
        return False, []

    def wait_for_image(self):
        return self.pixbuf

    def wait_for_text(self):
        return self.text


def make_manager(**settings):
    """Build a ClipboardManager in temporary mode without GTK, X11 or disk access."""
    manager = ClipboardManager.__new__(ClipboardManager)
    manager.settings = FakeSettings(**settings)
    manager.clipboard = FakeClipboard()
    manager.history_mode = "temporary"
    manager.db = None
    manager.history = []
    manager.max_history = 1000
    manager._next_temp_id = -1
    manager._last_content_signature = None
    manager.change_count = 0
    manager.is_self_copying = False
    manager.notifications = []
    manager._image_save_threads = []
    manager._is_clipboard_secret = lambda: False
    manager._is_from_ignored_app = lambda: False
    manager._scale_pixbuf = lambda pixbuf, target_size=140: pixbuf
    manager._notify_history_changed = lambda: None
    manager._show_notification = lambda title, message: manager.notifications.append(message)
    return manager


class TestImageDuplicateCapture(unittest.TestCase):
    def test_repeated_notifications_for_image_with_text_form_record_it_once(self):
        manager = make_manager()
        manager.clipboard.pixbuf = FakePixbuf(b"same-image-data")
        manager.clipboard.text = "image clipboard representation"

        for _ in range(3):
            manager._process_clipboard_content()

        self.assertEqual([item["type"] for item in manager.history], ["image"])
        self.assertEqual(manager.change_count, 1)

    def test_many_images_with_repeated_notifications_are_not_duplicated(self):
        manager = make_manager()
        image_count = 500

        for index in range(image_count):
            manager.clipboard.pixbuf = FakePixbuf(index.to_bytes(4, "big"))
            manager.clipboard.text = f"text form of image {index}"
            # A clipboard owner may report the same copied image more than once.
            manager._process_clipboard_content()
            manager._process_clipboard_content()

        occurrences = Counter(item["data"] for item in manager.history)
        self.assertEqual(len(manager.history), image_count)
        self.assertEqual(manager.change_count, image_count)
        self.assertEqual(max(occurrences.values()), 1)
        self.assertTrue(all(item["type"] == "image" for item in manager.history))

    def test_text_is_still_recorded_when_image_saving_is_off(self):
        manager = make_manager(save_images=False)
        manager.clipboard.pixbuf = FakePixbuf(b"image")
        manager.clipboard.text = "caption"

        manager._process_clipboard_content()

        self.assertEqual([item["type"] for item in manager.history], ["text"])

    def test_copying_back_an_earlier_text_after_an_image_records_it(self):
        manager = make_manager()
        manager.clipboard.text = "hello"
        manager._process_clipboard_content()

        manager.clipboard.pixbuf = FakePixbuf(b"image")
        manager._process_clipboard_content()

        manager.clipboard.pixbuf = None
        manager._process_clipboard_content()

        self.assertEqual(
            [item["type"] for item in manager.history],
            ["text", "image", "text"],
        )


if __name__ == "__main__":
    unittest.main()
