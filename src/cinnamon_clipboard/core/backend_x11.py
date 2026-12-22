"""The clipboard backend for X11 sessions: GTK's clipboard, python-xlib and XTEST."""

import logging

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GLib", "2.0")

from gi.repository import Gdk, GLib, Gtk
from Xlib import XK, X
from Xlib.ext import xtest

from .file_lists import FILE_READ_ORDER, FILE_TARGETS, paths_from_file_list
from .terminals import parse_shortcut, window_class_names
from .x11_file_clipboard import X11FileClipboard

logger = logging.getLogger(__name__)

# Keys the user may still hold after choosing an item; the paste waits for them.
HELD_KEYSYMS = (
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

PASTE_RETRIES = 20
PASTE_RETRY_MS = 25
PASTE_FIRST_TRY_MS = 80


def wm_class_names(win):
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


def toplevel_xid(win):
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


def shortcut_keycodes(disp, shortcut):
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


class X11Backend:
    """Reads and writes the clipboard, identifies windows and types the paste shortcut on X11.

    Windows are identified by their top-level X11 window id.
    """

    kind = "x11"

    def __init__(self, clipboard=None, file_clipboard=None):
        self.clipboard = clipboard if clipboard is not None else Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        self.file_clipboard = file_clipboard if file_clipboard is not None else X11FileClipboard()

    @property
    def display(self):
        return self.file_clipboard.display

    # ---- watching and reading ---------------------------------------------------

    def connect(self, on_change):
        """Call on_change() whenever the clipboard owner changes."""
        self.clipboard.connect("owner-change", lambda _clipboard, _event: on_change())

    def change_is_own(self):
        """None: on X11 the manager tracks its own copies (is_self_copying)."""
        return None  # noqa: RET501 - None means "cannot tell", unlike True or False

    def image_available(self):
        return self.clipboard.wait_is_image_available()

    def is_secret(self):
        """Whether the owning application marks the content as secret.

        A hint that is offered but cannot be read, or is empty, counts as secret:
        better a copy not recorded than a password recorded.
        """
        try:
            target = Gdk.Atom.intern("x-kde-passwordManagerHint", False)
            selection_data = self.clipboard.wait_for_contents(target)
            if not selection_data:
                # Usually not offered; asked only now, as most copies have no hint.
                if self.clipboard.wait_is_target_available(target):
                    logger.info("Not recording a copy whose password manager hint cannot be read")
                    return True
                return False
            value = (selection_data.get_data() or b"").decode("utf-8", errors="ignore").strip().lower()
            if not value:
                logger.info("Not recording a copy whose password manager hint is empty")
                return True
            return value == "secret"
        except Exception:
            return False

    def source_app_names(self):
        """Window class names of the clipboard owner and of the focused window.

        Cinnamon's clipboard daemon (csd-clipboard) usually takes over the clipboard right after
        an application copies, so the focused window counts as well as the owner window.
        """
        try:
            disp = self.display
            owner = disp.get_selection_owner(disp.intern_atom("CLIPBOARD"))
            names = wm_class_names(owner)
            names |= wm_class_names(disp.get_input_focus().focus)
        except Exception as e:
            logger.debug("Could not identify the clipboard source application: %s", e)
            return set()
        return names

    def offers_files(self):
        """Whether the clipboard offers a file list."""
        res = self.clipboard.wait_for_targets()
        if not res:
            return False
        targets = res[1] if isinstance(res, tuple) and len(res) == 2 else res
        target_names = []
        if isinstance(targets, (list, tuple)):
            for target in targets:
                if hasattr(target, "name"):
                    target_names.append(target.name())
                elif isinstance(target, Gdk.Atom):
                    target_names.append(Gdk.Atom.name(target))
        return any(name in target_names for name in FILE_TARGETS)

    def read_files(self, max_files=None):
        """The local paths of the copied files that exist, or None (TooManyFiles over max_files)."""
        selection_data = None
        for target in FILE_READ_ORDER:
            selection_data = self.clipboard.wait_for_contents(Gdk.Atom.intern(target, False))
            if selection_data and selection_data.get_data():
                break
        if not selection_data:
            return None
        return paths_from_file_list(selection_data.get_data(), max_files)

    def read_image(self, max_pixels=None):
        """The clipboard image, or None. GTK decodes it whole: max_pixels is checked later."""
        return self.clipboard.wait_for_image()

    def read_text(self):
        return self.clipboard.wait_for_text()

    # ---- writing -----------------------------------------------------------------

    def set_text(self, text):
        self.clipboard.set_text(text, -1)
        return True

    def set_image(self, pixbuf):
        self.clipboard.set_image(pixbuf)
        return True

    def set_files(self, paths):
        """Own the clipboard with a file list; False if that failed."""
        try:
            if self.file_clipboard.set_files(paths):
                return True
            logger.error("X11 file clipboard failed to acquire ownership.")
        except Exception as e:
            logger.error("X11 file clipboard error: %s", e)
        return False

    # ---- windows and pasting -------------------------------------------------------

    def focused_window(self):
        """The top-level window that has keyboard focus, or None."""
        try:
            return toplevel_xid(self.display.get_input_focus().focus)
        except Exception:
            return None

    def paste(self, target, shortcut_for):
        """Type a paste shortcut in the target window once it has focus again.

        target is the window that had focus when the quick menu opened. The keys are
        sent only once that window has focus again and no key is held; otherwise the
        paste is cancelled and the item just stays on the clipboard. shortcut_for(names)
        gets the focused window's class names and returns the shortcut to type.
        """
        state = {"retries": 0}

        def try_paste():
            try:
                disp = self.display
                keymap = disp.query_keymap()
                keys_held = False
                for keysym in HELD_KEYSYMS:
                    keycode = disp.keysym_to_keycode(keysym)
                    if keycode and (keymap[keycode >> 3] & (1 << (keycode & 7))):
                        keys_held = True
                        break

                focus = disp.get_input_focus().focus
                if keys_held or toplevel_xid(focus) != target:
                    if state["retries"] < PASTE_RETRIES:
                        state["retries"] += 1
                        GLib.timeout_add(PASTE_RETRY_MS, try_paste)
                    else:
                        logger.debug(
                            "Paste on select cancelled: focus did not return to the target window"
                        )
                    return False

                try:
                    names = wm_class_names(disp.get_input_focus().focus)
                except Exception:
                    names = set()
                shortcut = shortcut_for(names)
                keycodes = shortcut_keycodes(disp, shortcut)
                if keycodes is None:
                    logger.warning("Cannot type the paste shortcut %r; using Ctrl+V", shortcut)
                    keycodes = shortcut_keycodes(disp, "<Ctrl>v")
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

        GLib.timeout_add(PASTE_FIRST_TRY_MS, try_paste)
