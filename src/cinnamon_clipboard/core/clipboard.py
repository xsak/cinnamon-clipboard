import hashlib
import logging
import gi
import shutil
import os
import tempfile
import threading
import time

from pathlib import Path
from urllib.parse import unquote, urlparse

from Xlib import X, XK, display as xlib_display
from Xlib.ext import xtest

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GLib", "2.0")

from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk

from ..i18n import _
from .database import (
    PRIVATE_FILE_MODE,
    HistoryDatabase,
    ensure_private_dir,
    restrict_private_files,
)
from .settings import SettingsManager
from .terminals import (
    DEFAULT_PASTE_SHORTCUT,
    find_paste_shortcut,
    is_valid_shortcut,
    parse_shortcut,
    window_class_names,
)
from .x11_file_clipboard import X11FileClipboard

logger = logging.getLogger(__name__)

# Images are written to a temporary file with this prefix in the media
# directory, then renamed; a file left behind by a crash is removed at startup.
UNFINISHED_IMAGE_PREFIX = ".saving-"



class ClipboardManager:
    """Manages clipboard communication in GTK3 with deduplication, permanent storage, and SQLite integration."""

    @staticmethod
    def _clean_persistent_storage():
        """Remove persistent history files before starting in temporary mode."""
        data_dir = (
            Path.home()
            / ".local"
            / "share"
            / "cinnamon-clipboard"
        )
        db_path = data_dir / "history.db"
        media_dir = data_dir / "media"

        # Validate the application data directory.
        if data_dir.is_symlink():
            raise OSError(
                f"Refusing to use unexpected symbolic link: {data_dir}"
            )

        if data_dir.exists() and not data_dir.is_dir():
            raise OSError(
                f"Expected a data directory, found another file: {data_dir}"
            )

        db_files = (
            db_path,
            Path(str(db_path) + "-wal"),
            Path(str(db_path) + "-shm"),
            Path(str(db_path) + "-journal"),
        )

        # Validate database files before deleting anything.
        for path in db_files:
            if path.is_symlink():
                raise OSError(
                    f"Refusing to delete unexpected symbolic link: {path}"
                )

        # Validate the image directory before deleting anything.
        if media_dir.is_symlink():
            raise OSError(
                f"Refusing to delete unexpected symbolic link: {media_dir}"
            )

        if media_dir.exists() and not media_dir.is_dir():
            raise OSError(
                f"Expected an image directory, found another file: {media_dir}"
            )

        # Delete SQLite database files and possible journal sidecars.
        for path in db_files:
            if path.exists():
                path.unlink()

        # Remove the application's image-storage directory.
        if media_dir.exists():
            shutil.rmtree(media_dir)

    def __init__(self):
        self.settings = SettingsManager()
        self.history_mode = self.settings.get("history_mode") or "persistent"

        # Initialize the system clipboard.
        self.clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        self.x11_file_clipboard = X11FileClipboard()
        self.change_count = 0
        self.max_history = self.settings.get("max_history")

        self._debounce_timer_id = None
        self._last_content_signature = None
        self.is_self_copying = False

        # Subscribers to notify interface changes in real time.
        self._on_history_changed_callbacks = []

        # Image files being written in the background.
        self._pending_image_saves = set()
        self._image_save_threads = []

        # Temporary item IDs are negative to avoid collisions with SQLite IDs.
        self._next_temp_id = -1

        # Persistent storage is initialized only in persistent mode.
        self.data_media_dir = None
        self.db = None

        if self.history_mode == "persistent":
            self.data_media_dir = (
                Path.home()
                / ".local"
                / "share"
                / "cinnamon-clipboard"
                / "media"
            )
            ensure_private_dir(self.data_media_dir.parent)
            ensure_private_dir(self.data_media_dir)
            # Images saved by older versions may still be group/world readable.
            restrict_private_files(self.data_media_dir)
            self._remove_unfinished_image_saves()
            self.db = HistoryDatabase()
            self.history = self._load_history_from_db()
        else:
            try:
                self._clean_persistent_storage()
            except OSError as error:
                logger.exception(
                    "Failed to clean persistent history in temporary mode"
                )
                raise RuntimeError(
                    "Cannot start temporary mode because persistent "
                    "history files could not be removed."
                ) from error

            self.history = []

    def add_history_listener(self, callback):
        """Register a function to be notified when the history changes."""
        if callback not in self._on_history_changed_callbacks:
            self._on_history_changed_callbacks.append(callback)

    def remove_history_listener(self, callback):
        """Remove a subscribed function from change notifications."""
        if callback in self._on_history_changed_callbacks:
            self._on_history_changed_callbacks.remove(callback)

    def _notify_history_changed(self):
        """Notify all subscribers on the GTK main thread."""
        for cb in list(self._on_history_changed_callbacks):
            GLib.idle_add(cb)

    def notify_settings_changed(self):
        """Let open windows refresh after a setting they display (such as pause) has changed."""
        self._notify_history_changed()

    def is_history_paused(self):
        return not self.settings.get("enable_history")

    def set_history_paused(self, paused):
        """Pause or resume recording new clipboard items and update every open window."""
        if not self.settings.set("enable_history", not paused):
            logger.error("Failed to save the history recording setting")
            return False
        self.notify_settings_changed()
        return True

    def _load_history_from_db(self):
        """Load the history saved in SQLite and rebuild the objects so the interface can render them correctly."""
        raw_items = self.db.load_history(limit=self.max_history)
        processed_items = []

        for item in raw_items:
            item_type = item.get("type")

            # 1. IMAGES
            if item_type == "image":
                data_path = item.get("data_path")
                if data_path and not os.path.exists(data_path):
                    # Its image was never finished, for example because the
                    # app was stopped while writing it: drop the broken entry.
                    logger.warning("Removing a history image whose file is missing")
                    try:
                        self.db.delete_item(item["id"])
                    except Exception:
                        logger.exception("Could not remove the history entry")
                    continue
                if data_path:
                    try:
                        pixbuf = GdkPixbuf.Pixbuf.new_from_file(data_path)
                        item["pixbuf"] = self._scale_pixbuf(pixbuf, target_size=140)
                    except Exception as e:
                        item["pixbuf"] = None

            # 2. FILES
            elif item_type == "files":
                if not item.get("preview") and isinstance(item.get("data"), list):
                    item["preview"] = self._format_files_preview(item["data"])

            # 3. TEXT
            elif item_type == "text":
                if not item.get("preview") and item.get("data"):
                    text = item["data"]
                    item["preview"] = text[:60].replace("\n", " ") + ("..." if len(text) > 60 else "")

            processed_items.append(item)

        return processed_items

    def connect_to_changes(self):
        """Connect the clipboard owner-change signal."""
        self.clipboard.connect("owner-change", self._on_clipboard_changed)

    def _is_clipboard_secret(self):
        """Check whether the owning application explicitly marks the content as secret."""
        try:
            target = Gdk.Atom.intern("x-kde-passwordManagerHint", False)
            selection_data = self.clipboard.wait_for_contents(target)

            if not selection_data:
                return False

            data = selection_data.get_data()
            if not data:
                return False

            value = data.decode("utf-8", errors="ignore").strip().lower()
            return value == "secret"

        except Exception as e:
            return False

    def _on_clipboard_changed(self, clipboard, event):
        """Apply a dynamic debounce before processing the content."""
        if self._debounce_timer_id is not None:
            GLib.source_remove(self._debounce_timer_id)

        # If the clipboard contains an image, we give it 250 ms so Cinnamon can acknowledge the capture event
        debounce_ms = 250 if clipboard.wait_is_image_available() else 150
        self._debounce_timer_id = GLib.timeout_add(debounce_ms, self._process_clipboard_content)


    def _process_clipboard_content(self):
        self._debounce_timer_id = None

        # If the change was triggered by ourselves from the history, do not reinsert it.
        if self.is_self_copying:
            self.is_self_copying = False
            return False

        # History saving disabled.
        if not self.settings.get("enable_history"):
            return False

        if self._is_clipboard_secret():
            return False

        if self._is_from_ignored_app():
            return False

        # Detect files and folders.
        res = self.clipboard.wait_for_targets()
        if res:
            targets = res[1] if isinstance(res, tuple) and len(res) == 2 else res
            target_names = []

            if isinstance(targets, (list, tuple)):
                for target in targets:
                    if hasattr(target, "name"):
                        target_names.append(target.name())
                    elif isinstance(target, Gdk.Atom):
                        target_names.append(Gdk.Atom.name(target))

            is_file_clipboard = (
                "text/uri-list" in target_names
                or "x-special/gnome-copied-files" in target_names
                or "x-special/mate-copied-files" in target_names
            )

            # Files and folders.
            if is_file_clipboard:
                if not self.settings.get("save_files"):
                    return False

                uri_data = self._read_uri_list()
                if uri_data:
                    file_paths = uri_data["paths"]
                    signature = ("files", tuple(sorted(file_paths)))

                    if signature != self._last_content_signature:
                        self._last_content_signature = signature
                        self.change_count += 1

                        preview_text = self._format_files_preview(file_paths)
                        item = {
                            "type": "files",
                            "data": file_paths,
                            "preview": preview_text,
                            "pinned": False,
                        }
                        self._add_to_history(item)

                    return False

        # Images. When the clipboard holds an image, its text form (if any) is
        # never recorded: otherwise a repeated notification for the same image
        # records the text, and the next one records the image a second time.
        if self.settings.get("save_images"):
            pixbuf = self.clipboard.wait_for_image()
            if pixbuf:
                self._process_image(pixbuf)
                return False

        # Plain text.
        text = self.clipboard.wait_for_text()
        if text and len(text) > self.settings.get("max_text_length"):
            # Hash instead of keeping a second copy of a very large text.
            signature = (
                "text-too-large",
                hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
            )
            if signature != self._last_content_signature:
                self._last_content_signature = signature
                logger.info("Not recording a text of %d characters: over the size limit", len(text))
                self._show_notification(
                    _("Cinnamon Clipboard"),
                    _("The copied text is too large to save in the history."),
                )
            return False

        if text and text.strip():
            signature = ("text", text.strip())

            if signature != self._last_content_signature:
                self._last_content_signature = signature
                self.change_count += 1

                item = {
                    "type": "text",
                    "data": text,
                    "preview": text[:60].replace("\n", " ") + ("..." if len(text) > 60 else ""),
                    "pinned": False,
                }
                self._add_to_history(item)

        return False

    def _process_image(self, pixbuf):
        """Record a clipboard image unless it is the last recorded item or over the size limit."""
        w, h = pixbuf.get_width(), pixbuf.get_height()

        if w * h > self.settings.get("max_image_pixels"):
            # Checked before hashing, which reads every pixel.
            signature = ("image-too-large", w, h)
            if signature != self._last_content_signature:
                self._last_content_signature = signature
                logger.info("Not recording a %dx%d image: over the size limit", w, h)
                self._show_notification(
                    _("Cinnamon Clipboard"),
                    _("The copied image is too large to save in the history."),
                )
            return

        image_bytes = pixbuf.get_pixels()
        img_hash = hashlib.sha256(image_bytes).hexdigest()

        signature = ("image", w, h, img_hash)
        if signature == self._last_content_signature:
            return

        self._last_content_signature = signature
        self.change_count += 1

        scaled_pixbuf = self._scale_pixbuf(pixbuf, target_size=140)

        item = {
            "type": "image",
            "preview": _("Image (%(width)d×%(height)d px)") % {
                "width": w,
                "height": h,
            },
            "pixbuf": scaled_pixbuf,
            "pinned": False,
        }

        if self.history_mode == "persistent":
            saved_file_path = str(
                self.data_media_dir / f"{w}x{h}_{img_hash}.png"
            )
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

        self._add_to_history(item)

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
        self._image_save_threads.append(thread)
        thread.start()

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
                self.remove_item(item["id"])
            self._show_notification(
                _("Cinnamon Clipboard"),
                _("The image could not be saved."),
            )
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

    def _show_notification(self, title, message):
        """Show a desktop notification using the standard D-Bus notification service."""
        notification = Gio.Notification.new(title)
        notification.set_body(message)
        notification.set_icon(Gio.ThemedIcon.new("cinnamon-clipboard"))

        app = Gio.Application.get_default()
        if app is not None:
            app.send_notification(None, notification)

    def set_files(self, file_paths):
        """Publish available files to the clipboard and notify about missing files."""
        missing_paths = [
            path for path in file_paths
            if not os.path.exists(path)
        ]

        available_paths = [
            path for path in file_paths
            if os.path.exists(path)
        ]

        if missing_paths:
            missing_count = len(missing_paths)

            if available_paths:
                message = _(
                    "Only some files were added to the clipboard because some are no longer available."
                )
            elif missing_count == 1:
                message = _("The file is no longer available for copying.")
            else:
                message = _(
                    "%(count)d files are no longer available for copying."
                ) % {"count": missing_count}

            self._show_notification(
                _("Cinnamon Clipboard"),
                message,
            )

        if not available_paths:
            self.is_self_copying = False
            return False

        try:
            success = self.x11_file_clipboard.set_files(available_paths)

            if success:
                self.is_self_copying = True
                return True
            else:
                logger.error("X11 file clipboard failed to acquire ownership.")
                self.is_self_copying = False
                return False

        except Exception as e:
            logger.error("X11 file clipboard error: %s", e)
            self.is_self_copying = False
            return False

    def _read_uri_list(self):
        """Extract local paths from the file selection in text/uri-list or gnome-copied-files format."""
        selection_data = self.clipboard.wait_for_contents(
            Gdk.Atom.intern("x-special/mate-copied-files", False)
        )
        if not selection_data or not selection_data.get_data():
            selection_data = self.clipboard.wait_for_contents(
                Gdk.Atom.intern("x-special/gnome-copied-files", False)
            )
        if not selection_data or not selection_data.get_data():
            selection_data = self.clipboard.wait_for_contents(
                Gdk.Atom.intern("text/uri-list", False)
            )
        if not selection_data:
            return None

        data_bytes = selection_data.get_data()
        if not data_bytes:
            return None

        lines = data_bytes.decode("utf-8", errors="ignore").splitlines()
        paths = []
        for line in lines:
            line = line.strip()
            if line and not line.startswith("#") and line != "copy" and line != "cut":
                if line.startswith("file://"):
                    parsed_path = unquote(urlparse(line).path)
                    if os.path.exists(parsed_path):
                        paths.append(parsed_path)

        return {"paths": paths} if paths else None

    def _format_files_preview(self, file_paths):
        """Generate the formatted, decoded preview text for copied files."""
        count = len(file_paths)
        if count == 1:
            name = unquote(os.path.basename(file_paths[0]))
            return _("File: %(name)s") % {"name": name}
        else:
            first_name = unquote(os.path.basename(file_paths[0]))
            return _("%(name)s and %(count)d more file(s)") % {
                "name": first_name,
                "count": count - 1,
            }

    def _scale_pixbuf(self, pixbuf, target_size=140):
        """Scale the image proportionally for the menu thumbnail."""
        w = pixbuf.get_width()
        h = pixbuf.get_height()

        if w > h:
            new_w = target_size
            new_h = max(1, int(h * (target_size / w)))
        else:
            new_h = target_size
            new_w = max(1, int(w * (target_size / h)))

        return pixbuf.scale_simple(new_w, new_h, GdkPixbuf.InterpType.BILINEAR)

    
    def _add_to_history(self, item):
        """Add an item to history and persist it only in persistent mode."""
        if self.db is not None:
            db_id = self.db.add_item(
                item_type=item["type"],
                data=item["data"],
                preview=item["preview"],
                data_path=item.get("data_path"),
            )
            item["id"] = db_id
        else:
            item["id"] = self._next_temp_id
            self._next_temp_id -= 1

        # Insert after the last pinned item.
        insert_idx = 0
        for idx, h_item in enumerate(self.history):
            if h_item.get("pinned", False):
                insert_idx = idx + 1
            else:
                break
        self.history.insert(insert_idx, item)

        self.max_history = self.settings.get("max_history")
        normal_items = [
            history_item
            for history_item in self.history
            if not history_item.get("pinned", False)
        ]

        if len(normal_items) > self.max_history:
            for i in range(len(self.history) - 1, -1, -1):
                if not self.history[i].get("pinned", False):
                    removed_item = self.history.pop(i)

                    if self.db is not None:
                        self.db.delete_item(removed_item["id"])

                    if (
                        self.db is not None
                        and removed_item.get("type") == "image"
                        and removed_item.get("data_path")
                    ):
                        path = removed_item["data_path"]
                        if not any(
                            history_item.get("data_path") == path
                            for history_item in self.history
                        ):
                            if os.path.exists(path):
                                os.remove(path)
                    break

        self._notify_history_changed()

    
    def apply_max_history(self, max_history):
        """Apply the history limit and persist removals when applicable."""
        self.max_history = max_history
        normal_items = [
            item for item in self.history
            if not item.get("pinned", False)
        ]

        while len(normal_items) > self.max_history:
            removed_item = normal_items.pop()
            self.history.remove(removed_item)

            if self.db is not None:
                self.db.delete_item(removed_item["id"])

            if (
                self.db is not None
                and removed_item.get("type") == "image"
                and removed_item.get("data_path")
            ):
                path = removed_item["data_path"]
                if not any(
                    item.get("data_path") == path
                    for item in self.history
                ):
                    if os.path.exists(path):
                        os.remove(path)

        self._notify_history_changed()

    
    def promote_item(self, item_id):
        """Move an item to the beginning of its respective group."""
        target_item = None
        for item in self.history:
            if item["id"] == item_id:
                target_item = item
                break

        if not target_item:
            return

        self.history.remove(target_item)

        if target_item.get("pinned", False):
            self.history.insert(0, target_item)
        else:
            insert_idx = 0
            for idx, h_item in enumerate(self.history):
                if h_item.get("pinned", False):
                    insert_idx = idx + 1
                else:
                    break
            self.history.insert(insert_idx, target_item)

        if self.db is not None:
            self.db.save_order(self.history)

        self._notify_history_changed()


    def toggle_pin_item(self, item_id):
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

        self.promote_item(item_id)

   
    def copy_item_to_system(self, item):
        """Publish any history item to the system clipboard."""
        if not item:
            return False

        item_type = item.get("type")
        copied = False

        if item_type == "text":
            self.is_self_copying = True
            self.clipboard.set_text(item["data"], -1)
            copied = True

        elif item_type == "image":
            try:
                if item.get("pixbuf_original") is not None:
                    # Temporary mode: copy the original image from RAM.
                    pixbuf = item["pixbuf_original"]
                elif item.get("data_path") and os.path.exists(item["data_path"]):
                    # Persistent mode: load the image from disk.
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file(item["data_path"])
                else:
                    pixbuf = None

                if pixbuf is not None:
                    self.is_self_copying = True
                    self.clipboard.set_image(pixbuf)
                    copied = True
                else:
                    self.is_self_copying = False
                    self._show_notification(
                        _("Cinnamon Clipboard"),
                        _("The image is no longer available for copying."),
                    )
            except Exception:
                self.is_self_copying = False
                logger.exception("Could not copy an image from clipboard history")
                self._show_notification(
                    _("Cinnamon Clipboard"),
                    _("The image could not be copied."),
                )

        elif item_type == "files":
            copied = bool(self.set_files(item["data"]))

        if copied and "id" in item:
            self.promote_item(item["id"])

        return copied


    def _get_wm_class_names(self, win):
        """Return the WM_CLASS names of win and its parents up to the top-level window.

        Names are lower-case, and dotted names also give their last part (see window_class_names).
        """
        names = set()
        visited = set()
        while win and not isinstance(win, int) and win.id not in visited:
            visited.add(win.id)
            try:
                wm_class = win.get_wm_class()
                if wm_class:
                    names.update(window_class_names(name for name in wm_class if name))
                tree = win.query_tree()
                if not tree or tree.parent == tree.root or tree.parent == win:
                    break
                win = tree.parent
            except Exception:
                break
        return names

    def _paste_shortcut(self, disp, item_type):
        """Return the shortcut that pastes item_type into the focused window.

        Terminals paste text with their own shortcut (Ctrl+Shift+V unless set
        otherwise in the "terminal_apps" setting), and copied files as their
        paths. Images always get Ctrl+V: terminals cannot paste them, but
        programs running in a terminal may read the image from the clipboard
        on Ctrl+V.
        """
        if item_type not in ("text", "files"):
            return "<Ctrl>v"
        try:
            names = self._get_wm_class_names(disp.get_input_focus().focus)
        except Exception:
            return "<Ctrl>v"
        entries = self.settings.get("terminal_apps") or []
        shortcut = find_paste_shortcut(names, entries)
        if shortcut is None:
            return "<Ctrl>v"
        if not is_valid_shortcut(shortcut):
            # Saved by hand or by an older version: in a terminal, Ctrl+V would
            # insert a control character, so use the usual terminal shortcut.
            logger.warning(
                "Cannot type the paste shortcut %r; using %s", shortcut, DEFAULT_PASTE_SHORTCUT
            )
            return DEFAULT_PASTE_SHORTCUT
        return shortcut

    @staticmethod
    def _shortcut_keycodes(disp, shortcut):
        """Return the keycodes to press for a GTK accelerator, modifiers first, or None."""
        parsed = parse_shortcut(shortcut)
        if parsed is None:
            return None
        keyval, modifiers = parsed
        modifier_keysyms = {
            "Control": XK.XK_Control_L,
            "Shift": XK.XK_Shift_L,
            "Alt": XK.XK_Alt_L,
            "Super": XK.XK_Super_L,
        }
        # GDK key values are X keysyms.
        keysyms = [modifier_keysyms[name] for name in modifiers] + [keyval]
        keycodes = [disp.keysym_to_keycode(keysym) for keysym in keysyms]
        return keycodes if all(keycodes) else None

    def _is_from_ignored_app(self):
        """Return True if the new clipboard content comes from an application on the ignore list.

        Cinnamon's clipboard daemon (csd-clipboard) usually takes over the clipboard right after
        an application copies, so the focused window is checked as well as the owner window.
        """
        ignored = {name.lower() for name in self.settings.get("ignored_apps") or []}
        if not ignored:
            return False

        try:
            disp = self.x11_file_clipboard.display
            owner = disp.get_selection_owner(disp.intern_atom("CLIPBOARD"))
            names = self._get_wm_class_names(owner)
            names |= self._get_wm_class_names(disp.get_input_focus().focus)
        except Exception as e:
            logger.debug("Could not identify the clipboard source application: %s", e)
            return False

        return bool(names & ignored)

    def _get_toplevel_xid(self, win):
        """Return the id of the top-level window (child of the root) that contains win, or None."""
        visited = set()
        while win and not isinstance(win, int) and win.id not in visited:
            visited.add(win.id)
            try:
                tree = win.query_tree()
            except Exception:
                return None
            if not tree or not tree.parent or isinstance(tree.parent, int):
                return None  # win is the root window itself
            if tree.parent == tree.root:
                return win.id
            win = tree.parent
        return None

    def get_focused_toplevel_xid(self):
        """Return the top-level X11 window id that currently has keyboard focus, or None."""
        try:
            disp = self.x11_file_clipboard.display
            return self._get_toplevel_xid(disp.get_input_focus().focus)
        except Exception:
            return None

    def paste_to_active_window(self, item_type=None, target_xid=None):
        """Simulate the paste shortcut (see _paste_shortcut) in the target X11 window.

        target_xid is the top-level window that had focus when the quick menu opened. The paste
        is only sent once that window has focus again; otherwise it is cancelled and the item
        just stays on the clipboard.
        """
        if target_xid is None:
            logger.debug("Paste on select skipped: no target window was recorded")
            return

        state = {"retries": 0}

        def _try_paste():
            try:
                disp = self.x11_file_clipboard.display
                keymap = disp.query_keymap()

                # Wait briefly if the user is still holding Enter or modifier keys
                watched_keysyms = (
                    XK.XK_Return,
                    XK.XK_KP_Enter,
                    XK.XK_Alt_L,
                    XK.XK_Alt_R,
                    XK.XK_Super_L,
                    XK.XK_Super_R,
                    XK.XK_Control_L,
                    XK.XK_Control_R,
                    XK.XK_Shift_L,
                    XK.XK_Shift_R,
                )
                keys_held = False
                for keysym in watched_keysyms:
                    keycode = disp.keysym_to_keycode(keysym)
                    if keycode and (keymap[keycode >> 3] & (1 << (keycode & 7))):
                        keys_held = True
                        break

                focus_on_target = (
                    self._get_toplevel_xid(disp.get_input_focus().focus) == target_xid
                )

                if keys_held or not focus_on_target:
                    if state["retries"] < 20:
                        state["retries"] += 1
                        GLib.timeout_add(25, _try_paste)
                    else:
                        logger.debug(
                            "Paste on select cancelled: focus did not return to the target window"
                        )
                    return False

                shortcut = self._paste_shortcut(disp, item_type)
                keycodes = self._shortcut_keycodes(disp, shortcut)
                if keycodes is None:
                    logger.warning(
                        "Cannot type the paste shortcut %r; using Ctrl+V", shortcut
                    )
                    keycodes = self._shortcut_keycodes(disp, "<Ctrl>v")
                if keycodes is None:
                    return False

                for keycode in keycodes:
                    xtest.fake_input(disp, X.KeyPress, keycode)
                for keycode in reversed(keycodes):
                    xtest.fake_input(disp, X.KeyRelease, keycode)
                disp.flush()
            except Exception as e:
                logger.error("Failed to simulate paste: %s", e)

            return False

        GLib.timeout_add(80, _try_paste)

    
    def remove_item(self, item_id):
        """Remove an item from history and from SQLite when applicable."""
        removed_items = [item for item in self.history if item["id"] == item_id]
        self.history = [item for item in self.history if item["id"] != item_id]

        if self.db is not None:
            self.db.delete_item(item_id)

        for item in removed_items:
            if (
                self.db is not None
                and item.get("type") == "image"
                and item.get("data_path")
            ):
                path = item["data_path"]
                if not any(
                    history_item.get("data_path") == path
                    for history_item in self.history
                ):
                    if os.path.exists(path):
                        os.remove(path)

        self._notify_history_changed()


    def clear_history(self):
        """Clear unpinned history without deleting images still in use."""
        items_to_keep = [
            item for item in self.history
            if item.get("pinned", False)
        ]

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

        self._last_content_signature = None
        self._notify_history_changed()

