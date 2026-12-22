"""Copied file lists on the clipboard, shared by the X11 and the bridge backends."""

import os
from urllib.parse import unquote, urlparse

# The formats that mark a copy of files.
FILE_TARGETS = ("text/uri-list", "x-special/gnome-copied-files", "x-special/mate-copied-files")

# The order in which they are read: the file managers' own formats first.
FILE_READ_ORDER = ("x-special/mate-copied-files", "x-special/gnome-copied-files", "text/uri-list")


class TooManyFiles(Exception):
    """A copied file list with more files than the history takes.

    at_least: the list was too long to read whole, and count files are only
    the ones read.
    """

    def __init__(self, count, at_least=False):
        super().__init__(f"{'at least ' if at_least else ''}{count} files")
        self.count = count
        self.at_least = at_least


def paths_from_file_list(data, max_files=None):
    """The local paths in a copied file list (bytes) that exist, or None.

    Raises TooManyFiles for a list of more than max_files files, before any
    of them is looked up on disk.
    """
    if not data:
        return None
    if max_files is not None:
        count = data.count(b"file://")
        if count > max_files:
            raise TooManyFiles(count)
    paths = []
    for line in data.decode("utf-8", errors="ignore").splitlines():
        line = line.strip()
        # gnome-copied-files starts with "copy" or "cut"; uri-list may have comments.
        if line.startswith("file://"):
            path = unquote(urlparse(line).path)
            if os.path.exists(path):
                paths.append(path)
    return paths or None
