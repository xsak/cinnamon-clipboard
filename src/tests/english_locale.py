"""Run the tests in English, whatever the desktop language is.

cinnamon_clipboard.i18n picks the language once, on first import, so every test
module imports this before anything from cinnamon_clipboard. That way it works
both with "python3 -m unittest discover -s src/tests -t src" (tests is a package)
and without -t (each test module is imported on its own).
"""

import locale
import os

os.environ["LANGUAGE"] = "en"
os.environ["LC_ALL"] = "C.UTF-8"
locale.setlocale(locale.LC_ALL, "C.UTF-8")
