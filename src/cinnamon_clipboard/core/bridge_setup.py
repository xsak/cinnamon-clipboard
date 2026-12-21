"""Installing, enabling and updating the bridge extension (Wayland only).

The .deb installs the extension for every user in /usr/share/cinnamon/extensions; a
source or pip install carries it inside the Python package and copies it to the
user's extension folder. Cinnamon loads the user's copy first, so an older user copy
would hide a newer system one: it is replaced. Enabling it is the user's choice
(see app.py); Cinnamon then starts it at once.
"""

import json
import logging
import shutil
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")

from gi.repository import Gio, GLib

from .bridge import EXTENSION_UUID, parse_version

logger = logging.getLogger(__name__)

BUNDLED_DIR = Path(__file__).resolve().parent.parent / "data" / EXTENSION_UUID
SYSTEM_DIR = Path("/usr/share/cinnamon/extensions") / EXTENSION_UUID
ENABLED_KEY = "enabled-extensions"


def user_dir():
    return Path(GLib.get_user_data_dir()) / "cinnamon" / "extensions" / EXTENSION_UUID


def extension_version(directory):
    """The version in an extension folder's metadata.json, or None."""
    try:
        metadata = json.loads((Path(directory) / "metadata.json").read_text())
    except (OSError, ValueError):
        return None
    if metadata.get("uuid") != EXTENSION_UUID:
        return None
    return parse_version(metadata.get("version"))


class BridgeSetup:
    """What Cinnamon has of the bridge extension, and the steps to make it usable."""

    def __init__(self, cinnamon_settings=None, bundled=BUNDLED_DIR, system=SYSTEM_DIR, user=None):
        if cinnamon_settings is None:
            source = Gio.SettingsSchemaSource.get_default()
            if source is not None and source.lookup("org.cinnamon", True) is not None:
                cinnamon_settings = Gio.Settings.new("org.cinnamon")
        self.settings = cinnamon_settings
        self.bundled = Path(bundled)
        self.system = Path(system)
        self.user = Path(user) if user is not None else user_dir()

    @property
    def on_cinnamon(self):
        return self.settings is not None

    def installed_version(self):
        """The version Cinnamon loads: the user's copy if there is one, else the system one."""
        if self.user.exists():
            return extension_version(self.user)
        return extension_version(self.system)

    def is_enabled(self):
        return self.on_cinnamon and EXTENSION_UUID in self.settings.get_strv(ENABLED_KEY)

    def install(self):
        """Make the newest copy the one Cinnamon loads; True if files were changed.

        Without a system copy, or with an older one, the app's own copy is installed
        for this user. An older copy of the user's would hide a newer system one:
        it is removed then, or replaced by the app's copy if that is newer still.
        """
        bundled = extension_version(self.bundled)
        system = extension_version(self.system)
        newest = max((v for v in (bundled, system) if v is not None), default=None)
        if newest is None:
            return False
        current = extension_version(self.user) if self.user.exists() else None
        if self.user.exists():
            if current is not None and current >= newest:
                return False
        elif system is not None and system >= newest:
            return False
        try:
            if self.user.exists():
                shutil.rmtree(self.user)
            if system is not None and system >= newest:
                logger.info("Removed an older copy of the Cinnamon Clipboard extension from %s", self.user)
                return True
            shutil.copytree(self.bundled, self.user)
        except OSError as e:
            logger.error("Could not install the Cinnamon Clipboard extension: %s", e)
            return False
        logger.info("Installed the Cinnamon Clipboard extension %s in %s",
                    ".".join(map(str, newest)), self.user)
        return True

    def enable(self):
        """Add the extension to Cinnamon's enabled extensions; Cinnamon starts it at once."""
        if not self.on_cinnamon:
            return False
        enabled = list(self.settings.get_strv(ENABLED_KEY))
        if EXTENSION_UUID not in enabled:
            self.settings.set_strv(ENABLED_KEY, [*enabled, EXTENSION_UUID])
            Gio.Settings.sync()
            logger.info("Enabled the Cinnamon Clipboard extension")
        return True


def reload_extension(bus=None):
    """Make Cinnamon load the extension's files again, as after an update; False on failure."""
    try:
        bus = bus if bus is not None else Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            "org.Cinnamon", "/org/Cinnamon", "org.Cinnamon", "ReloadXlet",
            GLib.Variant("(ss)", (EXTENSION_UUID, "EXTENSION")), None,
            Gio.DBusCallFlags.NONE, 10000, None,
        )
        return True
    except GLib.Error as e:
        logger.warning("Could not reload the Cinnamon Clipboard extension: %s", e.message)
        return False
