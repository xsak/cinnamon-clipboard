# Changelog

## [Unreleased]

### Added
- Cinnamon's Wayland session is supported. The app works there through the Cinnamon Clipboard bridge, a Cinnamon extension that comes with it. It records copies of text, images and files, pastes automatically, and opens the quick menu at the pointer. On the first start in a Wayland session, the app offers to turn the extension on. See "Wayland sessions" in the README.
- `cinnamon-clipboard --menu` opens the quick menu of the running app, or starts the app with the menu open. On Wayland the global shortcut is a Cinnamon custom shortcut that runs it.
- A copy of more than 10,000 files is not recorded, and a notification says so: the app looks up every copied file on disk while it waits, which took 0.2 s for 50,000 files on a fast disk, and much longer on a slow or network drive. The limit can be changed with `max_files` in `config.json`.

### Changed
- The clipboard code is split into a history store and one backend per session type (X11, Wayland). X11 sessions work as before.
- The main window and the quick menu build their text previews from the start of a text only, and the quick menu searches each item once per typed key instead of four times. Long texts no longer slow down showing and searching the history.

### Security
- On Wayland, other programs running under your account can call the Cinnamon extension as well. The README section "What the extension allows" and the dialog that offers to turn it on now say so, and the extension and the app limit what such a call can do:
  - The notice of a clipboard change no longer carries the copied text over the session bus. The app reads the text only after its checks: copies from password managers, from ignored applications and while recording is paused are never read.
  - Keys are typed only into the window the app names, one sequence at a time, and never while the screen is locked or a Cinnamon menu, dialog or window switcher holds the keyboard. Keys still held are released when the extension stops.
  - Reads and writes have size and time limits. A read gives up if the copying application sends nothing for 2 seconds, and fails if the clipboard has changed in the meantime. Images too large for the history are refused from their size, before they are decoded.
  - The app uses the extension only when Cinnamon itself provides it, and exchanges files with it only through a private folder that belongs to you.
- A password-manager hint that cannot be read, or is empty, now counts as secret, and the copy is not recorded. On Cinnamon 6.8's Wayland session, GTK 4 applications offer the hint empty.

### Fixed
- Copied files whose paths add up to more than about 256 KB (a few thousand files) could not be pasted on X11 or through Xwayland, and one failed paste request stopped the copied files from pasting at all. Large lists are now sent in pieces, and a failed request no longer affects the others.
- On Wayland without the Cinnamon extension, choosing an item in the quick menu moved it to the top but did not put it on the clipboard, because the menu closed first. It now copies before closing.
- When history entries whose image file was missing were removed at startup, the history showed that many fewer items until the next restart. Older items now take their places.
- An image whose save could not even be started stayed in the history, waiting to be saved. It is now removed with the "could not be saved" notification.
- On Wayland, a global shortcut without Ctrl, Alt or Super (for example V alone) is no longer set up as a Cinnamon shortcut, where it would have taken over typing that key.
- On Wayland, the app no longer freezes while it reads a copy. Before, the quick menu and the windows stopped responding until the copying application answered: up to 2 seconds for one that hangs, longer for a large image, and every time the app had to copy through GTK itself without the extension's help. The app now reads in the background and records the copy when the read is done.
- The `.deb` package no longer contains lint caches.
- Windows of the installed app were named "app.py": dialogs without a title showed it, and the window class did not match the desktop file, so the panel could not tell the windows belong to the Cinnamon Clipboard launcher. They are now named Cinnamon Clipboard.

## [1.3.7] - 2026-12-21

### Added
- Velocitty, the terminal of Linux Mint 27, is in the default "Terminal applications" list, so text and files are pasted into it with Ctrl+Shift+V. If you changed the list, add `velocitty` yourself.

### Changed
- A paste shortcut in `config.json` that cannot be typed (for example `<Meta>v`) now falls back to Ctrl+Shift+V instead of Ctrl+V, which a terminal inserts as a control character.

## [1.3.6] - 2026-12-20

### Fixed
- An image whose file could not even be created (for example on a full disk) stayed in the history forever, waiting to be saved, with its full-size copy in memory and no notification. Now it is removed and the notification says the image could not be saved, as for other save failures.
- Changing the history mode restarted the app without waiting for images still being written, which could leave a history entry without its image file. The restart now waits for them, and at startup history entries whose image file is missing are removed.
- Paste shortcuts in the "Terminal applications" list must use Ctrl, Shift, Alt or Super with a key. Before, `<Meta>v` was accepted but only V was typed, and a key without any modifier was accepted too. Such shortcuts are now marked as invalid, and one already saved in `config.json` falls back to Ctrl+V.
- Lists in the default settings, such as the terminal list, could be changed for every later use when one copy was changed.

### Changed
- The release workflow runs the tests before it builds the package, and the tests run in English whatever the desktop language and however they are started.
- The `.deb` keeps the GitHub update check: the package is published on GitHub Releases, not in an APT repository. This is now documented in the code.

## [1.3.5] - 2026-12-19

### Added
- Preferences → System and Shortcut has a "Tray menu width" setting: Normal (340 px, as before), Wide (440 px) or Extra wide (560 px). An invalid width in `config.json` falls back to Normal without resetting the other settings.
- Preferences → System and Shortcut has a "Terminal applications" list: text and files pasted into these applications use Ctrl+Shift+V, or a shortcut set per application (for example `kitty=<Ctrl><Super>v`). An invalid shortcut is marked and blocks saving. The default list includes Rio and Warp, and an unchanged list is not stored, so terminals added to the defaults later still apply.
- Copied files can be pasted as text: their paths, on one line and quoted for the shell where needed.
- Size limits: texts over 1,000,000 characters and images over 40 million pixels (an 8K image is 33 million) are not recorded, and a notification says so. The limits can be changed with `max_text_length` and `max_image_pixels` in `config.json`.

### Changed
- The keyboard shortcut opens the quick menu at the mouse pointer, below and to the right of it where it fits, on the monitor the pointer is on and without covering panels. Clicking the tray icon still opens it next to the icon. Before, the shortcut opened it next to the last clicked tray icon, or in the bottom-right corner of the first monitor if the icon had not been clicked yet.
- The quick menu list is a bit shorter: it can use up to 40% of the screen height (about 10 one-line items on a 1200 px screen) instead of half of it.
- Text previews in the quick menu wrap to the menu width and show at most three lines; the expand button appears only when there is more to show. File names use the full width before they are shortened.

### Fixed
- Long lines in quick menu previews are no longer broken in the middle of words.
- The quick menu is centred on the panel icon using its real width.
- Automatic paste into WezTerm sent Ctrl+V, which a terminal inserts as a control character: its window class `org.wezfurlong.wezterm` was not recognised. Dotted class names now also match their last part, in the terminal and ignored-application lists.
- Automatic paste of copied files into a terminal sent Ctrl+V and pasted nothing; it now uses the terminal's shortcut and pastes the paths.
- A copied image could appear twice in the history when the clipboard also offered a text form of it. Reported, with a regression test, by Pablo (Vaider13).
- Expanding a very long text item no longer freezes the app: the expanded view shows the first 5,000 characters (1,000,000 characters froze it for minutes), followed by how many more are not shown, with digits grouped the way the desktop language does. Pasting the item still uses the full text.
- Copying a large image no longer freezes the app while it is saved: the PNG file is written in the background (a 30-megapixel photo took about 4.5 seconds). If saving fails, the item is removed and a notification says so.

## [1.3.4] - 2026-11-03

### Added
- Ignored applications: copies made in listed applications are never recorded. The list is pre-filled with common password managers and can be edited in Preferences.
- A pause button in the quick menu and the main window turns history recording off and on. While paused, the main window shows a notice with a Resume button.
- The welcome wizard asks whether to check for updates at startup; the README documents what the update check sends.

### Changed
- The Debian package is now built from the standard `debian/` directory with `dpkg-buildpackage`; `build_deb.sh` is a thin wrapper and checks that `_version.py` matches `debian/changelog`.
- The package is now maintained by Akos Keresztes; update checks, the About dialog and the README point to `xsak/cinnamon-clipboard`.
- "Clear history" moved from the quick menu and the main window to Preferences → History and Privacy, and now asks for confirmation (Cancel is the default).
- The quick menu shows more items: the list can use up to half of the screen height (about 12 items on a 1200 px screen) instead of at most 460 px (7 items).
- Preferences shows the history mode as a single row with a Persistent | Temporary switch; the selected mode is described below the title.
- The update checker recognizes beta and release-candidate versions in both `1.3.4-beta1` and `1.3.4~beta1` form.
- The launcher and the autostart entry now share a single `.desktop` file, which also adds the Hungarian launcher name.
- RPM packaging was removed; Linux Mint is the supported target.

### Fixed
- The clipboard history database, its folder and saved images are now readable only by the current user.
- Copying files from the history no longer freezes the application or drops paste requests while waiting for the X server.
- "Paste on select" now pastes only into the window that was active when the quick menu opened. If focus does not return to it, the item is just copied.
- Deleted history items are always overwritten in the database file, whatever SQLite build is used.
- Images saved by older versions and the configuration folder are now readable only by the current user.
- Private folders are no longer changed through a symbolic link.
- The release workflow pins `actions/checkout` to a commit and no longer keeps the token in the checkout.
- Switching from temporary to persistent history no longer deletes the history.
- With "Focus first item when opening menu" turned off, the quick menu still keeps the first item selected, so Enter picks it.
- The quick menu shows a translated placeholder for images that cannot be displayed.
- All new text is translated into every supported language.

## [1.3.3] - 2026-11-01

### Added
- Automatically build and attach the Debian package to published GitHub Releases.

### Changed
- Updated the Hungarian translation.

## [1.3.2] - 2026-10-31

### Added
- Added info buttons to explain persistent and temporary history modes without cluttering the Preferences window.

### Fixed
- Fixed the history-mode info popovers so their descriptions are visible and readable.
- Correctly recognize release-candidate versions when checking for updates.

## [1.3.1] - 2026-10-30

### Fixed
- Updated and synchronized translations across all supported languages.

### Supported languages
English, Spanish, Italian, Brazilian Portuguese, French, German, Russian, Japanese, and Hungarian.