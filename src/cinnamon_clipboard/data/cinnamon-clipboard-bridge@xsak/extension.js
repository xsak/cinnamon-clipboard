// SPDX-License-Identifier: GPL-3.0-or-later
//
// Bridge between Cinnamon and the Cinnamon Clipboard app, as a Cinnamon
// extension (no panel icon). The app uses it only in Wayland sessions.
//
// Runs inside the Cinnamon process (the compositor), where the clipboard can
// be watched and keys can be sent on Wayland as well as on X11. It offers what
// the Wayland version of the app needs:
//
//   ClipboardChanged signal   clipboard changes: formats and source window, no content
//   SetText / SetContent      put text, an image or a file list on the clipboard
//   GetMimetypes              the formats on the clipboard now
//   ReadToFile                save one clipboard format to a private file
//   SendKeys                  send a key combination through a virtual keyboard
//   FocusedWindow             the focused window's class, client type, title and id
//   PointerPosition           pointer position, held modifiers, the work area there
//   PlaceWindow               move a window of the caller's and give it the focus
//   Info / Ping               versions, session type; Cinnamon's responsiveness
//
// Everything here runs on Cinnamon's main thread, so a slow or stuck call would
// freeze the whole desktop: reads are capped and time out, nothing loops, and
// every handler catches its own errors. Clipboard content goes through files,
// not D-Bus messages.
//
// The bridge offers one format per copy: Muffin's memory clipboard source holds
// one, and gjs cannot implement a source of its own (it refuses to override
// MetaSelectionSource.read_async, a virtual function with a callback). A copy
// in several formats, such as files for Nemo, is made by an X11 program on
// Xwayland instead: Muffin hands it on to Wayland windows.

const Clutter = imports.gi.Clutter;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
imports.gi.versions.Gtk = '3.0'; // as Cinnamon itself; outside it, cjs would warn
const Gtk = imports.gi.Gtk; // only for Gtk.accelerator_parse()
const Meta = imports.gi.Meta;

const BRIDGE_VERSION = '0.8';
const BUS_NAME = 'io.github.xsak.CinnamonClipboard.Bridge';
const OBJECT_PATH = '/io/github/xsak/CinnamonClipboard/Bridge';
const SCREENSAVER_NAME = 'org.cinnamon.ScreenSaver';
const SCREENSAVER_PATH = '/org/cinnamon/ScreenSaver';
const ERROR_NAME = 'io.github.xsak.CinnamonClipboard.Bridge.Error';

// Pause between the key events of one SendKeys, see _pressKeys().
const KEY_STEP_MS = 20;
// On Wayland a window that copies again first drops its old clipboard content,
// so Muffin reports an empty clipboard just before the new one. An empty
// clipboard is reported only if no new owner follows within this time.
const CLEARED_DELAY_MS = 100;
const FILE_READ_TIMEOUT_MS = 10000;
// A read fails unless the owner starts sending within this time: the app waits
// for the answer, so an owner that hangs must not hold it for long. Not for
// images, which an application may take seconds to encode before it sends any.
const FIRST_DATA_TIMEOUT_MS = 2000;
// Muffin's size-limited transfer returns no data at all once an X11 owner
// switches to an incremental transfer (INCR, above about 256 kB), and an X11
// read ignores its cancellable. So larger data is read without a limit straight
// into a file, cut off at the limit by a size watcher, and every read has a
// timer that reports the result itself; a late answer is then ignored.
const SIZE_WATCH_INTERVAL_MS = 100;
// SetContent and SetText refuse more: the data is held in Cinnamon's memory.
const MAX_SET_CONTENT_BYTES = 64 * 1024 * 1024;
// SetContent reads its file in pieces of this size.
const READ_CHUNK_BYTES = 1024 * 1024;
// ReadToFile stops past this many bytes, whatever the caller asks for.
const MAX_READ_BYTES = 256 * 1024 * 1024;
// SendKeys: the longest delay, and how many calls may wait for their turn.
const MAX_KEY_DELAY_MS = 2000;
const MAX_WAITING_KEY_SEQUENCES = 4;
// Modifier bits of Gtk.accelerator_parse() that SendKeys can type, and the key for each.
const KEY_MODIFIERS = [
    [1 << 2, 'Control_L'],             // CONTROL_MASK
    [1 << 0, 'Shift_L'],               // SHIFT_MASK
    [1 << 3, 'Alt_L'],                 // MOD1_MASK
    [(1 << 26) | (1 << 6), 'Super_L'], // SUPER_MASK, MOD4_MASK
];
// The format names SetContent accepts, such as image/png or text/plain;charset=utf-8.
const MIME_RE = /^[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}\/[A-Za-z0-9][A-Za-z0-9.+_;=-]{0,127}$/;
// ReadToFile and SetContent only use plain file names inside this folder.
const FILE_DIR = GLib.build_filenamev([GLib.get_user_runtime_dir(), 'cinnamon-clipboard-bridge']);
const FILE_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
// PlaceWindow waits this long for a window that is not shown yet.
const PLACE_WAIT_MS = 2000;

const IFACE_XML = `
<node>
  <interface name="io.github.xsak.CinnamonClipboard.Bridge1">
    <method name="Info">
      <arg type="s" direction="out" name="json"/>
    </method>
    <method name="Ping"/>
    <method name="GetMimetypes">
      <arg type="as" direction="out" name="mimetypes"/>
    </method>
    <method name="SetText">
      <arg type="s" direction="in" name="text"/>
    </method>
    <method name="SetContent">
      <arg type="s" direction="in" name="mimetype"/>
      <arg type="s" direction="in" name="file_name"/>
    </method>
    <method name="ReadToFile">
      <arg type="s" direction="in" name="mimetype"/>
      <arg type="s" direction="in" name="file_name"/>
      <arg type="t" direction="in" name="max_bytes"/>
      <arg type="u" direction="in" name="serial"/>
      <arg type="t" direction="out" name="size"/>
      <arg type="b" direction="out" name="truncated"/>
    </method>
    <method name="SendKeys">
      <arg type="s" direction="in" name="accelerator"/>
      <arg type="u" direction="in" name="delay_ms"/>
      <arg type="s" direction="in" name="window_id"/>
    </method>
    <method name="FocusedWindow">
      <arg type="as" direction="out" name="info"/>
    </method>
    <method name="PointerPosition">
      <arg type="i" direction="out" name="x"/>
      <arg type="i" direction="out" name="y"/>
      <arg type="u" direction="out" name="modifiers"/>
      <arg type="i" direction="out" name="area_x"/>
      <arg type="i" direction="out" name="area_y"/>
      <arg type="i" direction="out" name="area_width"/>
      <arg type="i" direction="out" name="area_height"/>
    </method>
    <method name="PlaceWindow">
      <arg type="s" direction="in" name="title"/>
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
    </method>
    <signal name="ClipboardChanged">
      <arg type="as" name="mimetypes"/>
      <arg type="b" name="own"/>
      <arg type="s" name="status"/>
      <arg type="u" name="serial"/>
      <arg type="as" name="source"/>
    </signal>
  </interface>
</node>`;

function fileSize(file) {
    try {
        return file.query_info('standard::size', Gio.FileQueryInfoFlags.NONE, null).get_size();
    } catch (e) {
        return 0;
    }
}

// An error the caller can tell apart by its D-Bus name, ERROR_NAME + '.' + suffix.
function namedError(suffix, message) {
    const error = new Error(message);
    error.dbusName = `${ERROR_NAME}.${suffix}`;
    return error;
}

function returnError(invocation, error) {
    invocation.return_dbus_error(error.dbusName || ERROR_NAME, error.message);
}

function concatChunks(chunks, total) {
    const data = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
        data.set(chunk, offset);
        offset += chunk.length;
    }
    return data;
}

function closeQuietly(stream) {
    stream.close_async(GLib.PRIORITY_DEFAULT, null, (s, res) => {
        try {
            s.close_finish(res);
        } catch (e) {
            // already closed, or the write failed: nothing to keep
        }
    });
}

function deleteQuietly(file) {
    try {
        file.delete(null);
    } catch (e) {
        // already gone
    }
}

function log(message) {
    global.log(`[clipboard-bridge] ${message}`);
}

// In Cinnamon 6.6's gjs, new GLib.Variant('(asb)', ...) drops the string and
// turns it into the boolean, so tuples are built item by item.
function tuple(...items) {
    return GLib.Variant.new_tuple(items.map(([type, value]) => new GLib.Variant(type, value)));
}

class Bridge {
    constructor() {
        this._ownSource = null;
        this._serial = 0;
        this._ops = new Set();        // every unfinished read, see _startOp()
        this._readOps = new Set();    // unfinished ReadToFile calls
        this._timeoutIds = new Set(); // SendKeys delays and key steps
        this._virtualKeyboard = null;
        this._keyQueue = [];          // SendKeys calls in order, see _runKeyQueue()
        this._keySequence = null;     // the one being typed
        this._pressedKeys = [];       // keys pressed and not released yet
        this._screensaverActive = false;
        this._screensaverSignalId = this._watchScreensaver();
        this._clearedId = 0;          // delayed 'cleared' report, see CLEARED_DELAY_MS
        this._placement = null;       // a PlaceWindow waiting for its window

        this._selection = global.display.get_selection();
        this._ownerChangedId = this._selection.connect(
            'owner-changed', this._onOwnerChanged.bind(this));

        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE_XML, this);
        this._dbus.export(Gio.DBus.session, OBJECT_PATH);
        this._nameId = Gio.bus_own_name_on_connection(
            Gio.DBus.session, BUS_NAME, Gio.BusNameOwnerFlags.NONE, null, null);
        log(`started, version ${BRIDGE_VERSION}`);
    }

    // ---- clipboard changes ------------------------------------------------

    // Reports a change without its content: the app first checks the source
    // window and the password manager hint, then reads what it records with
    // ReadToFile. The source is the window that has the focus now, when the
    // copy is made (on Wayland only the focused window can copy).
    _onOwnerChanged(selection, type, source) {
        try {
            if (type !== Meta.SelectionType.SELECTION_CLIPBOARD)
                return;
            this._cancelClearedReport();
            const serial = ++this._serial;
            // A read must not return the new content for a check made on the old.
            for (const op of [...this._readOps])
                op.finish(namedError('ClipboardChanged', 'the clipboard changed'));
            if (!source) {
                this._clearedId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, CLEARED_DELAY_MS, () => {
                    this._clearedId = 0;
                    this._emitChanged([], false, 'cleared', serial, []);
                    return GLib.SOURCE_REMOVE;
                });
                return;
            }
            const own = source === this._ownSource;
            const mimes = this._selection.get_mimetypes(type);
            this._emitChanged(mimes, own, 'ok', serial, this.FocusedWindow());
        } catch (e) {
            log(`owner-changed failed: ${e.message}`);
        }
    }

    _cancelClearedReport() {
        if (this._clearedId)
            GLib.source_remove(this._clearedId);
        this._clearedId = 0;
    }

    // ---- reads with a timeout --------------------------------------------

    // Starts tracking a read. op.finish(error, ...results) calls done() once:
    // later calls, such as a late answer after the timeout, are ignored.
    _startOp(timeoutMs, done) {
        const op = {
            cancellable: new Gio.Cancellable(),
            finished: false,
            timedOut: false,
            timeoutId: 0,
            watchId: 0,
        };
        op.setTimeout = ms => {
            if (op.timeoutId)
                GLib.source_remove(op.timeoutId);
            op.timeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
                op.timeoutId = 0;
                op.timedOut = true;
                op.finish(new Error('timed out'));
                return GLib.SOURCE_REMOVE;
            });
        };
        op.finish = (error, ...results) => {
            if (op.finished)
                return;
            op.finished = true;
            if (op.timeoutId)
                GLib.source_remove(op.timeoutId);
            if (op.watchId)
                GLib.source_remove(op.watchId);
            op.timeoutId = op.watchId = 0;
            this._ops.delete(op);
            op.cancellable.cancel(); // stops whatever is still running
            try {
                done(error, ...results);
            } catch (e) {
                log(`finishing a read failed: ${e.message}`);
            }
        };
        op.cancel = () => {
            op.finish(new Error('cancelled'));
        };
        this._ops.add(op);
        op.setTimeout(timeoutMs);
        return op;
    }

    // Reads mime into file without a size limit, and calls onDone(size,
    // truncated) once it is complete or larger than maxBytes; the file may
    // then hold somewhat more than maxBytes. Errors go to op.finish().
    _readIntoFile(op, mime, file, maxBytes, timeoutMs, onDone) {
        const deadline = GLib.get_monotonic_time() / 1000 + timeoutMs;
        const waitsForFirstData = !mime.startsWith('image/');
        op.setTimeout(waitsForFirstData ? Math.min(FIRST_DATA_TIMEOUT_MS, timeoutMs) : timeoutMs);
        GLib.mkdir_with_parents(FILE_DIR, 0o700);
        file.replace_async(null, false,
            Gio.FileCreateFlags.PRIVATE | Gio.FileCreateFlags.REPLACE_DESTINATION,
            GLib.PRIORITY_DEFAULT, op.cancellable, (f, res) => {
                let stream;
                try {
                    stream = f.replace_finish(res);
                } catch (e) {
                    op.finish(e);
                    return;
                }
                if (op.finished) {
                    closeQuietly(stream);
                    return;
                }
                let gotData = false;
                op.watchId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SIZE_WATCH_INTERVAL_MS, () => {
                    const size = fileSize(f);
                    if (size > 0 && !gotData && waitsForFirstData) {
                        // The owner answers: it has the rest of the whole time.
                        gotData = true;
                        op.setTimeout(Math.max(1, deadline - GLib.get_monotonic_time() / 1000));
                    }
                    if (size <= maxBytes)
                        return GLib.SOURCE_CONTINUE;
                    op.watchId = 0;
                    op.cancellable.cancel();
                    onDone(size, true);
                    return GLib.SOURCE_REMOVE;
                });
                this._selection.transfer_async(
                    Meta.SelectionType.SELECTION_CLIPBOARD, mime, -1,
                    stream, op.cancellable, (sel, res2) => {
                        let error = null;
                        try {
                            sel.transfer_finish(res2);
                        } catch (e) {
                            error = e;
                        }
                        // Muffin has stopped writing: also after a cut-off or a
                        // timeout, when the reply has long gone.
                        closeQuietly(stream);
                        if (op.finished)
                            return;
                        if (error) {
                            op.finish(error);
                            return;
                        }
                        const size = fileSize(f);
                        onDone(size, size > maxBytes);
                    });
            });
    }

    _emitChanged(mimes, own, status, serial, source) {
        try {
            this._dbus.emit_signal('ClipboardChanged', tuple(
                ['as', mimes], ['b', own], ['s', status], ['u', serial], ['as', source]));
        } catch (e) {
            log(`emit failed: ${e.message}`);
        }
    }

    // ---- information ------------------------------------------------------

    Info() {
        let cinnamon = '';
        try {
            cinnamon = imports.misc.config.PACKAGE_VERSION;
        } catch (e) {
            // older Cinnamon without misc.config
        }
        return JSON.stringify({
            bridge: BRIDGE_VERSION,
            cinnamon,
            wayland: Meta.is_wayland_compositor(),
            pid: global.get_pid(),
            file_dir: FILE_DIR,
        });
    }

    Ping() {
    }

    GetMimetypes() {
        return this._selection.get_mimetypes(Meta.SelectionType.SELECTION_CLIPBOARD);
    }

    FocusedWindow() {
        const win = global.display.focus_window;
        if (!win)
            return [];
        const client = win.get_client_type() === Meta.WindowClientType.WAYLAND ? 'wayland' : 'x11';
        return [
            win.get_wm_class() || '',
            win.get_wm_class_instance() || '',
            client,
            win.get_gtk_application_id() || '',
            win.get_title() || '',
            String(win.get_id()), // stable while the window exists (0.6)
        ];
    }

    // ---- the pointer and window placement --------------------------------

    // Wayland windows cannot find out where the pointer is or move themselves.
    PointerPosition() {
        const [x, y, mods] = global.get_pointer();
        const monitor = global.display.get_current_monitor();
        const area = global.workspace_manager.get_active_workspace().get_work_area_for_monitor(monitor);
        return tuple(['i', x], ['i', y], ['u', mods],
            ['i', area.x], ['i', area.y], ['i', area.width], ['i', area.height]);
    }

    // Moves the caller's window with this title to (x, y) and focuses it: only
    // windows of the calling process, as the bus reports it. A window that is
    // not shown yet is moved when Muffin shows it: after Muffin placed it and
    // before its first frame is drawn. That works for Wayland windows (GTK makes
    // a new one each time a window is shown); X11 windows do not report being
    // shown, so a hidden X11 window is left where Muffin puts it. Only the
    // newest request waits.
    PlaceWindowAsync([title, x, y], invocation) {
        Gio.DBus.session.call(
            'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
            'GetConnectionUnixProcessID', new GLib.Variant('(s)', [invocation.get_sender()]),
            new GLib.VariantType('(u)'), Gio.DBusCallFlags.NONE, 1000, null, (bus, res) => {
                try {
                    const [pid] = bus.call_finish(res).deepUnpack();
                    this._placeWindow(pid, title, x, y);
                    invocation.return_value(null);
                } catch (e) {
                    invocation.return_dbus_error(ERROR_NAME, e.message);
                }
            });
    }

    _placeWindow(pid, title, x, y) {
        this._cancelPlacement();
        // A new Wayland window counts as showing before Muffin has placed it: it
        // has no size until then, and a move then would be undone.
        const shown = global.get_window_actors()
            .map(actor => actor.meta_window)
            .find(win => this._isPlaced(win, pid, title) && win.showing_on_its_workspace() &&
                win.get_frame_rect().width > 0);
        if (shown)
            this._moveAndFocus(shown, x, y);
        else
            this._waitForWindow(pid, title, x, y);
    }

    _isPlaced(win, pid, title) {
        return win.get_pid() === pid && win.get_title() === title;
    }

    _moveAndFocus(win, x, y) {
        win.move_frame(true, x, y);
        win.activate(global.get_current_time());
    }

    _waitForWindow(pid, title, x, y) {
        const placement = {windowIds: [], createdId: 0, timeoutId: 0};
        const done = () => {
            if (this._placement === placement)
                this._cancelPlacement();
        };
        const watch = win => {
            if (win.get_pid() !== pid)
                return;
            // A Wayland window gets its title after it is created.
            let armed = false;
            const check = () => {
                if (armed || win.get_title() !== title)
                    return;
                armed = true;
                placement.windowIds.push([win, win.connect('shown', () => {
                    try {
                        this._moveAndFocus(win, x, y);
                    } catch (e) {
                        log(`placing a window failed: ${e.message}`);
                    }
                    done();
                })]);
            };
            placement.windowIds.push([win, win.connect('notify::title', check)]);
            check();
        };
        global.get_window_actors().forEach(actor => watch(actor.meta_window));
        placement.createdId = global.display.connect('window-created', (display, win) => {
            try {
                watch(win);
            } catch (e) {
                log(`watching a new window failed: ${e.message}`);
            }
        });
        placement.timeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, PLACE_WAIT_MS, () => {
            placement.timeoutId = 0;
            done();
            return GLib.SOURCE_REMOVE;
        });
        this._placement = placement;
    }

    _cancelPlacement() {
        const placement = this._placement;
        this._placement = null;
        if (!placement)
            return;
        if (placement.createdId)
            global.display.disconnect(placement.createdId);
        if (placement.timeoutId)
            GLib.source_remove(placement.timeoutId);
        for (const [win, id] of placement.windowIds) {
            try {
                win.disconnect(id);
            } catch (e) {
                // the window is gone
            }
        }
    }

    // ---- setting the clipboard -------------------------------------------

    SetText(text) {
        const data = new TextEncoder().encode(text);
        if (data.length > MAX_SET_CONTENT_BYTES)
            throw new Error(`the text is larger than ${MAX_SET_CONTENT_BYTES} bytes`);
        this._setOwner(Meta.SelectionSourceMemory.new('text/plain;charset=utf-8', new GLib.Bytes(data)));
    }

    SetContentAsync([mime, fileName], invocation) {
        let file;
        try {
            if (!MIME_RE.test(mime))
                throw new Error(`not a format name: ${mime}`);
            file = this._file(fileName);
            // Not a link, a device or a fifo: those could make Cinnamon read forever.
            const info = file.query_info('standard::type,standard::size',
                Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, null);
            if (info.get_file_type() !== Gio.FileType.REGULAR)
                throw new Error('a regular file is expected');
            if (info.get_size() > MAX_SET_CONTENT_BYTES)
                throw new Error(`the file is larger than ${MAX_SET_CONTENT_BYTES} bytes`);
        } catch (e) {
            returnError(invocation, e);
            return;
        }
        const op = this._startOp(FILE_READ_TIMEOUT_MS, (error, contents) => {
            try {
                if (error)
                    throw error;
                this._setOwner(Meta.SelectionSourceMemory.new(mime, new GLib.Bytes(contents)));
                invocation.return_value(null);
            } catch (e) {
                returnError(invocation, e);
            }
        });
        this._readBounded(op, file, MAX_SET_CONTENT_BYTES, contents => op.finish(null, contents));
    }

    // Reads file into memory and calls onDone(contents), or fails the read once
    // the file turns out larger than maxBytes: it may have changed since it was
    // checked. Errors go to op.finish().
    _readBounded(op, file, maxBytes, onDone) {
        file.read_async(GLib.PRIORITY_DEFAULT, op.cancellable, (f, res) => {
            let stream;
            try {
                stream = f.read_finish(res);
            } catch (e) {
                op.finish(e);
                return;
            }
            const chunks = [];
            let total = 0;
            const readMore = () => {
                stream.read_bytes_async(READ_CHUNK_BYTES, GLib.PRIORITY_DEFAULT, op.cancellable, (s, res2) => {
                    let chunk;
                    try {
                        chunk = s.read_bytes_finish(res2).toArray();
                    } catch (e) {
                        closeQuietly(stream);
                        op.finish(e);
                        return;
                    }
                    if (op.finished || chunk.length === 0) {
                        closeQuietly(stream);
                        if (!op.finished)
                            onDone(concatChunks(chunks, total));
                        return;
                    }
                    total += chunk.length;
                    if (total > maxBytes) {
                        closeQuietly(stream);
                        op.finish(new Error(`the file is larger than ${maxBytes} bytes`));
                        return;
                    }
                    chunks.push(chunk);
                    readMore();
                });
            };
            readMore();
        });
    }

    _setOwner(source) {
        // owner-changed is emitted synchronously by set_owner().
        this._ownSource = source;
        this._selection.set_owner(Meta.SelectionType.SELECTION_CLIPBOARD, source);
    }

    // ---- reading one format to a file --------------------------------------

    // serial: the ClipboardChanged serial the caller checked the content for; the
    // read fails with ...Error.ClipboardChanged if the clipboard has changed since,
    // also while it is being read. 0 reads whatever is on the clipboard.
    ReadToFileAsync([mime, fileName, maxBytes, serial], invocation) {
        let file;
        try {
            if (serial !== 0 && serial !== this._serial)
                throw namedError('ClipboardChanged', 'the clipboard changed');
            file = this._file(fileName);
            const mimes = this._selection.get_mimetypes(Meta.SelectionType.SELECTION_CLIPBOARD);
            if (!mimes.includes(mime))
                throw new Error(`the clipboard has no ${mime}`);
        } catch (e) {
            returnError(invocation, e);
            return;
        }
        const op = this._startOp(FILE_READ_TIMEOUT_MS, (error, size, truncated) => {
            this._readOps.delete(op);
            if (error) {
                deleteQuietly(file);
                returnError(invocation, error);
            } else {
                invocation.return_value(tuple(['t', size], ['b', truncated]));
            }
        });
        this._readOps.add(op);
        this._readIntoFile(op, mime, file, Math.min(maxBytes, MAX_READ_BYTES), FILE_READ_TIMEOUT_MS,
            (size, truncated) => op.finish(null, size, truncated));
    }

    _file(fileName) {
        if (!FILE_NAME_RE.test(fileName))
            throw new Error('a plain file name is expected');
        GLib.mkdir_with_parents(FILE_DIR, 0o700);
        return Gio.File.new_for_path(GLib.build_filenamev([FILE_DIR, fileName]));
    }

    // ---- sending keys ----------------------------------------------------

    // Types accelerator once delayMs have passed and every earlier call is done,
    // and replies then. With a window_id (as FocusedWindow gives it), the keys go
    // only to that window: if another one has the focus before a key is pressed,
    // the keys held so far are released and the call fails with
    // ...Error.FocusChanged.
    SendKeysAsync([accelerator, delayMs, windowId], invocation) {
        let entry;
        try {
            if (delayMs > MAX_KEY_DELAY_MS)
                throw new Error(`a delay of at most ${MAX_KEY_DELAY_MS} ms is allowed`);
            if (this._keyQueue.length >= MAX_WAITING_KEY_SEQUENCES)
                throw namedError('Busy', 'too many key sequences are waiting');
            entry = {keys: this._acceleratorKeyvals(accelerator), windowId, invocation, ready: delayMs === 0};
        } catch (e) {
            returnError(invocation, e);
            return;
        }
        this._keyQueue.push(entry);
        if (!entry.ready) {
            const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
                this._timeoutIds.delete(id);
                entry.ready = true;
                this._runKeyQueue();
                return GLib.SOURCE_REMOVE;
            });
            this._timeoutIds.add(id);
        }
        this._runKeyQueue();
    }

    // One sequence at a time: interleaved, two would press each other's keys.
    _runKeyQueue() {
        if (this._keySequence || this._keyQueue.length === 0 || !this._keyQueue[0].ready)
            return;
        const entry = this._keyQueue.shift();
        this._keySequence = entry;
        this._pressKeys(entry, error => {
            this._keySequence = null;
            try {
                if (error)
                    returnError(entry.invocation, error);
                else
                    entry.invocation.return_value(null);
            } catch (e) {
                log(`replying to SendKeys failed: ${e.message}`);
            }
            this._runKeyQueue();
        });
    }

    _acceleratorKeyvals(accelerator) {
        let [keyval, mods] = Gtk.accelerator_parse(accelerator);
        if (!keyval)
            throw new Error(`not a valid shortcut: ${accelerator}`);
        const keys = [];
        for (const [mask, name] of KEY_MODIFIERS) {
            if (mods & mask)
                keys.push(Clutter[`KEY_${name}`]);
            mods &= ~mask;
        }
        if (mods)
            throw new Error(`a modifier of ${accelerator} cannot be typed`);
        keys.push(keyval);
        return keys;
    }

    // The screensaver as org.cinnamon.ScreenSaver reports it: Cinnamon 6.6 runs it
    // as a separate program, whose window may never take the focus.
    _watchScreensaver() {
        const bus = Gio.DBus.session;
        bus.call(SCREENSAVER_NAME, SCREENSAVER_PATH, SCREENSAVER_NAME, 'GetActive', null,
            new GLib.VariantType('(b)'), Gio.DBusCallFlags.NO_AUTO_START, 2000, null, (b, res) => {
                try {
                    [this._screensaverActive] = b.call_finish(res).deepUnpack();
                } catch (e) {
                    // no screensaver running
                }
            });
        return bus.signal_subscribe(SCREENSAVER_NAME, SCREENSAVER_NAME, 'ActiveChanged', SCREENSAVER_PATH,
            null, Gio.DBusSignalFlags.NONE, (b, sender, path, iface, signal, params) => {
                [this._screensaverActive] = params.deepUnpack();
            });
    }

    // Why a key pressed now would not reach the focused window, or ''. While the
    // screensaver, a Cinnamon menu, the window switcher or a dialog holds the
    // keyboard (a modal grab), Muffin still names the window that had the focus.
    _keyboardTakenBy() {
        const Main = imports.ui.main;
        const saver = Main.screensaverController; // Cinnamon 6.8
        if (this._screensaverActive || (saver && (saver.active || saver.locked)))
            return 'the screensaver is shown';
        if (Main.modalCount > 0)
            return 'Cinnamon has the keyboard';
        return '';
    }

    _focusIs(windowId) {
        if (!windowId)
            return true;
        const win = global.display.focus_window;
        return Boolean(win) && String(win.get_id()) === windowId;
    }

    // Presses keys in order and releases them in reverse, then calls done(error).
    _pressKeys(entry, done) {
        if (!this._virtualKeyboard) {
            const seat = Clutter.get_default_backend().get_default_seat();
            this._virtualKeyboard = seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
        }
        // On Wayland, Muffin updates the modifier state as soon as an event is
        // queued but delivers the key events later, so keys sent in one go reach
        // Wayland clients with the wrong modifiers (Ctrl+V arrives as plain v).
        // Send one event per step with a short pause in between.
        const kb = this._virtualKeyboard;
        const steps = [
            ...entry.keys.map(key => [key, Clutter.KeyState.PRESSED]),
            ...[...entry.keys].reverse().map(key => [key, Clutter.KeyState.RELEASED]),
        ];
        let error = null;
        const sendStep = () => {
            const [key, state] = steps.shift();
            const takenBy = state === Clutter.KeyState.PRESSED ? this._keyboardTakenBy() : '';
            if (state === Clutter.KeyState.PRESSED && (takenBy || !this._focusIs(entry.windowId))) {
                // The same error: the caller may try again a little later.
                error = namedError('FocusChanged', takenBy || 'another window has the focus');
                // Release what is held, from the next step on.
                steps.length = 0;
                for (const held of [...this._pressedKeys].reverse())
                    steps.push([held, Clutter.KeyState.RELEASED]);
                return steps.length > 0;
            }
            kb.notify_keyval(GLib.get_monotonic_time(), key, state);
            if (state === Clutter.KeyState.PRESSED)
                this._pressedKeys.push(key);
            else
                this._pressedKeys = this._pressedKeys.filter(k => k !== key);
            return steps.length > 0;
        };
        let more;
        try {
            more = sendStep();
        } catch (e) {
            this._releaseKeys();
            done(e);
            return;
        }
        if (!more) {
            done(error);
            return;
        }
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, KEY_STEP_MS, () => {
            try {
                more = sendStep();
            } catch (e) {
                log(`sending keys failed: ${e.message}`);
                this._releaseKeys();
                error = e;
                more = false;
            }
            if (more)
                return GLib.SOURCE_CONTINUE;
            this._timeoutIds.delete(id);
            done(error);
            return GLib.SOURCE_REMOVE;
        });
        this._timeoutIds.add(id);
    }

    // Releases every key still held, so none stays down.
    _releaseKeys() {
        const held = this._pressedKeys.reverse();
        this._pressedKeys = [];
        for (const key of held) {
            try {
                this._virtualKeyboard.notify_keyval(GLib.get_monotonic_time(), key, Clutter.KeyState.RELEASED);
            } catch (e) {
                log(`releasing a key failed: ${e.message}`);
            }
        }
    }

    // ---- cleanup ---------------------------------------------------------

    destroy() {
        [...this._ops].forEach(op => op.cancel());
        this._timeoutIds.forEach(id => GLib.source_remove(id));
        this._timeoutIds.clear();
        this._releaseKeys();
        if (this._screensaverSignalId)
            Gio.DBus.session.signal_unsubscribe(this._screensaverSignalId);
        this._screensaverSignalId = 0;
        const waiting = [...this._keyQueue, ...(this._keySequence ? [this._keySequence] : [])];
        this._keyQueue = [];
        this._keySequence = null;
        for (const entry of waiting) {
            try {
                entry.invocation.return_dbus_error(ERROR_NAME, 'the bridge stopped');
            } catch (e) {
                // the caller is gone
            }
        }
        this._cancelClearedReport();
        this._cancelPlacement();
        if (this._ownerChangedId)
            this._selection.disconnect(this._ownerChangedId);
        this._ownerChangedId = 0;
        if (this._nameId)
            Gio.bus_unown_name(this._nameId);
        this._nameId = 0;
        this._dbus.unexport();
        this._virtualKeyboard = null;
        log('stopped');
    }
}

let bridge = null;

function init(metadata) {
}

function enable() {
    try {
        bridge = new Bridge();
    } catch (e) {
        log(`starting failed: ${e.message}`);
        bridge = null;
    }
}

function disable() {
    if (bridge)
        bridge.destroy();
    bridge = null;
}
