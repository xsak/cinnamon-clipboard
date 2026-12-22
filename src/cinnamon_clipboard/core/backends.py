"""Chooses the clipboard backend for the session: X11 directly, or the bridge on Wayland."""

import logging
import os

logger = logging.getLogger(__name__)



class ImageTooLarge(Exception):
    """A clipboard image with more pixels than the history takes, found before decoding it."""

    def __init__(self, width, height):
        super().__init__(f"{width}x{height} image")
        self.width = width
        self.height = height


# For testing: "x11" or "bridge" overrides the choice.
OVERRIDE_VARIABLE = "CINNAMON_CLIPBOARD_BACKEND"


def uses_bridge(environ=None):
    """Whether this session needs the bridge, that is, whether it is a Wayland session."""
    environ = os.environ if environ is None else environ
    override = environ.get(OVERRIDE_VARIABLE, "").strip().lower()
    if override in ("x11", "bridge"):
        return override == "bridge"
    if override:
        logger.warning("Ignoring %s=%r: use x11 or bridge", OVERRIDE_VARIABLE, override)
    if environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        return True
    return bool(environ.get("WAYLAND_DISPLAY")) and environ.get("XDG_SESSION_TYPE", "").lower() != "x11"


def create_backend(environ=None):
    if uses_bridge(environ):
        from .backend_bridge import BridgeBackend
        logger.info("Wayland session: using the Cinnamon Clipboard bridge")
        return BridgeBackend()
    from .backend_x11 import X11Backend
    return X11Backend()
