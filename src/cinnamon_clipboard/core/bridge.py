"""D-Bus client of the Cinnamon Clipboard bridge, a Cinnamon extension.

On Wayland an ordinary application can neither watch the clipboard nor type keys.
The bridge does both from inside Cinnamon and offers them on the session bus; see
prototype/README.md for its interface.
"""

import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")

from gi.repository import Gio, GLib

logger = logging.getLogger(__name__)

BUS_NAME = "io.github.xsak.CinnamonClipboard.Bridge"
OBJECT_PATH = "/io/github/xsak/CinnamonClipboard/Bridge"
INTERFACE = "io.github.xsak.CinnamonClipboard.Bridge1"
EXTENSION_UUID = "cinnamon-clipboard-bridge@xsak"
# The bridge runs inside Cinnamon, which owns this name.
CINNAMON_BUS_NAME = "org.Cinnamon"
# The bridge's file folder (FILE_DIR in extension.js), inside the user's runtime folder.
FILE_DIR_NAME = "cinnamon-clipboard-bridge"
# D-Bus names of the bridge errors the app acts on.
ERROR_NAME = "io.github.xsak.CinnamonClipboard.Bridge.Error"
CLIPBOARD_CHANGED_ERROR = ERROR_NAME + ".ClipboardChanged"
FOCUS_CHANGED_ERROR = ERROR_NAME + ".FocusChanged"

# The oldest bridge this version of the app works with (ClipboardChanged without
# content, ReadToFile with a serial, SendKeys with a window id).
MIN_BRIDGE_VERSION = (0, 8)

# ClipboardChanged: mimetypes, own, status, serial, source window.
CHANGE_SIGNATURE = "(asbsuas)"

CALL_TIMEOUT_MS = 5000
# The bridge gives up on a read after 10 s itself.
READ_TIMEOUT_MS = 15000


@dataclass(frozen=True)
class BridgeChange:
    """One ClipboardChanged signal: the new formats, never the content.

    status is "ok" or "cleared". own is true for changes the bridge made itself,
    that is, copies of history items. source is the focused window when the change
    was made, in the form of BridgeClient.focused_window(), or () if none.
    """

    mimes: tuple
    own: bool
    status: str
    serial: int
    source: tuple = ()


def remote_error(error):
    """The D-Bus name of a bridge error (a GLib.Error), or None."""
    try:
        return Gio.DBusError.get_remote_error(error)
    except (TypeError, GLib.Error):
        return None


def expected_file_dir():
    return Path(GLib.get_user_runtime_dir()) / FILE_DIR_NAME


def check_file_dir(reported):
    """The bridge's file folder as a Path, created if missing; raises ValueError if it is not
    the expected one: a real folder of this user's, readable by no one else.

    The app writes clipboard images into it and reads clipboard content from it.
    """
    path = expected_file_dir()
    if not reported or Path(reported) != path:
        raise ValueError(f"reports the file folder {reported!r} instead of {str(path)!r}")
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        # O_NOFOLLOW: a link put there is refused, not followed.
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise ValueError(f"has an unusable file folder {str(path)!r} ({e.strerror})") from e
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError(f"has a file folder {str(path)!r} that belongs to someone else")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return path


def parse_version(text):
    """"0.6" -> (0, 6); None if it is not a dotted number."""
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return None


class BridgeClient:
    """Calls the bridge and follows whether it is running.

    on_change(BridgeChange) is called for every clipboard change and
    on_availability(available) whenever the bridge starts or stops being usable.
    """

    def __init__(self, bus=None):
        self.bus = bus if bus is not None else Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.on_change = None
        self.on_availability = None
        self.available = False
        self.version = None
        self.file_dir = None
        # Why the bridge cannot be used, for the log and the notification.
        self.problem = "not running"
        # Running, but older than this app needs (Cinnamon still runs it after an update).
        self.outdated = False
        # The unique bus name of the bridge once it is known to run in Cinnamon: calls go
        # there, and signals are taken only from there.
        self._owner = None
        self._reload_tried = False
        self._subscription = self.bus.signal_subscribe(
            BUS_NAME, INTERFACE, "ClipboardChanged", OBJECT_PATH, None,
            Gio.DBusSignalFlags.NONE, self._on_signal,
        )
        self._watch = Gio.bus_watch_name_on_connection(
            self.bus, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            self._on_name_appeared, self._on_name_vanished,
        )

    def close(self):
        if self._watch:
            Gio.bus_unwatch_name(self._watch)
            self._watch = 0
        if self._subscription:
            self.bus.signal_unsubscribe(self._subscription)
            self._subscription = 0

    # ---- availability ----------------------------------------------------------------

    def _on_name_appeared(self, _bus, _name, owner):
        # Any program may take the bridge's name, for example while the extension is
        # off: only the one inside Cinnamon is trusted with the clipboard.
        self._owner = None
        cinnamon = self._name_owner(CINNAMON_BUS_NAME)
        if owner != cinnamon:
            self._set_available(False, f"name is owned by {owner}, not by Cinnamon ({cinnamon})")
            return
        self._owner = owner
        try:
            info = json.loads(self.call("Info")[0])
        except (GLib.Error, ValueError, IndexError) as e:
            self._set_available(False, f"does not answer ({e})")
            return
        self.version = parse_version(info.get("bridge"))
        self.outdated = self.version is None or self.version < MIN_BRIDGE_VERSION
        if self.outdated:
            wanted = ".".join(map(str, MIN_BRIDGE_VERSION))
            self._set_available(False, f"is version {info.get('bridge')}, {wanted} or later is needed")
            self._reload_if_updated()
            return
        try:
            self.file_dir = str(check_file_dir(info.get("file_dir")))
        except ValueError as e:
            self.file_dir = None
            self._set_available(False, str(e))
            return
        self._set_available(True, "")

    def _name_owner(self, name):
        """The unique bus name that owns name, or None."""
        try:
            return self.bus.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner",
                GLib.Variant("(s)", (name,)), GLib.VariantType("(s)"), Gio.DBusCallFlags.NONE,
                CALL_TIMEOUT_MS, None,
            ).unpack()[0]
        except GLib.Error:
            return None

    def _reload_if_updated(self):
        """After an update Cinnamon runs the old code until it reloads the extension."""
        if self._reload_tried:
            return
        self._reload_tried = True
        from .bridge_setup import BridgeSetup, reload_extension

        installed = BridgeSetup().installed_version()
        if installed is not None and installed >= MIN_BRIDGE_VERSION:
            logger.info("Reloading the Cinnamon Clipboard extension, updated to %s",
                        ".".join(map(str, installed)))
            reload_extension(self.bus)

    def _on_name_vanished(self, _bus, _name):
        self._owner = None
        self.file_dir = None
        self.version = None
        self.outdated = False
        self._set_available(False, "not running")

    def _set_available(self, available, problem):
        changed = available != self.available
        self.available = available
        self.problem = problem
        if available:
            logger.info("Cinnamon Clipboard bridge %s is running", ".".join(map(str, self.version)))
        elif changed or problem != "not running":
            logger.warning("Cinnamon Clipboard bridge %s", problem)
        if changed and self.on_availability is not None:
            self.on_availability(available)

    # ---- signal ----------------------------------------------------------------------

    def _on_signal(self, _bus, sender, _path, _interface, _signal, params):
        if sender is None or sender != self._owner:
            return  # not from the bridge checked in _on_name_appeared
        # An older bridge's signal also has five values, one of them the text.
        if params.get_type_string() != CHANGE_SIGNATURE:
            logger.warning("Unexpected ClipboardChanged signal of type %s", params.get_type_string())
            return
        mimes, own, status, serial, source = params.unpack()
        if self.on_change is not None:
            self.on_change(BridgeChange(tuple(mimes), own, status, serial, tuple(source)))

    # ---- calls -----------------------------------------------------------------------

    def call(self, method, args=None, timeout_ms=CALL_TIMEOUT_MS):
        """Call a bridge method and return its unpacked results; raises GLib.Error.

        Only the bridge found in Cinnamon is called, by its unique bus name: another
        program that takes the bridge's name later gets no call.
        """
        if self._owner is None:
            raise GLib.Error.new_literal(Gio.io_error_quark(), "the bridge is not available",
                                         int(Gio.IOErrorEnum.NOT_CONNECTED))
        result = self.bus.call_sync(
            self._owner, OBJECT_PATH, INTERFACE, method, args, None,
            Gio.DBusCallFlags.NO_AUTO_START, timeout_ms, None,
        )
        return result.unpack() if result is not None else ()

    def set_text(self, text):
        self.call("SetText", GLib.Variant("(s)", (text,)))

    def set_content(self, mime, file_name):
        self.call("SetContent", GLib.Variant("(ss)", (mime, file_name)), READ_TIMEOUT_MS)

    def read_to_file(self, mime, file_name, max_bytes, serial=0):
        """Save one clipboard format in file_dir; returns (size, truncated).

        With the serial of a ClipboardChanged signal, fails with
        CLIPBOARD_CHANGED_ERROR if the clipboard has changed since.
        """
        size, truncated = self.call(
            "ReadToFile", GLib.Variant("(sstu)", (mime, file_name, max_bytes, serial)), READ_TIMEOUT_MS)
        return size, truncated

    def send_keys(self, accelerator, delay_ms=0, window_id=""):
        """Type accelerator; with a window id only into that window (else FOCUS_CHANGED_ERROR)."""
        self.call("SendKeys", GLib.Variant("(sus)", (accelerator, delay_ms, window_id)))

    def focused_window(self):
        """[class, class instance, "x11" or "wayland", app id, title, window id], or []."""
        return list(self.call("FocusedWindow")[0])

    def mimetypes(self):
        return list(self.call("GetMimetypes")[0])

    def pointer(self):
        """(x, y, modifiers, (x, y, width, height) of the work area under the pointer)."""
        x, y, modifiers, area_x, area_y, area_width, area_height = self.call("PointerPosition")
        return x, y, modifiers, (area_x, area_y, area_width, area_height)

    def place_window(self, title, x, y):
        """Move this process's window with this title to (x, y) and focus it, now or once shown."""
        self.call("PlaceWindow", GLib.Variant("(sii)", (title, x, y)))
