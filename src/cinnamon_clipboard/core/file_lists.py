"""Copied file lists on the clipboard, shared by the X11 and the bridge backends."""

import os
from urllib.parse import unquote, urlparse

# The formats that mark a copy of files.
FILE_TARGETS = ("text/uri-list", "x-special/gnome-copied-files", "x-special/mate-copied-files")

# The order in which they are read: the file managers' own formats first.
FILE_READ_ORDER = ("x-special/mate-copied-files", "x-special/gnome-copied-files", "text/uri-list")


def paths_from_file_list(data):
    """The local paths in a copied file list (bytes) that exist, or None."""
    if not data:
        return None
    paths = []
    for line in data.decode("utf-8", errors="ignore").splitlines():
        line = line.strip()
        # gnome-copied-files starts with "copy" or "cut"; uri-list may have comments.
        if line.startswith("file://"):
            path = unquote(urlparse(line).path)
            if os.path.exists(path):
                paths.append(path)
    return paths or None
