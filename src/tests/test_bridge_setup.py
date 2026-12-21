"""Installing and enabling the bridge extension, and the app's offer to turn it on."""

try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from cinnamon_clipboard import app as app_module
from cinnamon_clipboard.core import bridge_setup
from cinnamon_clipboard.core.bridge import EXTENSION_UUID, MIN_BRIDGE_VERSION
from cinnamon_clipboard.core.bridge_setup import (
    BUNDLED_DIR,
    BridgeSetup,
    extension_version,
)


class FakeSettings:
    def __init__(self, enabled=()):
        self.values = {"enabled-extensions": list(enabled)}

    def get_strv(self, key):
        return list(self.values[key])

    def set_strv(self, key, value):
        self.values[key] = list(value)


def write_extension(directory, version, uuid=EXTENSION_UUID):
    directory.mkdir(parents=True)
    (directory / "metadata.json").write_text(json.dumps({"uuid": uuid, "version": version}))
    (directory / "extension.js").write_text(f"// {version}\n")


class TestBundledExtension(unittest.TestCase):
    def test_the_package_carries_the_extension_the_app_needs(self):
        self.assertEqual(extension_version(BUNDLED_DIR), MIN_BRIDGE_VERSION)
        self.assertTrue((BUNDLED_DIR / "extension.js").is_file())
        metadata = json.loads((BUNDLED_DIR / "metadata.json").read_text())
        self.assertEqual(metadata["uuid"], EXTENSION_UUID)


class TestBridgeSetup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.bundled = root / "bundled" / EXTENSION_UUID
        self.system = root / "system" / EXTENSION_UUID
        self.user = root / "user" / EXTENSION_UUID
        write_extension(self.bundled, "0.7")
        self.settings = FakeSettings()

    def setup(self):
        return BridgeSetup(self.settings, bundled=self.bundled, system=self.system, user=self.user)

    def installed_text(self):
        return (self.user / "extension.js").read_text()

    def test_copied_for_the_user_without_a_system_copy(self):
        with self.assertLogs("cinnamon_clipboard.core.bridge_setup", "INFO"):
            self.assertTrue(self.setup().install())
        self.assertEqual(self.installed_text(), "// 0.7\n")
        self.assertEqual(self.setup().installed_version(), (0, 7))

    def test_system_copy_is_left_to_cinnamon(self):
        write_extension(self.system, "0.7")
        self.assertFalse(self.setup().install())
        self.assertFalse(self.user.exists())
        self.assertEqual(self.setup().installed_version(), (0, 7))

    def test_older_user_copy_is_replaced_by_a_newer_app_copy(self):
        # It would hide the system copy: Cinnamon loads the user's first.
        write_extension(self.system, "0.6")
        write_extension(self.user, "0.4")
        with self.assertLogs("cinnamon_clipboard.core.bridge_setup", "INFO"):
            self.assertTrue(self.setup().install())
        self.assertEqual(self.installed_text(), "// 0.7\n")

    def test_older_user_copy_hiding_the_package_is_updated_in_place(self):
        # The .deb has no copy inside the app: the system copy is the newest. The
        # user's folder must stay: Cinnamon keeps loading from it until a re-login.
        self.bundled = self.bundled.parent / "missing"
        write_extension(self.system, "0.7")
        write_extension(self.user, "0.4")
        with self.assertLogs("cinnamon_clipboard.core.bridge_setup", "INFO"):
            self.assertTrue(self.setup().install())
        self.assertEqual(self.installed_text(), "// 0.7\n")
        self.assertEqual(self.setup().installed_version(), (0, 7))

    def test_current_or_newer_user_copy_is_kept(self):
        write_extension(self.user, "0.8")
        self.assertFalse(self.setup().install())
        self.assertEqual(self.installed_text(), "// 0.8\n")

    def test_other_extensions_metadata_is_not_ours(self):
        write_extension(self.user, "9.9", uuid="something@else")
        self.assertIsNone(extension_version(self.user))

    def test_enable(self):
        self.settings.values["enabled-extensions"] = ["other@x"]
        setup = self.setup()
        self.assertFalse(setup.is_enabled())
        with patch.object(bridge_setup.Gio.Settings, "sync"), \
                self.assertLogs("cinnamon_clipboard.core.bridge_setup", "INFO"):
            self.assertTrue(setup.enable())
        self.assertEqual(self.settings.values["enabled-extensions"], ["other@x", EXTENSION_UUID])
        self.assertTrue(setup.is_enabled())

    def test_nothing_without_cinnamon(self):
        setup = BridgeSetup.__new__(BridgeSetup)
        setup.settings = None
        self.assertFalse(setup.on_cinnamon)
        self.assertFalse(setup.is_enabled())
        self.assertFalse(setup.enable())


class TestOffer(unittest.TestCase):
    def make_app(self, declined=False, available=False):
        app = app_module.ClipboardApp()
        values = {"bridge_offer_declined": declined}
        settings = SimpleNamespace(get=values.get, set=lambda key, value: values.__setitem__(key, value) or True)
        app.clipboard_manager = SimpleNamespace(
            settings=settings, bridge_notice_suppressed=False,
            backend=SimpleNamespace(available=available), _notify_bridge_missing=MagicMock())
        app.settings_values = values
        return app

    def fake_setup(self, enabled=False):
        return MagicMock(on_cinnamon=True, is_enabled=MagicMock(return_value=enabled))

    def test_offered_when_not_enabled(self):
        app = self.make_app()
        setup = self.fake_setup()
        with patch.object(app, "_show_bridge_offer") as offer:
            app._set_up_bridge(setup)
        setup.install.assert_called_once()
        offer.assert_called_once_with(setup)
        self.assertTrue(app.clipboard_manager.bridge_notice_suppressed)

    def test_not_offered_when_enabled_or_declined(self):
        for app, setup in ((self.make_app(), self.fake_setup(enabled=True)),
                           (self.make_app(declined=True), self.fake_setup())):
            with patch.object(app, "_show_bridge_offer") as offer:
                app._set_up_bridge(setup)
            offer.assert_not_called()
            setup.install.assert_called_once()  # updates still happen

    def test_turn_on(self):
        app = self.make_app()
        setup = self.fake_setup()
        app._on_bridge_offer_response(MagicMock(), app_module.Gtk.ResponseType.OK, setup)
        setup.enable.assert_called_once()
        self.assertFalse(app.settings_values["bridge_offer_declined"])
        app.clipboard_manager._notify_bridge_missing.assert_not_called()

    def test_not_now_is_remembered_and_explained(self):
        app = self.make_app()
        setup = self.fake_setup()
        app._on_bridge_offer_response(MagicMock(), app_module.Gtk.ResponseType.CANCEL, setup)
        setup.enable.assert_not_called()
        self.assertTrue(app.settings_values["bridge_offer_declined"])
        self.assertFalse(app.clipboard_manager.bridge_notice_suppressed)
        app.clipboard_manager._notify_bridge_missing.assert_called_once()


if __name__ == "__main__":
    unittest.main()
