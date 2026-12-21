// SPDX-License-Identifier: GPL-3.0-or-later
//
// Bridge between Cinnamon and the Cinnamon Clipboard app, as a Cinnamon
// extension (no panel icon). The app uses it only in Wayland sessions.
//
// Runs inside the Cinnamon process (the compositor), where the clipboard can
// be watched and keys can be sent on Wayland as well as on X11. It offers what
// the Wayland version of the app needs:
//
//   ClipboardChanged signal   clipboard changes, with the text (capped)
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
// freeze the whole desktop: reads are capped and time out, an older read is
// cancelled when the clipboard changes again, nothing loops, and every handler
// catches its own errors. Large data goes through files, not D-Bus messages.
//
// The bridge offers one format per copy: Muffin's memory clipboard source holds
// one, and gjs cannot implement a source of its own (it refuses to override
// MetaSelectionSource.read_async, a virtual function with a callback). A copy
// in several formats, such as files for Nemo, is made by an X11 program on
// Xwayland instead: Muffin hands it on to Wayland windows.

const Clutter = imports.gi.Clutter;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
const Gtk = imports.gi.Gtk; // only for Gtk.accelerator_parse()
const Meta = imports.gi.Meta;

const BRIDGE_VERSION = '0.7';
const BUS_NAME = 'io.github.xsak.CinnamonClipboard.Bridge';
const OBJECT_PATH = '/io/github/xsak/CinnamonClipboard/Bridge';
const ERROR_NAME = 'io.github.xsak.CinnamonClipboard.Bridge.Error';

// Text sent with ClipboardChanged is cut at this many bytes.
const MAX_SIGNAL_TEXT_BYTES = 1024 * 1024;
// A clipboard owner that has not delivered its data by then is given up on.
const CHANGE_READ_TIMEOUT_MS = 2000;
// Pause between the key events of one SendKeys, see _pressKeys().
const KEY_STEP_MS = 20;
// On Wayland a window that copies again first drops its old clipboard content,
// so Muffin reports an empty clipboard just before the new one. An empty
// clipboard is reported only if no new owner follows within this time.
const CLEARED_DELAY_MS = 100;
const FILE_READ_TIMEOUT_MS = 10000;
// Muffin's size-limited transfer returns no data at all once an X11 owner
// switches to an incremental transfer (INCR, above about 256 kB), and an X11
// read ignores its cancellable. So larger data is read without a limit straight
// into a file, cut off at the limit by a size watcher, and every read has a
// timer that reports the result itself; a late answer is then ignored.
const SIZE_WATCH_INTERVAL_MS = 100;
// SetContent refuses larger files: the data is held in Cinnamon's memory.
const MAX_SET_CONTENT_BYTES = 64 * 1024 * 1024;
const TEXT_MIMES = ['text/plain;charset=utf-8', 'UTF8_STRING', 'text/plain', 'STRING'];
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
      <arg type="t" direction="out" name="size"/>
      <arg type="b" direction="out" name="truncated"/>
    </method>
    <method name="SendKeys">
      <arg type="s" direction="in" name="accelerator"/>
      <arg type="u" direction="in" name="delay_ms"/>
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
      <arg type="s" name="text"/>
      <arg type="b" name="own"/>
      <arg type="s" name="status"/>
      <arg type="u" name="serial"/>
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

function readStart(file, maxBytes) {
    const stream = file.read(null);
    try {
        return stream.read_bytes(maxBytes, null).toArray();
    } finally {
        stream.close(null);
    }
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
        this._changeRead = null;      // the read of the current clipboard change
        this._ops = new Set();        // every unfinished read, see _startOp()
        this._timeoutIds = new Set(); // SendKeys delays
        this._virtualKeyboard = null;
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

    _onOwnerChanged(selection, type, source) {
        try {
            if (type !== Meta.SelectionType.SELECTION_CLIPBOARD)
                return;
            this._cancelChangeRead();
            this._cancelClearedReport();
            const serial = ++this._serial;
            if (!source) {
                this._clearedId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, CLEARED_DELAY_MS, () => {
                    this._clearedId = 0;
                    this._emitChanged([], '', false, 'cleared', serial);
                    return GLib.SOURCE_REMOVE;
                });
                return;
            }
            const own = source === this._ownSource;
            const mimes = this._selection.get_mimetypes(type);
            const textMime = TEXT_MIMES.find(m => mimes.includes(m));
            if (!textMime) {
                this._emitChanged(mimes, '', own, 'no-text', serial);
                return;
            }
            this._readChangeText(mimes, textMime, own, serial);
        } catch (e) {
            log(`owner-changed failed: ${e.message}`);
        }
    }

    _readChangeText(mimes, textMime, own, serial) {
        const op = this._startOp(CHANGE_READ_TIMEOUT_MS, (error, data, truncated) => {
            if (this._changeRead === op)
                this._changeRead = null;
            if (op.superseded)
                return; // a newer change is being read
            let text = '';
            let status = 'ok';
            if (error) {
                status = op.timedOut ? 'timeout' : `failed: ${error.message}`;
            } else {
                text = new TextDecoder().decode(data);
                if (truncated)
                    status = 'truncated';
                else if (data.length === 0)
                    // Text was offered but none came: on Wayland, the copy Muffin
                    // keeps of a clipboard whose owner quit before answering.
                    status = 'empty';
            }
            this._emitChanged(mimes, text, own, status, serial);
        });
        this._changeRead = op;

        const out = Gio.MemoryOutputStream.new_resizable();
        this._selection.transfer_async(
            Meta.SelectionType.SELECTION_CLIPBOARD, textMime, MAX_SIGNAL_TEXT_BYTES + 1,
            out, op.cancellable, (sel, res) => {
                if (op.finished)
                    return;
                try {
                    sel.transfer_finish(res);
                    out.close(null);
                    const data = out.steal_as_bytes().toArray();
                    if (data.length > 0) {
                        op.finish(null, data.subarray(0, MAX_SIGNAL_TEXT_BYTES),
                            data.length > MAX_SIGNAL_TEXT_BYTES);
                        return;
                    }
                } catch (e) {
                    op.finish(e);
                    return;
                }
                // No data: possibly an incremental X11 transfer, which Muffin
                // only delivers without a size limit. Read it through a file.
                const file = Gio.File.new_for_path(GLib.build_filenamev([FILE_DIR, '.change-text']));
                this._readIntoFile(op, textMime, file, MAX_SIGNAL_TEXT_BYTES, FILE_READ_TIMEOUT_MS,
                    (size, truncated) => {
                        let data;
                        try {
                            data = readStart(file, MAX_SIGNAL_TEXT_BYTES);
                        } catch (e) {
                            op.finish(e);
                            return;
                        } finally {
                            deleteQuietly(file);
                        }
                        op.finish(null, data, truncated);
                    });
            });
    }

    _cancelClearedReport() {
        if (this._clearedId)
            GLib.source_remove(this._clearedId);
        this._clearedId = 0;
    }

    _cancelChangeRead() {
        if (this._changeRead)
            this._changeRead.cancel();
        this._changeRead = null;
    }

    // ---- reads with a timeout --------------------------------------------

    // Starts tracking a read. op.finish(error, ...results) calls done() once:
    // later calls, such as a late answer after the timeout, are ignored.
    _startOp(timeoutMs, done) {
        const op = {
            cancellable: new Gio.Cancellable(),
            finished: false,
            timedOut: false,
            superseded: false,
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
            op.superseded = true;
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
        op.setTimeout(timeoutMs);
        GLib.mkdir_with_parents(FILE_DIR, 0o700);
        file.replace_async(null, false,
            Gio.FileCreateFlags.PRIVATE | Gio.FileCreateFlags.REPLACE_DESTINATION,
            GLib.PRIORITY_DEFAULT, op.cancellable, (f, res) => {
                if (op.finished)
                    return;
                let stream;
                try {
                    stream = f.replace_finish(res);
                } catch (e) {
                    op.finish(e);
                    return;
                }
                op.watchId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SIZE_WATCH_INTERVAL_MS, () => {
                    const size = fileSize(f);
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
                        if (op.finished)
                            return;
                        try {
                            sel.transfer_finish(res2);
                        } catch (e) {
                            op.finish(e);
                            return;
                        }
                        const size = fileSize(f);
                        onDone(size, size > maxBytes);
                    });
            });
    }

    _emitChanged(mimes, text, own, status, serial) {
        try {
            this._dbus.emit_signal('ClipboardChanged', tuple(
                ['as', mimes], ['s', text], ['b', own], ['s', status], ['u', serial]));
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
        const bytes = new GLib.Bytes(new TextEncoder().encode(text));
        this._setOwner(Meta.SelectionSourceMemory.new('text/plain;charset=utf-8', bytes));
    }

    SetContentAsync([mime, fileName], invocation) {
        let file;
        try {
            file = this._file(fileName);
        } catch (e) {
            invocation.return_dbus_error(ERROR_NAME, e.message);
            return;
        }
        const op = this._startOp(FILE_READ_TIMEOUT_MS, (error, contents) => {
            try {
                if (error)
                    throw error;
                if (contents.length > MAX_SET_CONTENT_BYTES)
                    throw new Error(`file is larger than ${MAX_SET_CONTENT_BYTES} bytes`);
                this._setOwner(Meta.SelectionSourceMemory.new(mime, new GLib.Bytes(contents)));
                invocation.return_value(null);
            } catch (e) {
                invocation.return_dbus_error(ERROR_NAME, e.message);
            }
        });
        file.load_contents_async(op.cancellable, (f, res) => {
            if (op.finished)
                return;
            try {
                op.finish(null, f.load_contents_finish(res)[1]);
            } catch (e) {
                op.finish(e);
            }
        });
    }

    _setOwner(source) {
        // owner-changed is emitted synchronously by set_owner().
        this._ownSource = source;
        this._selection.set_owner(Meta.SelectionType.SELECTION_CLIPBOARD, source);
    }

    // ---- reading one format to a file --------------------------------------

    ReadToFileAsync([mime, fileName, maxBytes], invocation) {
        let file;
        try {
            file = this._file(fileName);
            const mimes = this._selection.get_mimetypes(Meta.SelectionType.SELECTION_CLIPBOARD);
            if (!mimes.includes(mime))
                throw new Error(`the clipboard has no ${mime}`);
        } catch (e) {
            invocation.return_dbus_error(ERROR_NAME, e.message);
            return;
        }
        const op = this._startOp(FILE_READ_TIMEOUT_MS, (error, size, truncated) => {
            if (error) {
                deleteQuietly(file);
                invocation.return_dbus_error(ERROR_NAME, error.message);
            } else {
                invocation.return_value(tuple(['t', size], ['b', truncated]));
            }
        });
        this._readIntoFile(op, mime, file, maxBytes, FILE_READ_TIMEOUT_MS,
            (size, truncated) => op.finish(null, size, truncated));
    }

    _file(fileName) {
        if (!FILE_NAME_RE.test(fileName))
            throw new Error('a plain file name is expected');
        GLib.mkdir_with_parents(FILE_DIR, 0o700);
        return Gio.File.new_for_path(GLib.build_filenamev([FILE_DIR, fileName]));
    }

    // ---- sending keys ----------------------------------------------------

    SendKeys(accelerator, delayMs) {
        const keys = this._acceleratorKeyvals(accelerator);
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, Math.max(0, delayMs), () => {
            this._timeoutIds.delete(id);
            try {
                this._pressKeys(keys);
            } catch (e) {
                log(`sending keys failed: ${e.message}`);
            }
            return GLib.SOURCE_REMOVE;
        });
        this._timeoutIds.add(id);
    }

    _acceleratorKeyvals(accelerator) {
        const [keyval, mods] = Gtk.accelerator_parse(accelerator);
        if (!keyval)
            throw new Error(`not a valid shortcut: ${accelerator}`);
        const keys = [];
        if (mods & 4 /* CONTROL_MASK */)
            keys.push(Clutter.KEY_Control_L);
        if (mods & 1 /* SHIFT_MASK */)
            keys.push(Clutter.KEY_Shift_L);
        if (mods & 8 /* MOD1_MASK, Alt */)
            keys.push(Clutter.KEY_Alt_L);
        if (mods & ((1 << 26) /* SUPER_MASK */ | (1 << 6) /* MOD4_MASK */))
            keys.push(Clutter.KEY_Super_L);
        keys.push(keyval);
        return keys;
    }

    _pressKeys(keys) {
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
            ...keys.map(key => [key, Clutter.KeyState.PRESSED]),
            ...[...keys].reverse().map(key => [key, Clutter.KeyState.RELEASED]),
        ];
        const sendStep = () => {
            const [key, state] = steps.shift();
            kb.notify_keyval(GLib.get_monotonic_time(), key, state);
            return steps.length > 0;
        };
        sendStep();
        if (steps.length === 0)
            return;
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, KEY_STEP_MS, () => {
            let more = false;
            try {
                more = sendStep();
            } catch (e) {
                log(`sending keys failed: ${e.message}`);
            }
            if (!more)
                this._timeoutIds.delete(id);
            return more ? GLib.SOURCE_CONTINUE : GLib.SOURCE_REMOVE;
        });
        this._timeoutIds.add(id);
    }

    // ---- cleanup ---------------------------------------------------------

    destroy() {
        this._changeRead = null;
        [...this._ops].forEach(op => op.cancel());
        this._timeoutIds.forEach(id => GLib.source_remove(id));
        this._timeoutIds.clear();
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
