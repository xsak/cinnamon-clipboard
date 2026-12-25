"""The clipboard manager: records clipboard changes in the history and copies items back.

It connects a clipboard backend (X11Backend on X11, BridgeBackend on Wayland) to the
HistoryStore and decides what is recorded and how an item is pasted. The UI uses only
this class.
"""

import hashlib
import logging
import os
import threading

import gi

gi.require_version("GLib", "2.0")

from gi.repository import Gio, GLib

from ..i18n import _
from .backends import ImageTooLarge
from .file_lists import TooManyFiles
from .history import HistoryStore, scale_pixbuf
from .settings import SettingsManager
from .terminals import DEFAULT_PASTE_SHORTCUT, find_paste_shortcut, is_valid_shortcut

logger = logging.getLogger(__name__)

TEXT_DEBOUNCE_MS = 150
# An image gets more time, so Cinnamon can finish taking the screenshot, and because
# a large X11 image read sooner can come back broken (prototype/DESIGN-1.4.0.md, D7).
IMAGE_DEBOUNCE_MS = 300
# How long the bridge may take to appear on the bus at startup before the user is told.
BRIDGE_START_GRACE_S = 5


class ClipboardManager:
    """Records clipboard changes in the history and copies history items back."""

    def __init__(self, settings=None, backend=None, store=None):
        self.settings = settings if settings is not None else SettingsManager()
        if store is None:
            store = HistoryStore(self.settings)
            store.notify = self._notify
            store.open()
        else:
            store.notify = self._notify
        self.store = store
        if backend is None:
            from .backends import create_backend
            backend = create_backend()
        self.backend = backend

        self.change_count = 0
        # Set while the app offers to turn the extension on: no notification meanwhile.
        self.bridge_notice_suppressed = False
        self._debounce_timer_id = None
        self._last_content_signature = None
        self.is_self_copying = False
        # Counts clipboard changes: a background read finds content for one of them.
        self._read_generation = 0
        self._read_thread = None

    @staticmethod
    def clean_persistent_storage():
        HistoryStore.clean_persistent_storage()

    @property
    def history(self):
        return self.store.history

    @property
    def history_mode(self):
        return self.store.history_mode

    @property
    def uses_bridge(self):
        """Whether this is a Wayland session, where the bridge extension does what X11 allows."""
        return getattr(self.backend, "kind", "x11") == "bridge"

    # ---- listeners and settings --------------------------------------------------

    def add_history_listener(self, callback):
        """Register a function to be notified when the history changes."""
        self.store.add_listener(callback)

    def remove_history_listener(self, callback):
        self.store.remove_listener(callback)

    def notify_settings_changed(self):
        """Let open windows refresh after a setting they display (such as pause) has changed."""
        self.store.notify_changed()

    def is_history_paused(self):
        return not self.settings.get("enable_history")

    def set_history_paused(self, paused):
        """Pause or resume recording new clipboard items and update every open window."""
        if not self.settings.set("enable_history", not paused):
            logger.error("Failed to save the history recording setting")
            return False
        self.notify_settings_changed()
        return True

    def _notify(self, title, message):
        # Through a method of its own, so tests can capture notifications.
        self._show_notification(title, message)

    def _show_notification(self, title, message):
        """Show a desktop notification using the standard D-Bus notification service."""
        notification = Gio.Notification.new(title)
        notification.set_body(message)
        notification.set_icon(Gio.ThemedIcon.new("cinnamon-clipboard"))
        app = Gio.Application.get_default()
        if app is not None:
            app.send_notification(None, notification)

    # ---- recording clipboard changes ---------------------------------------------

    def connect_to_changes(self):
        self.backend.connect(self._on_clipboard_changed)
        if hasattr(self.backend, "available"):
            self._watch_bridge()

    # ---- the bridge (Wayland) ------------------------------------------------------

    def _watch_bridge(self):
        """Tell the user when the bridge is missing at startup or stops later."""
        client = self.backend.client
        client.on_availability = self._on_bridge_availability
        GLib.timeout_add_seconds(BRIDGE_START_GRACE_S, self._check_bridge_started)

    def _check_bridge_started(self):
        if not self.backend.available:
            self._notify_bridge_missing()
        return False

    def _on_bridge_availability(self, available):
        if not available:
            self._notify_bridge_missing()

    def _notify_bridge_missing(self):
        logger.warning("Without the bridge, clipboard changes are not recorded and nothing is pasted")
        if self.bridge_notice_suppressed:
            return
        if self.backend.client.outdated:
            message = _("Its Cinnamon extension is out of date. Log out and back in to update it. "
                        "Until then, copies are not recorded and items are not pasted automatically.")
        else:
            message = _("On Wayland it needs its Cinnamon extension, \"Cinnamon Clipboard bridge\". "
                        "Enable it in System Settings → Extensions. Until then, copies are not "
                        "recorded and items are not pasted automatically.")
        self._show_notification(_("Cinnamon Clipboard cannot see the clipboard"), message)

    def _on_clipboard_changed(self):
        """Wait a moment before reading: owners often announce several changes at once."""
        if self._debounce_timer_id is not None:
            GLib.source_remove(self._debounce_timer_id)
        debounce_ms = IMAGE_DEBOUNCE_MS if self.backend.image_available() else TEXT_DEBOUNCE_MS
        self._debounce_timer_id = GLib.timeout_add(debounce_ms, self._process_clipboard_content)

    def _process_clipboard_content(self):
        self._debounce_timer_id = None
        # Whatever a read still running finds is out of date now.
        self._read_generation += 1

        # A change made by copying an item from the history is not recorded again.
        own = self.backend.change_is_own()
        if own is None:  # the backend cannot tell (X11): rely on our own flag
            if self.is_self_copying:
                self.is_self_copying = False
                return False
        else:
            self.is_self_copying = False
            if own:
                return False

        if not self.settings.get("enable_history"):
            return False

        options = self._read_options()
        if getattr(self.backend, "reads_in_background", False):
            self._read_in_background(self.backend.pinned(), options, self._read_generation)
        else:
            self._record(self._read_content(self.backend, options))
        return False

    def _read_options(self):
        """The settings a read needs, taken on the main thread."""
        get = self.settings.get
        return {
            "ignored_apps": {name.lower() for name in get("ignored_apps") or []},
            "save_files": get("save_files"),
            "max_files": get("max_files"),
            "save_images": get("save_images"),
            "max_image_pixels": get("max_image_pixels"),
            "max_text_length": get("max_text_length"),
        }

    def _read_in_background(self, reader, options, generation):
        """Read the clipboard in a thread, then record it on the main thread.

        On Wayland every read is a D-Bus call that waits for the application that
        owns the clipboard: up to seconds for a slow or hung one, or for this app
        itself when it owns the clipboard through GTK. The main loop stays free
        meanwhile. reader is fixed to one change, so every check and read of one
        run is about the same content.
        """
        def run():
            try:
                content = self._read_content(reader, options)
            except Exception:  # a failed read must not stop recording
                logger.exception("Reading the clipboard failed")
                content = None
            GLib.idle_add(self._finish_background_read, generation, content)

        thread = threading.Thread(target=run, name="clipboard-read", daemon=True)
        self._read_thread = thread
        thread.start()

    def _finish_background_read(self, generation, content):
        if generation != self._read_generation:
            logger.debug("Dropping a clipboard read: the clipboard has changed since")
        elif self.settings.get("enable_history"):  # not paused meanwhile
            self._record(content)
        return False

    def _read_content(self, backend, options):
        """Read what is to be recorded from backend; also runs outside the main thread.

        Returns None (nothing to record) or a tuple whose first value is the kind:
        ("files", paths), ("files-too-many", count, description), ("image", pixbuf,
        hash), ("image-too-large", width, height), ("text", text) or
        ("text-too-large", hash, length).
        """
        if backend.is_secret():
            return None
        if self._is_from_ignored_app(backend, options["ignored_apps"]):
            return None

        if backend.offers_files():
            if not options["save_files"]:
                return None
            try:
                paths = backend.read_files(options["max_files"])
            except TooManyFiles as e:
                return ("files-too-many", e.count, str(e))
            if paths:
                return ("files", list(paths))

        # When the clipboard holds an image, its text form (if any) is never
        # recorded: otherwise a repeated notification for the same image records
        # the text, and the next one records the image a second time.
        if options["save_images"]:
            try:
                pixbuf = backend.read_image(options["max_image_pixels"])
            except ImageTooLarge as e:
                return ("image-too-large", e.width, e.height)
            if pixbuf:
                w, h = pixbuf.get_width(), pixbuf.get_height()
                if w * h > options["max_image_pixels"]:
                    # Checked before hashing, which reads every pixel.
                    return ("image-too-large", w, h)
                return ("image", pixbuf, hashlib.sha256(pixbuf.get_pixels()).hexdigest())

        text = backend.read_text()
        if text and len(text) > options["max_text_length"]:
            # Hash instead of keeping a second copy of a very large text.
            return ("text-too-large", hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
                    len(text))
        if text and text.strip():
            return ("text", text)
        return None

    def _record(self, content):
        """Main thread: add what _read_content found to the history, or tell the user why not."""
        if content is None:
            return
        kind = content[0]
        if kind == "files-too-many":
            _kind, count, description = content
            signature = ("files-too-many", count)
            if signature != self._last_content_signature:
                self._last_content_signature = signature
                logger.info("Not recording a copy of %s: over the limit", description)
                self._show_notification(
                    _("Cinnamon Clipboard"),
                    _("Too many files were copied to save them in the history."),
                )
        elif kind == "files":
            paths = content[1]
            signature = ("files", tuple(sorted(paths)))
            if signature != self._last_content_signature:
                self._last_content_signature = signature
                self.change_count += 1
                self.store.add_files(paths)
        elif kind == "image-too-large":
            self._image_too_large(content[1], content[2])
        elif kind == "image":
            self._process_image(content[1], content[2])
        elif kind == "text-too-large":
            _kind, digest, length = content
            signature = ("text-too-large", digest)
            if signature != self._last_content_signature:
                self._last_content_signature = signature
                logger.info("Not recording a text of %d characters: over the size limit", length)
                self._show_notification(
                    _("Cinnamon Clipboard"),
                    _("The copied text is too large to save in the history."),
                )
        elif kind == "text":
            text = content[1]
            signature = ("text", text.strip())
            if signature != self._last_content_signature:
                self._last_content_signature = signature
                self.change_count += 1
                self.store.add_text(text)

    def _process_image(self, pixbuf, img_hash=None):
        """Record a clipboard image unless it is the last recorded item or over the size limit."""
        w, h = pixbuf.get_width(), pixbuf.get_height()

        if w * h > self.settings.get("max_image_pixels"):
            # Checked before hashing, which reads every pixel.
            self._image_too_large(w, h)
            return

        if img_hash is None:
            img_hash = hashlib.sha256(pixbuf.get_pixels()).hexdigest()
        signature = ("image", w, h, img_hash)
        if signature == self._last_content_signature:
            return

        self._last_content_signature = signature
        self.change_count += 1
        self.store.add_image(pixbuf, img_hash, self._scale_pixbuf(pixbuf))

    def _image_too_large(self, width, height):
        """Notify once that an image over max_image_pixels is not recorded."""
        signature = ("image-too-large", width, height)
        if signature != self._last_content_signature:
            self._last_content_signature = signature
            logger.info("Not recording a %dx%d image: over the size limit", width, height)
            self._show_notification(
                _("Cinnamon Clipboard"),
                _("The copied image is too large to save in the history."),
            )

    def _scale_pixbuf(self, pixbuf, target_size=140):
        return scale_pixbuf(pixbuf, target_size)

    def _is_from_ignored_app(self, backend=None, ignored=None):
        """Whether the new clipboard content comes from an application on the ignore list."""
        if ignored is None:
            ignored = {name.lower() for name in self.settings.get("ignored_apps") or []}
        if not ignored:
            return False
        backend = self.backend if backend is None else backend
        return bool(backend.source_app_names() & ignored)

    # ---- history changes ---------------------------------------------------------

    def apply_max_history(self, max_history):
        self.store.apply_max_history(max_history)

    def promote_item(self, item_id):
        self.store.promote(item_id)

    def toggle_pin_item(self, item_id):
        self.store.toggle_pin(item_id)

    def remove_item(self, item_id):
        self.store.remove(item_id)

    def clear_history(self):
        """Clear unpinned history; the next copy is recorded even if it was the last one."""
        self._last_content_signature = None
        self.store.clear()

    def wait_for_image_saves(self, timeout=30.0):
        return self.store.wait_for_image_saves(timeout)

    # ---- copying and pasting items -------------------------------------------------

    def copy_item_to_system(self, item):
        """Put a history item on the clipboard and move it to the top of its group."""
        if not item:
            return False

        item_type = item.get("type")
        copied = False

        if item_type == "text":
            self.is_self_copying = True
            copied = self.backend.set_text(item["data"])

        elif item_type == "image":
            try:
                pixbuf = self.store.image_for_copy(item)
                if pixbuf is not None:
                    self.is_self_copying = True
                    copied = self.backend.set_image(pixbuf)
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
            copied = self.set_files(item["data"])

        if copied and "id" in item:
            self.promote_item(item["id"])

        return copied

    def set_files(self, file_paths):
        """Put the files that still exist on the clipboard; notify about missing ones."""
        # Each path is looked up once: a long list may be on a slow or network drive.
        available_paths, missing_paths = [], []
        for path in file_paths:
            (available_paths if os.path.exists(path) else missing_paths).append(path)

        if missing_paths:
            if available_paths:
                message = _(
                    "Only some files were added to the clipboard because some are no longer available."
                )
            elif len(missing_paths) == 1:
                message = _("The file is no longer available for copying.")
            else:
                message = _(
                    "%(count)d files are no longer available for copying."
                ) % {"count": len(missing_paths)}
            self._show_notification(_("Cinnamon Clipboard"), message)

        if not available_paths:
            self.is_self_copying = False
            return False

        self.is_self_copying = self.backend.set_files(available_paths)
        return self.is_self_copying

    def pointer_position(self):
        """On Wayland: (x, y, modifiers, work area under the pointer), or None.

        A Wayland window cannot find out where the pointer is; on X11 GDK can, so None.
        """
        pointer = getattr(self.backend, "pointer", None)
        return pointer() if pointer is not None else None

    def place_window(self, title, x, y):
        """On Wayland: move our window with this title to (x, y); False if that is not possible."""
        place = getattr(self.backend, "place_window", None)
        return place(title, x, y) if place is not None else False

    def get_focused_window(self):
        """The window that has keyboard focus now, to paste into later (see paste_to_active_window)."""
        return self.backend.focused_window()

    def paste_to_active_window(self, item_type=None, target=None):
        """Type the paste shortcut in the target window once it has focus again.

        target is the window that had focus when the quick menu opened (see
        get_focused_window). Without one, the item just stays on the clipboard.
        """
        if target is None:
            logger.debug("Paste on select skipped: no target window was recorded")
            return
        self.backend.paste(target, lambda names: self._paste_shortcut(names, item_type))

    def _paste_shortcut(self, window_names, item_type):
        """Return the shortcut that pastes item_type into a window with these class names.

        Terminals paste text with their own shortcut (Ctrl+Shift+V unless set
        otherwise in the "terminal_apps" setting), and copied files as their
        paths. Images always get Ctrl+V: terminals cannot paste them, but
        programs running in a terminal may read the image from the clipboard
        on Ctrl+V.
        """
        if item_type not in ("text", "files"):
            return "<Ctrl>v"
        entries = self.settings.get("terminal_apps") or []
        shortcut = find_paste_shortcut(window_names, entries)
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
