"""X11 clipboard owner for file and directory selections."""

import logging
import os
import select
import shlex
import sys
import time
from pathlib import Path
from urllib.parse import quote

from Xlib import X, Xatom, display
from Xlib import error as xerror
from Xlib.protocol import event

from gi.repository import GLib

logger = logging.getLogger(__name__)

# A transfer in pieces (INCR) that the requestor does not go on with for this
# long is given up.
INCR_TIMEOUT_S = 10
# At most this many targets are converted for one MULTIPLE request.
MAX_MULTIPLE_PAIRS = 64


class _Transfer:
    """Data being sent in pieces to one requestor property (ICCCM INCR)."""

    def __init__(self, requestor, target, data):
        self.requestor = requestor
        self.target = target
        self.data = data
        self.offset = 0
        self.deadline = time.monotonic() + INCR_TIMEOUT_S


class X11FileClipboard:
    """Publish files and directories through the X11 CLIPBOARD selection."""

    def __init__(self):
        """Initialize the X11 clipboard owner."""
        self.display = display.Display()
        self.screen = self.display.screen()

        self.window = self.screen.root.create_window(
            0,
            0,
            1,
            1,
            0,
            self.screen.root_depth,
            X.InputOutput,
            X.CopyFromParent,
        )

        self.window.change_attributes(
            event_mask=X.PropertyChangeMask
        )

        self.clipboard = self.display.intern_atom("CLIPBOARD")

        self.targets = self.display.intern_atom("TARGETS")
        self.multiple = self.display.intern_atom("MULTIPLE")
        self.timestamp = self.display.intern_atom("TIMESTAMP")
        self.atom_pair = self.display.intern_atom("ATOM_PAIR")

        self.mate_files = self.display.intern_atom(
            "x-special/mate-copied-files"
        )
        self.gnome_files = self.display.intern_atom(
            "x-special/gnome-copied-files"
        )
        self.uri_list = self.display.intern_atom("text/uri-list")

        # Plain-text forms, for terminals and text editors.
        self.text_targets = [
            self.display.intern_atom("UTF8_STRING"),
            self.display.intern_atom("text/plain;charset=utf-8"),
            self.display.intern_atom("text/plain"),
        ]

        self._paths = []
        self._payloads = None  # built once for _paths, see _payload()
        self._timestamp = 0

        # Larger data is sent in pieces (INCR): one X11 request carries at most
        # max_request_length 4-byte units, and python-xlib has no BIG-REQUESTS,
        # so a few thousand file paths would not fit. A piece is a quarter of that.
        self.incr = self.display.intern_atom("INCR")
        self._chunk_size = max(4096, self.display.display.info.max_request_length)
        self._transfers = {}  # (requestor window id, property atom) -> _Transfer
        self._expiry_id = None
        self._ownership_lost = False
        # Errors of requests that need no reply, such as writing to the window of a
        # client that has quit, come here instead of stopping anything.
        self.display.set_error_handler(self._on_x_error)

        self._timestamp_property = self.display.intern_atom(
            "_CINNAMON_CLIPBOARD_TIMESTAMP"
        )

        # GLib source used to process X11 clipboard requests.
        self._io_watch_id = None

    def _path_to_uri(self, path):
        """Convert a local filesystem path to a file URI."""
        return "file://" + quote(
            os.path.abspath(path),
            safe="/~!$&'()*+,;=:@",
        )

    def _build_payloads(self):
        """Build payloads for the supported file clipboard targets."""
        uris = [self._path_to_uri(path) for path in self._paths]

        copied_files_payload = (
            "copy\n" + "\n".join(uris)
        ).encode("utf-8")

        uri_list_payload = (
            "\r\n".join(uris) + "\r\n"
        ).encode("utf-8")

        # The paths on one line, quoted for a shell where needed, so pasting
        # them into a terminal never runs a command.
        text_payload = " ".join(
            shlex.quote(os.path.abspath(path)) for path in self._paths
        ).encode("utf-8")

        payloads = {
            self.mate_files: copied_files_payload,
            self.gnome_files: copied_files_payload,
            self.uri_list: uri_list_payload,
        }
        for target in self.text_targets:
            payloads[target] = text_payload
        return payloads

    def _payload(self, target):
        """The data for a file target, or None if it is not one."""
        if getattr(self, "_payloads", None) is None:
            self._payloads = self._build_payloads()
        return self._payloads.get(target)

    def _on_x_error(self, error, request):
        logger.debug("X11 error while answering a clipboard request: %s", error)

    def _supported_targets(self):
        """Return the targets supported by this clipboard owner."""
        return [
            self.targets,
            self.multiple,
            self.timestamp,
            self.mate_files,
            self.gnome_files,
            self.uri_list,
            *self.text_targets,
        ]

    def _get_server_timestamp(self, timeout=0.5):
        """Obtain a real X11 server timestamp, or None if the server does not answer in time."""
        # ICCCM trick: a zero-length append still generates a PropertyNotify
        # carrying the server time, without changing the property.
        self.window.change_property(
            self._timestamp_property,
            Xatom.STRING,
            8,
            b"",
            X.PropModeAppend,
        )
        self.display.flush()

        deadline = time.monotonic() + timeout

        while True:
            # python-xlib may already have buffered events, so drain those first.
            while self.display.pending_events():
                received_event = self.display.next_event()

                if (
                    received_event.type == X.PropertyNotify
                    and received_event.atom == self._timestamp_property
                ):
                    return received_event.time

                # Answer requests for the files we currently own instead of dropping them.
                self._dispatch_event(received_event)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None

            select.select([self.display], [], [], remaining)

    def _set_property(self, requestor, property_atom, target, data):
        """Write clipboard data to the requestor's property, in pieces if it is large."""
        if len(data) <= self._chunk_size:
            requestor.change_property(
                property_atom,
                target,
                8,
                data,
                X.PropModeReplace,
            )
            return

        # ICCCM INCR: announce the size; the requestor deletes the property after
        # the SelectionNotify and after each piece, and gets the next one then.
        requestor.change_attributes(event_mask=X.PropertyChangeMask)
        requestor.change_property(
            property_atom,
            self.incr,
            32,
            [len(data)],
            X.PropModeReplace,
        )
        self._expire_transfers()
        self._transfers[(requestor.id, property_atom)] = _Transfer(requestor, target, data)
        if self._expiry_id is None and getattr(self, "_io_watch_id", None) is not None:
            self._expiry_id = GLib.timeout_add_seconds(1, self._on_expiry_timer)

    def _continue_transfer(self, window_id, property_atom):
        """The requestor deleted a property: write the next piece of its transfer."""
        transfer = self._transfers.get((window_id, property_atom))
        if transfer is None:
            return
        piece = transfer.data[transfer.offset:transfer.offset + self._chunk_size]
        transfer.offset += len(piece)
        transfer.deadline = time.monotonic() + INCR_TIMEOUT_S
        transfer.requestor.change_property(
            property_atom,
            transfer.target,
            8,
            piece,
            X.PropModeReplace,
        )
        self.display.flush()
        if not piece:  # the empty piece ends the transfer
            self._end_transfer((window_id, property_atom))
            self._stop_if_done()

    def _end_transfer(self, key):
        transfer = self._transfers.pop(key)
        if not any(other.requestor.id == transfer.requestor.id for other in self._transfers.values()):
            # Stop the PropertyNotify events of that window.
            transfer.requestor.change_attributes(event_mask=0)

    def _expire_transfers(self):
        now = time.monotonic()
        for key in [k for k, t in self._transfers.items() if t.deadline < now]:
            logger.debug("Giving up a clipboard transfer the requestor did not finish")
            self._end_transfer(key)
        self._stop_if_done()

    def _on_expiry_timer(self):
        self._expire_transfers()
        if self._transfers:
            return True
        self._expiry_id = None
        return False

    def _stop_if_done(self):
        """After losing the clipboard, run only until the transfers under way are done."""
        if getattr(self, "_ownership_lost", False) and not getattr(self, "_transfers", None):
            self._stop_event_processing()

    def _send_notify(self, request, property_atom):
        """Send a SelectionNotify event to the requesting client."""
        notify = event.SelectionNotify(
            time=request.time,
            requestor=request.requestor,
            selection=request.selection,
            target=request.target,
            property=property_atom,
        )

        request.requestor.send_event(
            notify,
            event_mask=0,
        )

        self.display.flush()

    def _handle_targets(self, request, property_atom):
        """Return the list of supported clipboard targets."""
        request.requestor.change_property(
            property_atom,
            Xatom.ATOM,
            32,
            self._supported_targets(),
            X.PropModeReplace,
        )

        return True

    def _handle_timestamp(self, request, property_atom):
        """Return the X11 timestamp associated with clipboard ownership."""
        request.requestor.change_property(
            property_atom,
            Xatom.INTEGER,
            32,
            [self._timestamp],
            X.PropModeReplace,
        )

        return True

    def _handle_file_target(self, request, property_atom):
        """Return data for a file-related clipboard target."""
        data = self._payload(request.target)

        if data is None:
            return False

        self._set_property(
            request.requestor,
            property_atom,
            request.target,
            data,
        )

        return True

    def _convert_target(self, requestor, target, property_atom):
        """Convert one requested target into the corresponding property."""
        if target == self.targets:
            request = type(
                "TargetRequest",
                (),
                {"requestor": requestor},
            )()

            return self._handle_targets(
                request,
                property_atom,
            )

        if target == self.timestamp:
            request = type(
                "TargetRequest",
                (),
                {"requestor": requestor},
            )()

            return self._handle_timestamp(
                request,
                property_atom,
            )

        data = self._payload(target)

        if data is None:
            return False

        self._set_property(
            requestor,
            property_atom,
            target,
            data,
        )

        return True

    def _handle_multiple(self, request):
        """Handle an X11 MULTIPLE selection request."""
        property_data = request.requestor.get_full_property(
            request.property,
            self.atom_pair,
        )

        if property_data is None:
            self._send_notify(request, X.NONE)
            return

        pairs = list(property_data.value)

        if len(pairs) % 2 != 0 or len(pairs) > 2 * MAX_MULTIPLE_PAIRS:
            self._send_notify(request, X.NONE)
            return

        for index in range(0, len(pairs), 2):
            target = pairs[index]
            property_atom = pairs[index + 1]

            if property_atom == X.NONE:
                continue

            success = self._convert_target(
                request.requestor,
                target,
                property_atom,
            )

            if not success:
                pairs[index + 1] = X.NONE

        request.requestor.change_property(
            request.property,
            self.atom_pair,
            32,
            pairs,
            X.PropModeReplace,
        )

        self._send_notify(
            request,
            request.property,
        )

    def _handle_selection_request(self, request):
        """Handle an X11 SelectionRequest event."""
        if request.selection != self.clipboard:
            return

        property_atom = request.property

        if property_atom == X.NONE:
            property_atom = request.target

        if request.target == self.multiple:
            self._handle_multiple(request)
            return

        if request.target == self.targets:
            success = self._handle_targets(
                request,
                property_atom,
            )
        elif request.target == self.timestamp:
            success = self._handle_timestamp(
                request,
                property_atom,
            )
        else:
            success = self._handle_file_target(
                request,
                property_atom,
            )

        if success:
            self._send_notify(
                request,
                property_atom,
            )
        else:
            self._send_notify(
                request,
                X.NONE,
            )

    def _dispatch_event(self, received_event):
        """Handle one X11 event. Return False when clipboard ownership is lost."""
        if received_event.type == X.SelectionRequest:
            self._handle_selection_request(received_event)

        elif (
            received_event.type == X.PropertyNotify
            and received_event.state == X.PropertyDelete
        ):
            self._continue_transfer(received_event.window.id, received_event.atom)

        elif received_event.type == X.SelectionClear:
            # Transfers under way are finished (ICCCM), then events stop.
            self._ownership_lost = True
            if getattr(self, "_transfers", None):
                return True
            self._stop_event_processing()
            return False

        return True

    def _process_x11_events(self):
        """Process pending X11 events from the GLib main loop.

        A request that cannot be answered, for example because its window is gone,
        is skipped: only a lost connection stops the processing.
        """
        try:
            while self.display.pending_events():
                received_event = self.display.next_event()
                try:
                    keep_going = self._dispatch_event(received_event)
                except xerror.ConnectionClosedError:
                    raise
                except Exception:
                    logger.warning("Could not answer an X11 clipboard request", exc_info=True)
                    continue
                if not keep_going:
                    return False

        except Exception:
            logger.warning("Lost the X11 connection of the file clipboard", exc_info=True)
            self._stop_event_processing()
            return False

        return True

    def _start_event_processing(self):
        """Register the X11 connection with the GLib main loop."""
        if self._io_watch_id is not None:
            return

        self._io_watch_id = GLib.io_add_watch(
            self.display.fileno(),
            GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            self._on_x11_io,
        )

    def _on_x11_io(self, source, condition):
        """Process X11 events when the connection becomes readable."""
        if condition & (GLib.IO_HUP | GLib.IO_ERR):
            self._stop_event_processing()
            return False

        return self._process_x11_events()

    def _stop_event_processing(self):
        """Remove the GLib watch used for X11 clipboard events."""
        if self._io_watch_id is not None:
            GLib.source_remove(self._io_watch_id)
            self._io_watch_id = None
        if getattr(self, "_expiry_id", None) is not None:
            GLib.source_remove(self._expiry_id)
            self._expiry_id = None
        if getattr(self, "_transfers", None):
            self._transfers.clear()

    def set_files(self, paths):
        """Take ownership of CLIPBOARD and publish the given files."""
        valid_paths = []

        for path in paths:
            path = os.path.abspath(
                os.path.expanduser(path)
            )

            if os.path.exists(path):
                valid_paths.append(path)

        if not valid_paths:
            return False

        # Obtain a real X11 server timestamp before acquiring ownership.
        # Requests that arrive meanwhile are still answered with the old files.
        timestamp = self._get_server_timestamp()
        if timestamp is None:
            return False

        self._paths = valid_paths
        self._payloads = None
        self._timestamp = timestamp
        self._ownership_lost = False

        self.window.set_selection_owner(
            self.clipboard,
            self._timestamp,
        )

        self.display.flush()

        owner = self.display.get_selection_owner(
            self.clipboard
        )

        if owner is None or owner.id != self.window.id:
            return False

        self._start_event_processing()

        return True

    def run(self):
        """Process X11 clipboard requests until ownership is lost."""
        print("X11 file clipboard helper is running.")
        print("Press Ctrl+C to release the clipboard and exit.")

        try:
            while True:
                keep_going = self._dispatch_event(self.display.next_event())
                self._expire_transfers()
                if not keep_going or (self._ownership_lost and not self._transfers):
                    print("X11 clipboard ownership lost.")
                    return

        except KeyboardInterrupt:
            print("\nX11 file clipboard helper stopped.")

        finally:
            self._stop_event_processing()
            self.display.close()

    def close(self):
        """Release X11 clipboard resources."""
        self._stop_event_processing()

        try:
            self.display.close()
        except Exception:
            pass


def main():
    """Run the standalone file clipboard helper."""
    if len(sys.argv) < 2:
        print(
            f"Usage: {Path(sys.argv[0]).name} FILE [FILE ...]",
            file=sys.stderr,
        )
        return 1

    helper = X11FileClipboard()

    if not helper.set_files(sys.argv[1:]):
        print(
            "Failed to acquire X11 clipboard ownership.",
            file=sys.stderr,
        )
        return 1

    helper.run()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())