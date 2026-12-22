"""Clipboard images are written to disk in the background in persistent mode."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cinnamon_clipboard.core import history
from cinnamon_clipboard.core.history import UNFINISHED_IMAGE_PREFIX
from tests.test_image_duplicate_capture import FakePixbuf, make_manager


class SavablePixbuf(FakePixbuf):
    def __init__(self, pixels, fail=False):
        super().__init__(pixels)
        self.fail = fail

    def savev(self, path, image_type, keys, values):
        if self.fail:
            raise OSError("disk full")
        Path(path).write_bytes(b"PNG:" + self.pixels)


class TestImageBackgroundSave(unittest.TestCase):
    def setUp(self):
        self.media_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.media_dir)
        self.manager = make_manager()
        self.store = self.manager.store
        self.store.history_mode = "persistent"
        self.store.data_media_dir = self.media_dir
        # Background saves are started by hand in these tests.
        self.started = []
        self.store._start_image_save = lambda pixbuf, path: self.started.append((pixbuf, path))
        idle = patch.object(history.GLib, "idle_add", side_effect=lambda fn, *args: fn(*args))
        idle.start()
        self.addCleanup(idle.stop)

    def copy_image(self, pixbuf):
        self.manager.backend.pixbuf = pixbuf
        self.manager._process_clipboard_content()

    def finish_saves(self):
        started, self.started = self.started, []
        for pixbuf, path in started:
            self.store._save_image_worker(pixbuf, path)

    def test_item_is_recorded_before_the_file_is_written(self):
        self.copy_image(SavablePixbuf(b"one"))

        item = self.manager.history[0]
        self.assertEqual(len(self.started), 1)
        self.assertFalse(os.path.exists(item["data_path"]))
        # Until the file exists, copying the item uses the image in memory.
        self.assertIsNotNone(item["pixbuf_original"])

        self.finish_saves()

        self.assertEqual(Path(item["data_path"]).read_bytes(), b"PNG:one")
        self.assertEqual(os.stat(item["data_path"]).st_mode & 0o777, 0o600)
        self.assertNotIn("pixbuf_original", item)
        self.assertEqual(self.store._pending_image_saves, set())

    def test_no_temporary_file_is_left_behind(self):
        self.copy_image(SavablePixbuf(b"one"))
        self.finish_saves()

        names = [p.name for p in self.media_dir.iterdir()]
        self.assertEqual(len(names), 1)
        self.assertFalse(names[0].startswith(UNFINISHED_IMAGE_PREFIX))

    def test_image_deleted_while_being_written_leaves_no_file(self):
        self.copy_image(SavablePixbuf(b"one"))
        self.manager.remove_item(self.manager.history[0]["id"])

        self.finish_saves()

        self.assertEqual(list(self.media_dir.iterdir()), [])

    def test_same_image_copied_again_while_being_written_is_saved_once(self):
        self.copy_image(SavablePixbuf(b"one"))
        self.manager.backend.pixbuf = None
        self.manager.backend.text = "something else"
        self.manager._process_clipboard_content()
        self.manager.backend.text = None
        self.copy_image(SavablePixbuf(b"one"))

        self.assertEqual(len(self.started), 1)
        self.finish_saves()

        images = [item for item in self.manager.history if item["type"] == "image"]
        self.assertEqual(len(images), 2)
        self.assertTrue(all("pixbuf_original" not in item for item in images))
        self.assertTrue(os.path.exists(images[0]["data_path"]))

    def test_image_already_on_disk_is_not_written_again(self):
        self.copy_image(SavablePixbuf(b"one"))
        self.finish_saves()
        self.manager.backend.pixbuf = None
        self.manager.backend.text = "something else"
        self.manager._process_clipboard_content()
        self.manager.backend.text = None

        self.copy_image(SavablePixbuf(b"one"))

        self.assertEqual(self.started, [])
        self.assertNotIn("pixbuf_original", self.manager.history[0])

    def test_failed_save_removes_the_item_and_notifies(self):
        self.copy_image(SavablePixbuf(b"one", fail=True))

        with self.assertLogs("cinnamon_clipboard.core.history", "ERROR"):
            self.finish_saves()

        self.assertEqual(self.manager.history, [])
        self.assertEqual(self.manager.notifications, ["The image could not be saved."])
        self.assertEqual(list(self.media_dir.iterdir()), [])

    def test_thread_that_cannot_start_removes_the_item_and_is_not_waited_for(self):
        del self.store._start_image_save  # the real one
        later = []
        with patch.object(history.GLib, "idle_add", side_effect=lambda fn, *args: later.append((fn, args))), \
                patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            self.copy_image(SavablePixbuf(b"one"))
        self.assertEqual(len(self.manager.history), 1)
        self.assertTrue(self.manager.wait_for_image_saves(timeout=0.05))  # nothing to join
        with self.assertLogs("cinnamon_clipboard.core.history", "ERROR"):
            for fn, args in later:
                fn(*args)
        self.assertEqual(self.manager.history, [])
        self.assertEqual(self.manager.notifications, ["The image could not be saved."])
        self.assertEqual(self.store._pending_image_saves, set())

    def test_failure_to_create_the_temporary_file_removes_the_item_and_notifies(self):
        self.copy_image(SavablePixbuf(b"one"))

        with patch.object(history.tempfile, "mkstemp", side_effect=OSError("disk full")), \
                self.assertLogs("cinnamon_clipboard.core.history", "ERROR"):
            self.finish_saves()

        self.assertEqual(self.manager.history, [])
        self.assertEqual(self.store._pending_image_saves, set())
        self.assertEqual(self.manager.notifications, ["The image could not be saved."])
        self.assertEqual(list(self.media_dir.iterdir()), [])

    def test_restart_waits_for_images_being_written(self):
        release = threading.Event()

        class SlowPixbuf(SavablePixbuf):
            def savev(self, *args):
                release.wait(5)
                super().savev(*args)

        del self.store._start_image_save  # use the real background thread
        self.copy_image(SlowPixbuf(b"one"))
        path = self.manager.history[0]["data_path"]

        self.assertFalse(self.manager.wait_for_image_saves(timeout=0.05))
        release.set()
        self.assertTrue(self.manager.wait_for_image_saves())
        self.assertEqual(Path(path).read_bytes(), b"PNG:one")

    def test_unfinished_files_from_a_crash_are_removed(self):
        leftover = self.media_dir / (UNFINISHED_IMAGE_PREFIX + "abc.png")
        leftover.write_bytes(b"partial")
        kept = self.media_dir / "10x10_hash.png"
        kept.write_bytes(b"png")

        self.store._remove_unfinished_image_saves()

        self.assertEqual(list(self.media_dir.iterdir()), [kept])



class TestLoadHistoryWithMissingImages(unittest.TestCase):
    def test_image_entry_without_its_file_is_dropped(self):
        store = make_manager().store
        deleted = []
        store.db = SimpleNamespace(
            load_history=lambda limit: [
                {"id": 1, "type": "image", "data": "", "data_path": "/nonexistent/x.png"},
                {"id": 2, "type": "text", "data": "kept", "preview": "kept"},
            ],
            delete_item=deleted.append,
        )

        with self.assertLogs("cinnamon_clipboard.core.history", "WARNING"):
            items = store._load_history_from_db()

        self.assertEqual([item["id"] for item in items], [2])
        self.assertEqual(deleted, [1])

    def _store_with_db(self, tmp):
        from cinnamon_clipboard.core.database import HistoryDatabase

        store = make_manager().store
        store.db = HistoryDatabase(db_path=os.path.join(tmp, "history.db"))
        store.max_history = 3
        return store

    def test_older_items_fill_the_places_of_dropped_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store_with_db(tmp)
            for i in range(5):
                store.db.add_item("text", f"text {i}", f"text {i}")
            # The two newest entries are images whose files were never written.
            store.db.add_item("image", "", "", data_path=os.path.join(tmp, "a.png"))
            store.db.add_item("image", "", "", data_path=os.path.join(tmp, "b.png"))
            store.db.add_item("text", "pinned", "pinned")
            store.db.toggle_pin(store.db.load_history(limit=1)[0]["id"], True)

            with self.assertLogs("cinnamon_clipboard.core.history", "WARNING"):
                items = store._load_history_from_db()

            self.assertEqual([item["data"] for item in items], ["pinned", "text 4", "text 3", "text 2"])
            self.assertEqual(len(store.db.load_history(limit=100)), 6)

    def test_an_entry_that_cannot_be_deleted_is_still_left_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store_with_db(tmp)
            for i in range(4):
                store.db.add_item("text", f"text {i}", f"text {i}")
            store.db.add_item("image", "", "", data_path=os.path.join(tmp, "a.png"))

            def fail(item_id):
                raise OSError("database is locked")

            store.db.delete_item = fail
            with self.assertLogs("cinnamon_clipboard.core.history", "WARNING"):
                items = store._load_history_from_db()

            self.assertEqual([item["data"] for item in items], ["text 3", "text 2", "text 1"])

if __name__ == "__main__":
    unittest.main()
