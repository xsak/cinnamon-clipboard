"""The clipboard backend for Wayland sessions: the bridge extension inside Cinnamon.

The bridge reports every clipboard change with its formats and the source window,
but not its content: the app decides first whether to record it, then has the bridge
read the formats it needs into files. The bridge also sets text and images, and
types the paste shortcut. Files are copied by an X11 program on Xwayland instead
(X11FileClipboard): the bridge can offer only one format per copy, a file manager
needs two, and Muffin hands an X11 copy on to Wayland windows with all its formats.

Without the bridge the app still copies history items while one of its windows has
the focus (GTK's clipboard), but records nothing and does not paste.
"""

import copy
import itertools
import logging
import os
import time
from pathlib import Path

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "3.0")

from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

from .backends import ImageTooLarge
from .bridge import (
    CLIPBOARD_CHANGED_ERROR,
    FOCUS_CHANGED_ERROR,
    BridgeClient,
    remote_error,
)
from .file_lists import (
    FILE_READ_ORDER,
    FILE_TARGETS,
    TooManyFiles,
    paths_from_file_list,
)
from .terminals import window_class_names

logger = logging.getLogger(__name__)

TEXT_MIMES = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain", "STRING")
IMAGE_MIMES = ("image/png", "image/jpeg", "image/bmp", "image/tiff", "image/gif")
SECRET_HINT = "x-kde-passwordManagerHint"

# Larger reads are given up on.
MAX_TEXT_BYTES = 64 * 1024 * 1024
MAX_IMAGE_BYTES = 256 * 1024 * 1024
MAX_FILE_LIST_BYTES = 16 * 1024 * 1024
# A large image read too early from an X11 program can come back broken (see
# prototype/DESIGN-1.4.0.md, D7): one more try after this pause.
IMAGE_RETRY_S = 0.2

PASTE_RETRIES = 20
PASTE_RETRY_MS = 25
PASTE_FIRST_TRY_MS = 80
# Clutter modifier bits the user may still hold after choosing an item: Shift,
# Control, Alt (Mod1), Mod4, Super, Hyper and Meta. Caps Lock and Num Lock are left out.
HELD_MODIFIERS = 0x1 | 0x4 | 0x8 | 0x40 | (1 << 26) | (1 << 27) | (1 << 28)


def default_file_clipboard():
    """An X11 owner for file copies on Xwayland, or None without an X11 display."""
    if not os.environ.get("DISPLAY"):
        return None
    try:
        from .x11_file_clipboard import X11FileClipboard
        return X11FileClipboard()
    except Exception as e:  # noqa: BLE001 - Xlib raises many kinds of errors
        logger.warning("Cannot copy files through Xwayland: %s", e)
        return None


class BridgeBackend:
    """Reads and writes the clipboard, identifies windows and pastes through the bridge.

    Windows are identified by the window id the bridge reports (a string).
    """

    kind = "bridge"
    # Reads wait for the application that owns the clipboard: ClipboardManager
    # makes them in a thread, on a pinned() copy.
    reads_in_background = True

    def __init__(self, client=None, file_clipboard_factory=default_file_clipboard, gtk_clipboard=None):
        self.client = client if client is not None else BridgeClient()
        self.client.on_change = self._on_bridge_change
        self._file_clipboard_factory = file_clipboard_factory
        self._file_clipboard = None
        self._file_clipboard_tried = False
        self._gtk_clipboard = gtk_clipboard
        self._latest = None
        self._on_change = None
        self._names = itertools.count()

    @property
    def available(self):
        """Whether the bridge is running; without it nothing is recorded or pasted."""
        return self.client.available

    # ---- watching and reading ---------------------------------------------------

    def connect(self, on_change):
        """Call on_change() whenever the clipboard changes."""
        self._on_change = on_change

    def _on_bridge_change(self, change):
        self._latest = change
        if self._on_change is not None:
            self._on_change()

    @property
    def _mimes(self):
        return self._latest.mimes if self._latest is not None else ()

    def pinned(self):
        """A copy that checks and reads only the change reported last, for a reader thread.

        Later changes still reach this backend but not the copy, so a run that has
        checked the password hint and the source window then reads that same
        content: the bridge refuses a read once the clipboard has changed (serial).
        The copy shares the client, which can be called from any thread; it is
        used only to read.
        """
        return copy.copy(self)

    def change_is_own(self):
        """Whether the last change was a copy of a history item made by this backend."""
        if self._latest is None:
            return False
        if self._latest.own:
            return True
        # File copies are made over X11, so the bridge does not know them as its own.
        return any(m in self._mimes for m in FILE_TARGETS) and self._owns_x11_clipboard()

    def _owns_x11_clipboard(self):
        fc = self._file_clipboard
        if fc is None:
            return False
        try:
            owner = fc.display.get_selection_owner(fc.clipboard)
            return getattr(owner, "id", owner) == fc.window.id
        except Exception:  # noqa: BLE001
            return False

    def image_available(self):
        return any(m in self._mimes for m in IMAGE_MIMES)

    def is_secret(self):
        """Whether the owning application marks the content as secret.

        A hint that is offered but cannot be read, or is empty, counts as secret:
        better a copy not recorded than a password recorded. (A GTK 4 window on
        Cinnamon 6.8's Wayland serves this format, which has no "/", empty to
        every reader.)
        """
        if SECRET_HINT not in self._mimes:
            return False
        data, _truncated = self._read_bytes(SECRET_HINT, 1024)
        value = data.decode("utf-8", errors="ignore").strip().lower() if data is not None else ""
        if not value:
            logger.info("Not recording a copy whose password manager hint cannot be read")
            return True
        return value == "secret"

    def source_app_names(self):
        """Class names of the window that had the focus when the copy was made.

        On Wayland the owner of the clipboard is not known, but only the focused
        window can copy. Without that from the bridge: the focused window now.
        """
        info = self._latest.source if self._latest is not None else ()
        if not info:
            info = self._focused_info()
        if not info:
            return set()
        return window_class_names(name for name in (info[0], info[1], info[3]) if name)

    def offers_files(self):
        return any(m in self._mimes for m in FILE_TARGETS)

    def read_files(self, max_files=None):
        """The local paths of the copied files that exist, or None.

        Raises TooManyFiles over max_files, or for a list too long to read whole.
        """
        for mime in FILE_READ_ORDER:
            if mime in self._mimes:
                data, truncated = self._read_bytes(mime, MAX_FILE_LIST_BYTES)
                if truncated:
                    raise TooManyFiles(data.count(b"file://"), at_least=True)
                paths = paths_from_file_list(data, max_files)
                if paths:
                    return paths
        return None

    def read_image(self, max_pixels=None):
        """The clipboard image, or None; raises ImageTooLarge over max_pixels before decoding it."""
        for mime in IMAGE_MIMES:
            if mime not in self._mimes:
                continue
            for attempt in range(2):
                if attempt:
                    time.sleep(IMAGE_RETRY_S)
                pixbuf = self._read_pixbuf(mime, max_pixels)
                if pixbuf is not None:
                    return pixbuf
            return None
        return None

    def read_text(self):
        mime = next((m for m in TEXT_MIMES if m in self._mimes), None)
        if mime is None:
            return None
        path, truncated = self._read_to_file(mime, MAX_TEXT_BYTES)
        if path is None:
            return None
        try:
            # The bridge may write past the limit before it stops: check before reading.
            if truncated or path.stat().st_size > MAX_TEXT_BYTES:
                logger.info("Not recording a text of more than %d bytes", MAX_TEXT_BYTES)
                return None
            data = path.read_bytes()
        except OSError:
            return None
        finally:
            path.unlink(missing_ok=True)
        return data.decode("utf-8", errors="replace") or None

    def _read_pixbuf(self, mime, max_pixels=None):
        path, truncated = self._read_to_file(mime, MAX_IMAGE_BYTES)
        if path is None:
            return None
        try:
            if truncated or path.stat().st_size > MAX_IMAGE_BYTES:
                logger.info("Not recording an image of more than %d bytes", MAX_IMAGE_BYTES)
                return None
            if max_pixels is not None:
                # A small file can hold a huge image: check its size before decoding it.
                image_format, width, height = GdkPixbuf.Pixbuf.get_file_info(str(path))
                if image_format is not None and width * height > max_pixels:
                    raise ImageTooLarge(width, height)
            return GdkPixbuf.Pixbuf.new_from_file(str(path))
        except (OSError, GLib.Error) as e:
            logger.debug("Could not read the clipboard image: %s", e)
            return None
        finally:
            path.unlink(missing_ok=True)

    def _read_bytes(self, mime, max_bytes):
        """(at most max_bytes of one format, whether there was more), or (None, False)."""
        path, truncated = self._read_to_file(mime, max_bytes)
        if path is None:
            return None, False
        try:
            with path.open("rb") as f:
                return f.read(max_bytes), truncated
        except OSError:
            return None, False
        finally:
            path.unlink(missing_ok=True)

    def _read_to_file(self, mime, max_bytes):
        """Have the bridge save one format in its file folder.

        Returns (path, truncated), where truncated means the format is larger than
        max_bytes and the file holds only its start; (None, False) if it failed.
        """
        if not self.available or not self.client.file_dir:
            return None, False
        name = self._file_name()
        # The content the checks were made for, not whatever came since.
        serial = self._latest.serial if self._latest is not None else 0
        try:
            _size, truncated = self.client.read_to_file(mime, name, max_bytes, serial)
        except GLib.Error as e:
            if remote_error(e) == CLIPBOARD_CHANGED_ERROR:
                logger.debug("Not reading %s: the clipboard changed since it was checked", mime)
            else:
                logger.debug("Could not read %s from the clipboard: %s", mime, e.message)
            (Path(self.client.file_dir) / name).unlink(missing_ok=True)
            return None, False
        return Path(self.client.file_dir) / name, bool(truncated)

    def _file_name(self):
        return f"app-{os.getpid()}-{next(self._names)}"

    # ---- writing -----------------------------------------------------------------

    def set_text(self, text):
        if self.available:
            try:
                self.client.set_text(text)
                return True
            except GLib.Error as e:
                logger.warning("The bridge could not set the clipboard: %s", e.message)
        return self._gtk_set(lambda clipboard: clipboard.set_text(text, -1))

    def set_image(self, pixbuf):
        if self.available and self.client.file_dir:
            path = self._private_file()
            try:
                pixbuf.savev(str(path), "png", [], [])
                self.client.set_content("image/png", path.name)
                return True
            except GLib.Error as e:
                logger.warning("The bridge could not set the clipboard image: %s", e.message)
            finally:
                path.unlink(missing_ok=True)
        return self._gtk_set(lambda clipboard: clipboard.set_image(pixbuf))

    def set_files(self, paths):
        """Own the clipboard with a file list; False if that failed."""
        fc = self._get_file_clipboard()
        if fc is not None:
            try:
                if fc.set_files(paths):
                    return True
                logger.error("Xwayland file clipboard failed to acquire ownership.")
            except Exception as e:  # noqa: BLE001
                logger.error("Xwayland file clipboard error: %s", e)
        if not (self.available and self.client.file_dir):
            return False
        # Without Xwayland: a plain list, which file managers do not paste.
        path = self._private_file()
        try:
            uris = "".join(GLib.filename_to_uri(os.path.abspath(p), None) + "\r\n" for p in paths)
            path.write_text(uris)
            self.client.set_content("text/uri-list", path.name)
            return True
        except (OSError, GLib.Error) as e:
            logger.warning("The bridge could not set the file list: %s", e)
            return False
        finally:
            path.unlink(missing_ok=True)

    def _get_file_clipboard(self):
        if not self._file_clipboard_tried:
            self._file_clipboard_tried = True
            self._file_clipboard = self._file_clipboard_factory()
        return self._file_clipboard

    def _private_file(self):
        directory = Path(self.client.file_dir)  # checked by BridgeClient
        directory.mkdir(mode=0o700, exist_ok=True)
        return directory / self._file_name()

    def _gtk_set(self, set_on):
        """Set the clipboard through GTK: on Wayland this works while our window has the focus."""
        try:
            if self._gtk_clipboard is None:
                self._gtk_clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            set_on(self._gtk_clipboard)
            self._gtk_clipboard.store()
            return True
        except Exception as e:  # noqa: BLE001
            logger.error("Could not set the clipboard: %s", e)
            return False

    # ---- windows and pasting -------------------------------------------------------

    def _focused_info(self):
        if not self.available:
            return []
        try:
            return self.client.focused_window()
        except GLib.Error as e:
            logger.debug("Could not get the focused window: %s", e.message)
            return []

    def pointer(self):
        """(x, y, modifiers, work area under the pointer), or None without the bridge."""
        if not self.available:
            return None
        try:
            return self.client.pointer()
        except GLib.Error as e:
            logger.debug("Could not get the pointer position: %s", e.message)
            return None

    def place_window(self, title, x, y):
        """Move one of our windows and focus it: a Wayland window cannot move itself."""
        if not self.available:
            return False
        try:
            self.client.place_window(title, x, y)
            return True
        except GLib.Error as e:
            logger.debug("Could not place the window %r: %s", title, e.message)
            return False

    def focused_window(self):
        """The id of the window that has keyboard focus, or None."""
        info = self._focused_info()
        return info[5] if len(info) > 5 and info[5] else None

    def paste(self, target, shortcut_for):
        """Type a paste shortcut in the target window once it has focus again.

        The same contract as X11Backend.paste, except that only held modifier keys
        are waited for: the bridge cannot tell whether Enter is still held. The
        bridge checks the focus again before each key it presses.
        """
        state = {"retries": 0}

        def try_paste():
            info = self._focused_info()
            pointer = self.pointer()
            keys_held = pointer is not None and pointer[2] & HELD_MODIFIERS
            if keys_held or len(info) <= 5 or info[5] != target:
                retry_or_give_up()
                return False
            names = window_class_names(name for name in (info[0], info[1], info[3]) if name)
            shortcut = shortcut_for(names)
            logger.debug("Pasting with %s into window %s", shortcut, target)
            try:
                self.client.send_keys(shortcut, 0, target)
            except GLib.Error as e:
                if remote_error(e) == FOCUS_CHANGED_ERROR:
                    retry_or_give_up()
                    return False
                logger.warning("Cannot type the paste shortcut %r (%s); using Ctrl+V", shortcut, e.message)
                try:
                    self.client.send_keys("<Ctrl>v", 0, target)
                except GLib.Error as e2:
                    logger.error("Failed to simulate paste: %s", e2.message)
            return False

        def retry_or_give_up():
            if state["retries"] < PASTE_RETRIES and self.available:
                state["retries"] += 1
                GLib.timeout_add(PASTE_RETRY_MS, try_paste)
            else:
                logger.debug("Paste on select cancelled: focus did not return to the target "
                             "window, or a modifier key stayed held")

        GLib.timeout_add(PASTE_FIRST_TRY_MS, try_paste)
