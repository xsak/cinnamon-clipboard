"""D-Bus client of the Cinnamon Clipboard bridge, a Cinnamon extension.

On Wayland an ordinary application can neither watch the clipboard nor type keys.
The bridge does both from inside Cinnamon and offers them on the session bus; see
prototype/README.md for its interface.
"""

import json
import logging
from dataclasses import dataclass

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")

from gi.repository import Gio, GLib

logger = logging.getLogger(__name__)

BUS_NAME = "io.github.xsak.CinnamonClipboard.Bridge"
OBJECT_PATH = "/io/github/xsak/CinnamonClipboard/Bridge"
INTERFACE = "io.github.xsak.CinnamonClipboard.Bridge1"
EXTENSION_UUID = "cinnamon-clipboard-bridge@xsak"

# The oldest bridge this version of the app works with (PointerPosition, PlaceWindow).
MIN_BRIDGE_VERSION = (0, 7)

CALL_TIMEOUT_MS = 5000
# The bridge gives up on a read after 10 s itself.
READ_TIMEOUT_MS = 15000


@dataclass(frozen=True)
class BridgeChange:
    """One ClipboardChanged signal: the new formats and up to 1 MiB of the text.

    status is "ok", "truncated" (the text is longer than what was sent), "no-text",
    "empty", "cleared", "timeout" or "failed: ...". own is true for changes the
    bridge made itself, that is, copies of history items.
    """

    mimes: tuple
    text: str
    own: bool
    status: str
    serial: int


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

    def _on_name_appeared(self, _bus, _name, _owner):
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
        self.file_dir = info.get("file_dir") or None
        self._set_available(True, "")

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

    def _on_signal(self, _bus, _sender, _path, _interface, _signal, params):
        try:
            mimes, text, own, status, serial = params.unpack()
        except (TypeError, ValueError):
            logger.warning("Unexpected ClipboardChanged signal: %s", params)
            return
        if self.on_change is not None:
            self.on_change(BridgeChange(tuple(mimes), text, own, status, serial))

    # ---- calls -----------------------------------------------------------------------

    def call(self, method, args=None, timeout_ms=CALL_TIMEOUT_MS):
        """Call a bridge method and return its unpacked results; raises GLib.Error."""
        result = self.bus.call_sync(
            BUS_NAME, OBJECT_PATH, INTERFACE, method, args, None,
            Gio.DBusCallFlags.NO_AUTO_START, timeout_ms, None,
        )
        return result.unpack() if result is not None else ()

    def set_text(self, text):
        self.call("SetText", GLib.Variant("(s)", (text,)))

    def set_content(self, mime, file_name):
        self.call("SetContent", GLib.Variant("(ss)", (mime, file_name)), READ_TIMEOUT_MS)

    def read_to_file(self, mime, file_name, max_bytes):
        """Save one clipboard format in file_dir; returns (size, truncated)."""
        size, truncated = self.call(
            "ReadToFile", GLib.Variant("(sst)", (mime, file_name, max_bytes)), READ_TIMEOUT_MS)
        return size, truncated

    def send_keys(self, accelerator, delay_ms=0):
        self.call("SendKeys", GLib.Variant("(su)", (accelerator, delay_ms)))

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
