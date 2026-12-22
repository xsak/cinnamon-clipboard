try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk

from cinnamon_clipboard.core.settings import MENU_WIDTHS, SettingsManager
from cinnamon_clipboard.ui.menu_window import (
    LIST_MAX_SCREEN_FRACTION,
    PREVIEW_LINES,
    QuickMenuWindow,
)
from cinnamon_clipboard.ui.preferences_window import PreferencesWindow


class TestSettingsAndQuickMenu(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.temp_dir.name) / "config.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    def _make_settings(self, initial_data=None):
        with patch.object(Path, "home", return_value=Path(self.temp_dir.name)):
            if initial_data is not None:
                cfg_dir = Path(self.temp_dir.name) / ".config" / "cinnamon-clipboard"
                cfg_dir.mkdir(parents=True, exist_ok=True)
                with open(cfg_dir / "config.json", "w", encoding="utf-8") as f:
                    json.dump(initial_data, f)
            return SettingsManager()

    def _make_mock_clipboard_manager(self, settings=None, history=None):
        cm = MagicMock()
        cm.settings = settings or self._make_settings()
        cm.history = history if history is not None else [
            {"id": 1, "type": "text", "data": "first entry", "preview": "first entry", "pinned": False},
            {"id": 2, "type": "text", "data": "second entry", "preview": "second entry", "pinned": False},
            {"id": 3, "type": "text", "data": "third alpha", "preview": "third alpha", "pinned": False},
        ]
        cm.copy_item_to_system.return_value = True
        cm.uses_bridge = False  # X11 unless a test says otherwise
        return cm

    def test_settings_defaults_and_validation(self):
        settings = self._make_settings()
        self.assertTrue(settings.get("focus_first_item"))
        self.assertTrue(settings.get("paste_on_select"))
        self.assertFalse(settings.config_was_reset)

        # Valid custom values are preserved
        settings2 = self._make_settings({
            "focus_first_item": False,
            "paste_on_select": False,
        })
        self.assertFalse(settings2.get("focus_first_item"))
        self.assertFalse(settings2.get("paste_on_select"))
        self.assertFalse(settings2.config_was_reset)

        # Invalid non-boolean values trigger reset to defaults
        settings3 = self._make_settings({
            "focus_first_item": "invalid",
        })
        self.assertTrue(settings3.config_was_reset)
        self.assertTrue(settings3.get("focus_first_item"))

    def test_invalid_menu_width_keeps_other_settings(self):
        settings = self._make_settings({"menu_width": 9999, "paste_on_select": False})
        self.assertFalse(settings.config_was_reset)
        self.assertEqual(settings.get("menu_width"), MENU_WIDTHS[0])
        self.assertFalse(settings.get("paste_on_select"))

    def test_open_focuses_and_selects_first_item_by_default(self):
        cm = self._make_mock_clipboard_manager()
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        selected = menu.list_box.get_selected_row()
        self.assertIsNotNone(selected)
        self.assertEqual(selected.item_data["id"], 1)
        self.assertEqual(menu.get_focus(), selected)
        menu.destroy()

    def test_open_focuses_search_when_focus_first_item_disabled(self):
        settings = self._make_settings({"focus_first_item": False})
        cm = self._make_mock_clipboard_manager(settings=settings)
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        selected = menu.list_box.get_selected_row()
        self.assertIsNotNone(selected)
        self.assertEqual(selected.item_data["id"], 1)
        self.assertEqual(menu.get_focus(), menu.search_entry)
        menu.destroy()

    def test_enter_activates_first_item_and_triggers_auto_paste(self):
        cm = self._make_mock_clipboard_manager()
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        event.keyval = Gdk.KEY_Return
        event.state = Gdk.ModifierType(0)

        handled = menu._on_key_press(menu, event)
        self.assertTrue(handled)
        cm.copy_item_to_system.assert_called_once_with(cm.history[0])
        cm.paste_to_active_window.assert_called_once()
        self.assertEqual(cm.paste_to_active_window.call_args.kwargs.get("item_type"), "text")
        menu.destroy()

    def test_item_is_copied_before_the_menu_hides(self):
        # Without the bridge, Wayland only lets a focused window set the clipboard.
        cm = self._make_mock_clipboard_manager()
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()
        order = []
        cm.copy_item_to_system.side_effect = lambda item: order.append(("copy", menu.get_visible())) or True
        cm.paste_to_active_window.side_effect = lambda **kw: order.append(("paste", menu.get_visible()))

        menu._on_row_activated(menu.list_box, menu._get_visible_rows()[0])

        self.assertEqual(order, [("copy", True), ("paste", False)])
        menu.destroy()

    def test_auto_paste_targets_window_focused_before_menu_opened(self):
        cm = self._make_mock_clipboard_manager()
        cm.get_focused_window.return_value = 4242
        menu = QuickMenuWindow(cm)
        menu.toggle_window()

        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        event.keyval = Gdk.KEY_Return
        event.state = Gdk.ModifierType(0)

        menu._on_key_press(menu, event)
        self.assertEqual(cm.paste_to_active_window.call_args.kwargs.get("target"), 4242)
        menu.destroy()

    def test_list_height_scales_with_screen(self):
        cm = self._make_mock_clipboard_manager()
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        screen_height = Gdk.Screen.get_default().get_monitor_geometry(0).height
        self.assertEqual(
            menu.scrolled.get_max_content_height(),
            int(screen_height * LIST_MAX_SCREEN_FRACTION),
        )
        menu.destroy()

    def test_menu_width_follows_setting(self):
        settings = self._make_settings()
        cm = self._make_mock_clipboard_manager(settings=settings)
        menu = QuickMenuWindow(cm)
        # Wide first, then narrower again, as when the setting is changed later.
        for width in (MENU_WIDTHS[2], MENU_WIDTHS[1], MENU_WIDTHS[0]):
            settings.set("menu_width", width)
            menu.refresh_and_show()
            self.assertEqual(menu.get_preferred_width()[0], width)
        menu.destroy()

    def test_menu_is_centred_on_panel_icon_at_its_real_width(self):
        settings = self._make_settings({"menu_width": MENU_WIDTHS[2]})
        cm = self._make_mock_clipboard_manager(settings=settings)
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        menu.panel_position = Gtk.PositionType.BOTTOM
        menu.panel_x = 800
        menu.panel_y = 1000
        with patch.object(menu, "move") as move:
            menu._update_position()
        self.assertEqual(move.call_args.args[0], 800 - MENU_WIDTHS[2] // 2)
        menu.destroy()

    def _open_at_pointer(self, pointer, area=(0, 0, 1920, 1040)):
        """Open the menu with the shortcut, with the pointer and work area given."""
        menu = QuickMenuWindow(self._make_mock_clipboard_manager())
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = area
        monitor = MagicMock(get_workarea=MagicMock(return_value=rect), get_geometry=MagicMock(return_value=rect))
        self.addCleanup(menu.destroy)
        with patch.object(menu, "_pointer_position", return_value=pointer), \
                patch.object(menu, "_monitor", return_value=monitor), \
                patch.object(menu, "move") as move:
            menu.toggle_window(at_pointer=True)
        width = menu.get_allocated_width()
        height = menu.get_preferred_height()[1]
        return menu, monitor, move.call_args.args, width, height

    def _open_at_pointer_on_wayland(self, pointer, area):
        """Open the menu with the shortcut on Wayland, where the bridge places it."""
        cm = self._make_mock_clipboard_manager()
        cm.uses_bridge = True
        cm.pointer_position.return_value = (*pointer, 0, area)
        menu = QuickMenuWindow(cm)
        self.addCleanup(menu.destroy)
        menu.toggle_window(at_pointer=True)
        return menu, cm

    def test_wayland_menu_is_placed_by_the_bridge_at_the_pointer(self):
        menu, cm = self._open_at_pointer_on_wayland((500, 300), (0, 0, 1920, 1040))
        title, x, y = cm.place_window.call_args.args
        self.assertEqual((title, x, y), (menu.get_title(), 500, 300))

    def test_wayland_menu_keeps_to_the_work_area_the_bridge_reports(self):
        # The bridge knows the panels; GTK does not on Wayland.
        menu, cm = self._open_at_pointer_on_wayland((1900, 1035), (0, 0, 1920, 1040))
        _title, x, y = cm.place_window.call_args.args
        self.assertLessEqual(x + menu.get_allocated_width(), 1920)
        self.assertLessEqual(y + menu.get_preferred_height()[1], 1040)

    def test_wayland_menu_is_not_a_dropdown_popup(self):
        menu, _cm = self._open_at_pointer_on_wayland((500, 300), (0, 0, 1920, 1040))
        self.assertNotEqual(menu.get_type_hint(), Gdk.WindowTypeHint.DROPDOWN_MENU)
        event = Gdk.Event.new(Gdk.EventType.BUTTON_PRESS)
        event.x_root, event.y_root = 5000, 5000
        self.assertFalse(menu._on_button_press(menu, event))
        self.assertTrue(menu.get_visible())

    def test_wayland_menu_does_not_grab_the_seat(self):
        # A grab takes the keyboard focus away from the menu on Wayland, closing it.
        menu, _cm = self._open_at_pointer_on_wayland((500, 300), (0, 0, 1920, 1040))
        with patch.object(Gdk.Seat, "grab") as grab:
            self.assertFalse(menu._grab_seat())
        grab.assert_not_called()

    def test_shortcut_opens_menu_at_pointer(self):
        _menu, _monitor, position, _w, _h = self._open_at_pointer((500, 300))
        self.assertEqual(position, (500, 300))

    def test_menu_near_bottom_right_corner_opens_above_and_left_of_pointer(self):
        _menu, _monitor, position, width, height = self._open_at_pointer((1900, 1030))
        self.assertEqual(position, (1900 - width, 1030 - height))

    def test_menu_stays_inside_the_monitor_work_area(self):
        # Second monitor to the right of the first; its panel takes the top 40 px.
        area = (1920, 40, 1920, 1040)
        _menu, _monitor, (x, y), width, height = self._open_at_pointer((1925, 45), area)
        self.assertGreaterEqual(x, 1920)
        self.assertGreaterEqual(y, 40)
        self.assertLessEqual(x + width, 3840)
        self.assertLessEqual(y + height, 1080)

    def test_menu_does_not_follow_pointer_after_opening(self):
        menu, monitor, position, _w, _h = self._open_at_pointer((500, 300))
        with patch.object(menu, "_pointer_position", return_value=(1200, 900)), \
                patch.object(menu, "_monitor", return_value=monitor), \
                patch.object(menu, "move") as move:
            menu._update_position()  # as when an item is expanded
        self.assertEqual(move.call_args.args, position)

    def test_tray_click_after_shortcut_opens_next_to_panel_icon(self):
        menu, _monitor, _position, _w, _h = self._open_at_pointer((500, 300))
        menu.hide()
        menu.panel_position = Gtk.PositionType.BOTTOM
        menu.panel_x = 800
        menu.panel_y = 1000
        with patch.object(menu, "move") as move:
            menu.toggle_window()
        self.assertIsNone(menu._pointer_anchor)
        self.assertEqual(move.call_args.args[0], 800 - menu.get_allocated_width() // 2)

    def test_long_text_preview_is_limited_and_expandable(self):
        long_text = "word " * 200
        history = [
            {"id": 1, "type": "text", "data": long_text, "preview": long_text, "pinned": False},
            {"id": 2, "type": "text", "data": "short", "preview": "short", "pinned": False},
        ]
        cm = self._make_mock_clipboard_manager(history=history)
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        def expand_buttons(row):
            return [
                child for child in row.get_child().get_children()
                if isinstance(child, Gtk.Button)
                and child.get_tooltip_text() == "Show full content"
            ]

        long_row, short_row = menu.list_box.get_children()
        self.assertEqual(len(expand_buttons(long_row)), 1)
        self.assertEqual(expand_buttons(short_row), [])

        label = next(
            child for child in long_row.get_child().get_children()[-1].get_children()
            if isinstance(child, Gtk.Label)
        )
        self.assertEqual(label.get_lines(), PREVIEW_LINES)

        expand_buttons(long_row)[0].clicked()
        self.assertEqual(label.get_lines(), -1)
        self.assertEqual(label.get_text(), long_text.strip())
        menu.destroy()

    def test_pause_button_toggles_history_recording(self):
        cm = self._make_mock_clipboard_manager()
        menu = QuickMenuWindow(cm)
        self.assertFalse(menu.btn_pause.get_active())

        menu.btn_pause.set_active(True)
        cm.set_history_paused.assert_called_with(True)

        cm.settings.set("enable_history", False)
        menu._sync_pause_button()
        self.assertTrue(menu.btn_pause.get_active())

        menu.btn_pause.set_active(False)
        cm.set_history_paused.assert_called_with(False)
        menu.destroy()

    def test_enter_copies_without_auto_paste_when_disabled(self):
        settings = self._make_settings({"paste_on_select": False})
        cm = self._make_mock_clipboard_manager(settings=settings)
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        event.keyval = Gdk.KEY_Return
        event.state = Gdk.ModifierType(0)

        handled = menu._on_key_press(menu, event)
        self.assertTrue(handled)
        cm.copy_item_to_system.assert_called_once_with(cm.history[0])
        cm.paste_to_active_window.assert_not_called()
        menu.destroy()

    def test_arrow_navigation_and_type_to_search(self):
        cm = self._make_mock_clipboard_manager()
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        # Press Down to select the second item
        down_event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        down_event.keyval = Gdk.KEY_Down
        down_event.state = Gdk.ModifierType(0)
        self.assertTrue(menu._on_key_press(menu, down_event))
        self.assertEqual(menu.list_box.get_selected_row().item_data["id"], 2)

        # Type 'a' while row is focused -> redirects to search_entry and selects first matching item ("third alpha")
        type_event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        type_event.keyval = Gdk.KEY_a
        type_event.state = Gdk.ModifierType(0)
        self.assertTrue(menu._on_key_press(menu, type_event))
        self.assertEqual(menu.search_entry.get_text(), "a")
        self.assertEqual(menu.list_box.get_selected_row().item_data["id"], 3)

        # Press Enter to activate filtered match
        enter_event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        enter_event.keyval = Gdk.KEY_Return
        enter_event.state = Gdk.ModifierType(0)
        self.assertTrue(menu._on_key_press(menu, enter_event))
        cm.copy_item_to_system.assert_called_once_with(cm.history[2])
        menu.destroy()

    def test_search_looks_at_each_item_once_per_query(self):
        cm = self._make_mock_clipboard_manager()
        menu = QuickMenuWindow(cm)
        menu.refresh_and_show()

        from cinnamon_clipboard.ui import menu_window
        real = menu_window.item_matches
        with patch.object(menu_window, "item_matches", side_effect=real) as matches:
            menu.search_entry.set_text("alpha")
            self.assertEqual(matches.call_count, len(cm.history))
            self.assertEqual(menu.list_box.get_selected_row().item_data["id"], 3)

            menu.search_entry.set_text("")
            self.assertEqual(matches.call_count, 2 * len(cm.history))
        self.assertEqual(len(menu._get_visible_rows()), 3)
        menu.destroy()

    def test_preferences_window_saves_new_options(self):
        settings = self._make_settings()
        cm = self._make_mock_clipboard_manager(settings=settings)
        prefs = PreferencesWindow(settings, cm)

        self.assertTrue(prefs.switch_focus_first.get_active())
        self.assertTrue(prefs.switch_paste_select.get_active())

        self.assertEqual(prefs.combo_menu_width.get_active_id(), str(MENU_WIDTHS[0]))

        prefs.switch_focus_first.set_active(False)
        prefs.switch_paste_select.set_active(False)
        prefs.combo_menu_width.set_active_id(str(MENU_WIDTHS[1]))
        prefs._on_save_clicked(None)

        self.assertFalse(settings.get("focus_first_item"))
        self.assertFalse(settings.get("paste_on_select"))
        self.assertEqual(settings.get("menu_width"), MENU_WIDTHS[1])


if __name__ == "__main__":
    unittest.main()
