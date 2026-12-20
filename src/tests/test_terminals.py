try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import unittest

from cinnamon_clipboard.core.terminals import (
    DEFAULT_PASTE_SHORTCUT,
    find_paste_shortcut,
    is_valid_shortcut,
    parse_shortcut,
    parse_terminal_apps,
    window_class_names,
)


class TestWindowClassNames(unittest.TestCase):
    def test_names_are_lower_case(self):
        self.assertEqual(window_class_names(["Alacritty"]), {"alacritty"})

    def test_dotted_names_also_give_their_last_part(self):
        self.assertEqual(
            window_class_names(["org.wezfurlong.wezterm", "com.mitchellh.ghostty"]),
            {"org.wezfurlong.wezterm", "wezterm", "com.mitchellh.ghostty", "ghostty"},
        )


class TestParseTerminalApps(unittest.TestCase):
    def test_names_and_shortcuts_are_cleaned(self):
        entries, invalid = parse_terminal_apps(
            " Alacritty, kitty = <Ctrl><Super>v ,, ALACRITTY, xterm=<Shift>Insert "
        )
        self.assertEqual(entries, ["alacritty", "kitty=<Ctrl><Super>v", "xterm=<Shift>Insert"])
        self.assertEqual(invalid, [])

    def test_invalid_shortcuts_are_reported(self):
        entries, invalid = parse_terminal_apps("alacritty, kitty=<Ctrl>, foot=")
        self.assertEqual(entries, ["alacritty"])
        self.assertEqual(invalid, ["kitty=<Ctrl>", "foot="])

    def test_empty_text_gives_no_entries(self):
        self.assertEqual(parse_terminal_apps(" , "), ([], []))


class TestFindPasteShortcut(unittest.TestCase):
    ENTRIES = ("alacritty", "kitty=<Ctrl><Super>v")

    def test_entry_without_shortcut_uses_the_default(self):
        self.assertEqual(
            find_paste_shortcut({"alacritty"}, self.ENTRIES), DEFAULT_PASTE_SHORTCUT
        )

    def test_entry_with_shortcut(self):
        self.assertEqual(find_paste_shortcut({"kitty"}, self.ENTRIES), "<Ctrl><Super>v")

    def test_no_match(self):
        self.assertIsNone(find_paste_shortcut({"gedit"}, self.ENTRIES))


class TestParseShortcut(unittest.TestCase):
    def test_modifiers_are_listed_in_typing_order(self):
        keyval, modifiers = parse_shortcut("<Super><Ctrl>v")
        self.assertEqual(keyval, ord("v"))
        self.assertEqual(modifiers, ["Control", "Super"])

    def test_accepted_shortcuts(self):
        for shortcut in ("<Ctrl>v", "<Primary>v", "<Ctrl><Shift>v", "<Shift>Insert",
                         "<Ctrl><Alt>Insert", "<Mod4>v"):
            with self.subTest(shortcut=shortcut):
                self.assertTrue(is_valid_shortcut(shortcut))

    def test_rejected_shortcuts(self):
        # No key, no modifier, or a modifier the app cannot type.
        for shortcut in ("", "<Ctrl>", "v", "Insert", "<Meta>v", "<Hyper>v", "<Ctrl><Meta>v"):
            with self.subTest(shortcut=shortcut):
                self.assertFalse(is_valid_shortcut(shortcut))

    def test_terminal_list_reports_shortcuts_that_cannot_be_typed(self):
        entries, invalid = parse_terminal_apps("alacritty, kitty=<Meta>v, foot=v")
        self.assertEqual(entries, ["alacritty"])
        self.assertEqual(invalid, ["kitty=<Meta>v", "foot=v"])


if __name__ == "__main__":
    unittest.main()
