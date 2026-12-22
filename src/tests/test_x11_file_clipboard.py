try:  # English strings: must come before cinnamon_clipboard is imported
    from . import english_locale
except ImportError:  # run without -t, so this module is not part of a package
    import english_locale  # noqa: F401

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from Xlib import X

from cinnamon_clipboard.core import x11_file_clipboard
from cinnamon_clipboard.core.x11_file_clipboard import X11FileClipboard

TIMESTAMP_ATOM = 500
WINDOW_ID = 42


class FakeDisplay:
    """Minimal python-xlib display that replays a prepared list of events."""

    def __init__(self, events):
        self.events = list(events)

    def pending_events(self):
        return len(self.events)

    def next_event(self):
        return self.events.pop(0)

    def flush(self):
        pass

    def get_selection_owner(self, selection):
        return SimpleNamespace(id=WINDOW_ID)


def property_notify(server_time):
    return SimpleNamespace(
        type=X.PropertyNotify,
        atom=TIMESTAMP_ATOM,
        time=server_time,
    )


class TestX11FileClipboardTimestamp(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.old_file = Path(self.temp_dir.name) / "old.txt"
        self.new_file = Path(self.temp_dir.name) / "new.txt"
        self.old_file.write_text("old", encoding="utf-8")
        self.new_file.write_text("new", encoding="utf-8")

    def make_clipboard(self, events):
        # Bypass __init__ so no real X server connection is needed.
        clipboard = X11FileClipboard.__new__(X11FileClipboard)
        clipboard.display = FakeDisplay(events)
        clipboard.window = Mock(id=WINDOW_ID)
        clipboard.clipboard = 1
        clipboard._timestamp_property = TIMESTAMP_ATOM
        clipboard._paths = [str(self.old_file)]
        clipboard._timestamp = 0
        clipboard._io_watch_id = None
        clipboard._start_event_processing = Mock()
        return clipboard

    def test_request_during_wait_is_answered_with_previous_files(self):
        request = SimpleNamespace(type=X.SelectionRequest)
        clipboard = self.make_clipboard([request, property_notify(1234)])

        answered_paths = []
        clipboard._handle_selection_request = Mock(
            side_effect=lambda req: answered_paths.append(list(clipboard._paths))
        )

        self.assertTrue(clipboard.set_files([str(self.new_file)]))

        clipboard._handle_selection_request.assert_called_once_with(request)
        self.assertEqual(answered_paths, [[str(self.old_file)]])
        self.assertEqual(clipboard._paths, [str(self.new_file)])

    def test_server_timestamp_is_used_for_ownership(self):
        clipboard = self.make_clipboard([property_notify(1234)])

        self.assertTrue(clipboard.set_files([str(self.new_file)]))

        self.assertEqual(clipboard._timestamp, 1234)
        clipboard.window.set_selection_owner.assert_called_once_with(1, 1234)
        clipboard._start_event_processing.assert_called_once()

    def test_timeout_keeps_previous_files(self):
        clipboard = self.make_clipboard([])

        with patch.object(
            x11_file_clipboard.time, "monotonic", side_effect=[0.0, 1.0]
        ), patch.object(x11_file_clipboard.select, "select") as fake_select:
            self.assertFalse(clipboard.set_files([str(self.new_file)]))

        fake_select.assert_not_called()
        self.assertEqual(clipboard._paths, [str(self.old_file)])
        clipboard.window.set_selection_owner.assert_not_called()

    def test_wait_uses_select_until_timestamp_arrives(self):
        clipboard = self.make_clipboard([])

        def deliver_timestamp(*args):
            clipboard.display.events.append(property_notify(99))
            return ([clipboard.display], [], [])

        with patch.object(
            x11_file_clipboard.select, "select", side_effect=deliver_timestamp
        ) as fake_select:
            self.assertEqual(clipboard._get_server_timestamp(), 99)

        fake_select.assert_called_once()

    def test_selection_clear_during_wait_stops_event_processing(self):
        clear = SimpleNamespace(type=X.SelectionClear)
        clipboard = self.make_clipboard([clear, property_notify(1234)])
        clipboard._stop_event_processing = Mock()

        self.assertEqual(clipboard._get_server_timestamp(), 1234)
        clipboard._stop_event_processing.assert_called_once()


class TestFileClipboardText(unittest.TestCase):
    def make_clipboard(self, paths):
        clipboard = X11FileClipboard.__new__(X11FileClipboard)
        clipboard.mate_files, clipboard.gnome_files, clipboard.uri_list = 1, 2, 3
        clipboard.text_targets = [4, 5, 6]
        clipboard._paths = paths
        return clipboard

    def test_paths_are_offered_as_quoted_text_on_one_line(self):
        clipboard = self.make_clipboard(["/tmp/file one.txt", "/tmp/plain.txt", "/tmp/it's"])

        payloads = clipboard._build_payloads()

        expected = b"'/tmp/file one.txt' /tmp/plain.txt '/tmp/it'\"'\"'s'"
        for target in clipboard.text_targets:
            self.assertEqual(payloads[target], expected)
        self.assertNotIn(b"\n", expected)

    def test_text_targets_are_advertised(self):
        clipboard = self.make_clipboard([])
        clipboard.targets, clipboard.multiple, clipboard.timestamp = 7, 8, 9

        self.assertTrue(set(clipboard.text_targets) <= set(clipboard._supported_targets()))


class FakeRequestor:
    """A requestor window that records what is written to it."""

    def __init__(self, window_id=77):
        self.id = window_id
        self.writes = []  # (property, type, format, data)
        self.event_masks = []

    def change_property(self, prop, prop_type, fmt, data, mode):
        self.writes.append((prop, prop_type, fmt, data))

    def change_attributes(self, event_mask):
        self.event_masks.append(event_mask)

    def send_event(self, notify, event_mask):
        self.writes.append(("notify", notify.property))


PROPERTY = 300
URI_LIST = 3
INCR = 900


def make_owner(payload, chunk_size=10, events=()):
    clipboard = X11FileClipboard.__new__(X11FileClipboard)
    clipboard.display = FakeDisplay(events)
    clipboard.window = Mock(id=WINDOW_ID)
    clipboard.clipboard = 1
    clipboard.targets, clipboard.multiple, clipboard.timestamp = 7, 8, 9
    clipboard.atom_pair = 10
    clipboard.incr = INCR
    clipboard._chunk_size = chunk_size
    clipboard._payloads = {URI_LIST: payload}
    clipboard._transfers = {}
    clipboard._expiry_id = None
    clipboard._io_watch_id = None
    clipboard._ownership_lost = False
    return clipboard


def selection_request(requestor, target=URI_LIST, prop=PROPERTY):
    return SimpleNamespace(type=X.SelectionRequest, selection=1, requestor=requestor, target=target,
                           property=prop, time=0)


def property_deleted(requestor, prop=PROPERTY):
    return SimpleNamespace(type=X.PropertyNotify, state=X.PropertyDelete,
                           window=SimpleNamespace(id=requestor.id), atom=prop)


class TestIncrTransfers(unittest.TestCase):
    def setUp(self):
        # A real SelectionNotify cannot encode the fake requestor.
        patcher = patch.object(x11_file_clipboard.event, "SelectionNotify", lambda **kw: SimpleNamespace(**kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_small_data_is_written_at_once(self):
        requestor = FakeRequestor()
        owner = make_owner(b"0123456789")
        owner._dispatch_event(selection_request(requestor))
        self.assertEqual(requestor.writes[0], (PROPERTY, URI_LIST, 8, b"0123456789"))
        self.assertEqual(owner._transfers, {})

    def test_large_data_goes_in_pieces_until_an_empty_one(self):
        data = bytes(range(25))
        requestor = FakeRequestor()
        owner = make_owner(data)
        owner._dispatch_event(selection_request(requestor))
        self.assertEqual(requestor.writes[0], (PROPERTY, INCR, 32, [25]))
        self.assertEqual(requestor.writes[1], ("notify", PROPERTY))
        self.assertEqual(requestor.event_masks, [X.PropertyChangeMask])
        # Our own write is reported too, as a new value: it must not send a piece.
        owner._dispatch_event(SimpleNamespace(type=X.PropertyNotify, state=X.PropertyNewValue,
                                              window=SimpleNamespace(id=requestor.id), atom=PROPERTY))
        self.assertEqual(len(requestor.writes), 2)
        for _ in range(4):
            owner._dispatch_event(property_deleted(requestor))
        pieces = [w[3] for w in requestor.writes[2:]]
        self.assertEqual(pieces, [data[:10], data[10:20], data[20:], b""])
        self.assertTrue(all(w[1] == URI_LIST for w in requestor.writes[2:]))
        self.assertEqual(owner._transfers, {})
        self.assertEqual(requestor.event_masks[-1], 0)  # no more events from that window
        owner._dispatch_event(property_deleted(requestor))  # a late deletion is ignored
        self.assertEqual(len(requestor.writes), 6)

    def test_abandoned_transfer_is_given_up(self):
        requestor = FakeRequestor()
        owner = make_owner(bytes(25))
        owner._dispatch_event(selection_request(requestor))
        with patch.object(x11_file_clipboard.time, "monotonic",
                          return_value=x11_file_clipboard.time.monotonic() + 11):
            owner._expire_transfers()
        self.assertEqual(owner._transfers, {})
        self.assertEqual(requestor.event_masks[-1], 0)

    def test_transfers_go_on_after_losing_the_clipboard(self):
        requestor = FakeRequestor()
        owner = make_owner(bytes(15))
        owner._dispatch_event(selection_request(requestor))
        owner._stop_event_processing = Mock()
        self.assertTrue(owner._dispatch_event(SimpleNamespace(type=X.SelectionClear)))
        owner._stop_event_processing.assert_not_called()
        owner._dispatch_event(property_deleted(requestor))
        owner._dispatch_event(property_deleted(requestor))
        owner._stop_event_processing.assert_not_called()
        owner._dispatch_event(property_deleted(requestor))  # the empty piece
        owner._stop_event_processing.assert_called_once()

    def test_without_transfers_losing_the_clipboard_stops_at_once(self):
        owner = make_owner(b"x")
        owner._stop_event_processing = Mock()
        self.assertFalse(owner._dispatch_event(SimpleNamespace(type=X.SelectionClear)))
        owner._stop_event_processing.assert_called_once()

    def test_a_failing_request_does_not_stop_the_others(self):
        class GoneRequestor(FakeRequestor):
            def change_property(self, *args):
                raise RuntimeError("BadWindow")
        good = FakeRequestor(78)
        owner = make_owner(b"data", events=[selection_request(GoneRequestor()), selection_request(good)])
        owner._io_watch_id = 5
        with patch.object(x11_file_clipboard.GLib, "source_remove") as source_remove, \
                self.assertLogs("cinnamon_clipboard.core.x11_file_clipboard", "WARNING"):
            self.assertTrue(owner._process_x11_events())
        source_remove.assert_not_called()
        self.assertEqual(good.writes[0], (PROPERTY, URI_LIST, 8, b"data"))

    def test_multiple_with_too_many_targets_is_refused(self):
        requestor = FakeRequestor()
        pairs = [URI_LIST, PROPERTY] * (x11_file_clipboard.MAX_MULTIPLE_PAIRS + 1)
        requestor.get_full_property = lambda prop, prop_type: SimpleNamespace(value=pairs)
        owner = make_owner(b"data")
        owner._dispatch_event(selection_request(requestor, target=owner.multiple))
        self.assertEqual(requestor.writes, [("notify", X.NONE)])


class TestSetFilesLooksUpOnce(unittest.TestCase):
    def test_each_path_is_checked_once(self):
        from tests.test_image_duplicate_capture import make_manager

        manager = make_manager()
        manager.backend.set_files = lambda paths: True
        checked = []
        with patch.object(x11_file_clipboard.os.path, "exists", side_effect=lambda p: checked.append(p) or True):
            manager.set_files(["/a", "/b"])
        self.assertEqual(checked, ["/a", "/b"])


if __name__ == "__main__":
    unittest.main()
