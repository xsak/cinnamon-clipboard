"""The clipboard history: its items, their SQLite storage and the image files."""

import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import gi

gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GLib", "2.0")

from gi.repository import GdkPixbuf, GLib

from ..i18n import _
from .database import (
    PRIVATE_FILE_MODE,
    HistoryDatabase,
    ensure_private_dir,
    restrict_private_files,
)

logger = logging.getLogger(__name__)

# Images are written to a temporary file with this prefix in the media
# directory, then renamed; a file left behind by a crash is removed at startup.
UNFINISHED_IMAGE_PREFIX = ".saving-"

THUMBNAIL_SIZE = 140


def data_dir():
    return Path.home() / ".local" / "share" / "cinnamon-clipboard"


def scale_pixbuf(pixbuf, target_size=THUMBNAIL_SIZE):
    """Scale an image proportionally so its longer side is target_size pixels."""
    w = pixbuf.get_width()
    h = pixbuf.get_height()

    if w > h:
        new_w = target_size
        new_h = max(1, int(h * (target_size / w)))
    else:
        new_h = target_size
        new_w = max(1, int(w * (target_size / h)))

    return pixbuf.scale_simple(new_w, new_h, GdkPixbuf.InterpType.BILINEAR)


def text_preview(text):
    return text[:60].replace("\n", " ") + ("..." if len(text) > 60 else "")


def format_files_preview(file_paths):
    """The preview text for copied files."""
    count = len(file_paths)
    if count == 1:
        name = unquote(os.path.basename(file_paths[0]))
        return _("File: %(name)s") % {"name": name}
    first_name = unquote(os.path.basename(file_paths[0]))
    return _("%(name)s and %(count)d more file(s)") % {
        "name": first_name,
        "count": count - 1,
    }


class HistoryStore:
    """The history items, pinned ones first, kept in SQLite in persistent mode.

    The constructor touches no files: open() prepares the storage for the history
    mode and loads the saved history. Without open() the store keeps its items in
    memory only.
    """

    def __init__(self, settings):
        self.settings = settings
        self.history_mode = settings.get("history_mode") or "persistent"
        self.max_history = settings.get("max_history")
        # notify(title, message) shows a desktop notification; set by ClipboardManager.
        self.notify = lambda title, message: None

        self.history = []
        self.db = None
        self.data_media_dir = None

        # Temporary item IDs are negative to avoid collisions with SQLite IDs.
        self._next_temp_id = -1

        self._listeners = []

        # Image files being written in the background.
        self._pending_image_saves = set()
        self._image_save_threads = []

    # ---- storage ------------------------------------------------------------

    def open(self):
        """Prepare the storage for the history mode and load the saved history."""
        if self.history_mode == "persistent":
            self.data_media_dir = data_dir() / "media"
            ensure_private_dir(self.data_media_dir.parent)
            ensure_private_dir(self.data_media_dir)
            # Images saved by older versions may still be group/world readable.
            restrict_private_files(self.data_media_dir)
            self._remove_unfinished_image_saves()
            self.db = HistoryDatabase()
            self.history = self._load_history_from_db()
        else:
            try:
                self.clean_persistent_storage()
            except OSError as error:
                logger.exception("Failed to clean persistent history in temporary mode")
                raise RuntimeError(
                    "Cannot start temporary mode because persistent "
                    "history files could not be removed."
                ) from error
            self.history = []

    @staticmethod
    def clean_persistent_storage():
        """Remove persistent history files before starting in temporary mode."""
        directory = data_dir()
        db_path = directory / "history.db"
        media_dir = directory / "media"

        # Validate the application data directory.
        if directory.is_symlink():
            raise OSError(f"Refusing to use unexpected symbolic link: {directory}")

        if directory.exists() and not directory.is_dir():
            raise OSError(f"Expected a data directory, found another file: {directory}")

        db_files = (
            db_path,
            Path(str(db_path) + "-wal"),
            Path(str(db_path) + "-shm"),
            Path(str(db_path) + "-journal"),
        )

        # Validate database files before deleting anything.
        for path in db_files:
            if path.is_symlink():
                raise OSError(f"Refusing to delete unexpected symbolic link: {path}")

        # Validate the image directory before deleting anything.
        if media_dir.is_symlink():
            raise OSError(f"Refusing to delete unexpected symbolic link: {media_dir}")

        if media_dir.exists() and not media_dir.is_dir():
            raise OSError(f"Expected an image directory, found another file: {media_dir}")

        # Delete SQLite database files and possible journal sidecars.
        for path in db_files:
            if path.exists():
                path.unlink()

        # Remove the application's image-storage directory.
        if media_dir.exists():
            shutil.rmtree(media_dir)

    def _load_valid_items(self):
        """Load up to max_history unpinned items whose image files still exist.

        An image entry whose file is missing was never finished, for example
        because the app was stopped while writing it, and is deleted. The
        history is then fetched again, so the next older items take the
        places of the deleted ones.
        """
        deleted, undeletable = set(), set()
        while True:
            # Entries that could not be deleted come back: fetch extra rows for them.
            items = [item for item in self.db.load_history(limit=self.max_history + len(undeletable))
                     if item["id"] not in undeletable]
            missing = [item for item in items
                       if item.get("type") == "image" and item.get("data_path")
                       and not os.path.exists(item["data_path"])]
            if not missing:
                return items
            logger.warning("Removing %d history image(s) whose file is missing", len(missing))
            for item in missing:
                if item["id"] in deleted:
                    # It came back after being deleted: do not try again.
                    undeletable.add(item["id"])
                    continue
                try:
                    self.db.delete_item(item["id"])
                    deleted.add(item["id"])
                except Exception:
                    logger.exception("Could not remove the history entry")
                    undeletable.add(item["id"])

    def _load_history_from_db(self):
        """Load the history saved in SQLite and rebuild what the interface needs to show it."""
        raw_items = self._load_valid_items()
        processed_items = []

        for item in raw_items:
            item_type = item.get("type")

            if item_type == "image":
                data_path = item.get("data_path")
                if data_path:
                    try:
                        pixbuf = GdkPixbuf.Pixbuf.new_from_file(data_path)
                        item["pixbuf"] = scale_pixbuf(pixbuf)
                    except Exception:
                        item["pixbuf"] = None

            elif item_type == "files":
                if not item.get("preview") and isinstance(item.get("data"), list):
                    item["preview"] = format_files_preview(item["data"])

            elif item_type == "text":
                if not item.get("preview") and item.get("data"):
                    item["preview"] = text_preview(item["data"])

            processed_items.append(item)

        return processed_items

    # ---- listeners -----------------------------------------------------------

    def add_listener(self, callback):
        """Register a function to be notified when the history changes."""
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback):
        if callback in self._listeners:
            self._listeners.remove(callback)

    def notify_changed(self):
        """Notify every listener on the GTK main thread."""
        for cb in list(self._listeners):
            GLib.idle_add(cb)

    # ---- adding items ----------------------------------------------------------

    def add_text(self, text):
        self.add({
            "type": "text",
            "data": text,
            "preview": text_preview(text),
            "pinned": False,
        })

    def add_files(self, file_paths):
        self.add({
            "type": "files",
            "data": file_paths,
            "preview": format_files_preview(file_paths),
            "pinned": False,
        })

    def add_image(self, pixbuf, img_hash, thumbnail):
        """Record an image; in persistent mode its PNG is written in the background."""
        w, h = pixbuf.get_width(), pixbuf.get_height()
        item = {
            "type": "image",
            "preview": _("Image (%(width)d×%(height)d px)") % {
                "width": w,
                "height": h,
            },
            "pixbuf": thumbnail,
            "pinned": False,
        }

        if self.history_mode == "persistent":
            saved_file_path = str(self.data_media_dir / f"{w}x{h}_{img_hash}.png")
            item["data"] = saved_file_path
            item["data_path"] = saved_file_path

            if saved_file_path in self._pending_image_saves or not os.path.exists(saved_file_path):
                # Writing a large PNG takes seconds, so it happens in the background.
                # Until it is done the item is copied from the image in memory.
                item["pixbuf_original"] = pixbuf
                if saved_file_path not in self._pending_image_saves:
                    self._pending_image_saves.add(saved_file_path)
                    self._start_image_save(pixbuf, saved_file_path)
        else:
            # Keep the original image in RAM; do not write it to disk.
            item["data"] = f"memory:{w}x{h}:{img_hash}"
            item["pixbuf_original"] = pixbuf

        self.add(item)

    def add(self, item):
        """Add an item after the pinned ones and drop the oldest beyond the limit."""
        if self.db is not None:
            item["id"] = self.db.add_item(
                item_type=item["type"],
                data=item["data"],
                preview=item["preview"],
                data_path=item.get("data_path"),
            )
        else:
            item["id"] = self._next_temp_id
            self._next_temp_id -= 1

        self.history.insert(self._first_unpinned_index(), item)

        self.max_history = self.settings.get("max_history")
        normal_items = [h for h in self.history if not h.get("pinned", False)]

        if len(normal_items) > self.max_history:
            for i in range(len(self.history) - 1, -1, -1):
                if not self.history[i].get("pinned", False):
                    removed_item = self.history.pop(i)
                    if self.db is not None:
                        self.db.delete_item(removed_item["id"])
                    self._delete_image_file_if_unused(removed_item)
                    break

        self.notify_changed()

    def _first_unpinned_index(self):
        insert_idx = 0
        for idx, h_item in enumerate(self.history):
            if h_item.get("pinned", False):
                insert_idx = idx + 1
            else:
                break
        return insert_idx

    def _delete_image_file_if_unused(self, removed_item):
        """Delete a removed image item's file unless another item still uses it."""
        if (
            self.db is not None
            and removed_item.get("type") == "image"
            and removed_item.get("data_path")
        ):
            path = removed_item["data_path"]
            if not any(item.get("data_path") == path for item in self.history) and os.path.exists(path):
                os.remove(path)

    # ---- background image saves -------------------------------------------------

    def _start_image_save(self, pixbuf, path):
        """Write the image to path in a background thread.

        Not a daemon thread, so an image being written when the app quits is finished.
        A restart does not wait for threads by itself: see wait_for_image_saves.
        """
        thread = threading.Thread(
            target=self._save_image_worker,
            args=(pixbuf, path),
            name="image-save",
        )
        self._image_save_threads = [t for t in self._image_save_threads if t.is_alive()]
        try:
            thread.start()
        except RuntimeError as e:  # no thread can be started now
            # Finished the way a failed save is, once the caller is done.
            GLib.idle_add(self._on_image_saved, path, e)
            return
        # Only started threads: wait_for_image_saves() cannot join any other.
        self._image_save_threads.append(thread)

    def wait_for_image_saves(self, timeout=30.0):
        """Wait until the images being written in the background are saved.

        Call before restarting the process with os.execv, which would stop them
        half-written. Returns False if some were still running after timeout seconds.
        """
        deadline = time.monotonic() + timeout
        for thread in self._image_save_threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        self._image_save_threads = [t for t in self._image_save_threads if t.is_alive()]
        return not self._image_save_threads

    def _save_image_worker(self, pixbuf, path):
        """Background thread: write the PNG to a private temporary file, then rename it.

        Whatever happens, _on_image_saved is called on the main thread, so the item
        does not stay pending.
        """
        error = None
        temp_path = None
        try:
            fd, temp_path = tempfile.mkstemp(
                prefix=UNFINISHED_IMAGE_PREFIX,
                suffix=".png",
                dir=os.path.dirname(path),
            )
            os.close(fd)
            pixbuf.savev(temp_path, "png", [], [])
            os.chmod(temp_path, PRIVATE_FILE_MODE)
            os.replace(temp_path, path)
            temp_path = None
        except Exception as e:  # noqa: BLE001 - any failure must reach _on_image_saved
            error = e
        finally:
            if temp_path is not None:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            GLib.idle_add(self._on_image_saved, path, error)

    def _on_image_saved(self, path, error):
        """Main thread: finish a background image save."""
        self._pending_image_saves.discard(path)
        items = [item for item in self.history if item.get("data_path") == path]

        if error is not None:
            logger.error("Could not save an image from the clipboard: %s", error)
            for item in items:
                self.remove(item["id"])
            self.notify(_("Cinnamon Clipboard"), _("The image could not be saved."))
            return False

        if not items:
            # Deleted or pushed out of the history while it was being written.
            try:
                os.unlink(path)
            except OSError:
                pass
            return False

        for item in items:
            item.pop("pixbuf_original", None)
        return False

    def _remove_unfinished_image_saves(self):
        """Remove temporary image files left by a crash during a background save."""
        for path in self.data_media_dir.glob(UNFINISHED_IMAGE_PREFIX + "*"):
            try:
                path.unlink()
            except OSError:
                logger.warning("Could not remove unfinished image file %s", path)

    # ---- changing items -----------------------------------------------------------

    def apply_max_history(self, max_history):
        """Apply the history limit and persist removals when applicable."""
        self.max_history = max_history
        normal_items = [item for item in self.history if not item.get("pinned", False)]

        while len(normal_items) > self.max_history:
            removed_item = normal_items.pop()
            self.history.remove(removed_item)
            if self.db is not None:
                self.db.delete_item(removed_item["id"])
            self._delete_image_file_if_unused(removed_item)

        self.notify_changed()

    def promote(self, item_id):
        """Move an item to the beginning of its group (pinned or not)."""
        target_item = next((item for item in self.history if item["id"] == item_id), None)
        if not target_item:
            return

        self.history.remove(target_item)
        if target_item.get("pinned", False):
            self.history.insert(0, target_item)
        else:
            self.history.insert(self._first_unpinned_index(), target_item)

        if self.db is not None:
            self.db.save_order(self.history)

        self.notify_changed()

    def toggle_pin(self, item_id):
        """Toggle the pinned state of an item and persist it when applicable."""
        for item in self.history:
            if item["id"] == item_id:
                new_state = not item.get("pinned", False)
                item["pinned"] = new_state
                if self.db is not None:
                    self.db.toggle_pin(item_id, new_state)
                break
        else:
            return

        self.promote(item_id)

    def remove(self, item_id):
        """Remove an item from history and from SQLite when applicable."""
        removed_items = [item for item in self.history if item["id"] == item_id]
        self.history = [item for item in self.history if item["id"] != item_id]

        if self.db is not None:
            self.db.delete_item(item_id)

        for item in removed_items:
            self._delete_image_file_if_unused(item)

        self.notify_changed()

    def clear(self):
        """Clear unpinned history without deleting images still in use."""
        items_to_keep = [item for item in self.history if item.get("pinned", False)]

        pinned_image_paths = {
            item["data_path"]
            for item in items_to_keep
            if item.get("type") == "image" and item.get("data_path")
        }

        for item in self.history:
            if item.get("pinned", False):
                continue
            if (
                self.db is not None
                and item.get("type") == "image"
                and item.get("data_path")
            ):
                path = item["data_path"]
                if path not in pinned_image_paths and os.path.exists(path):
                    os.remove(path)

        self.history = items_to_keep

        if self.db is not None:
            self.db.clear_all(keep_pinned=True)

        self.notify_changed()

    def image_for_copy(self, item):
        """The full-size image of an image item, or None if it is no longer available."""
        if item.get("pixbuf_original") is not None:
            # Temporary mode, or not written to disk yet.
            return item["pixbuf_original"]
        if item.get("data_path") and os.path.exists(item["data_path"]):
            return GdkPixbuf.Pixbuf.new_from_file(item["data_path"])
        return None
