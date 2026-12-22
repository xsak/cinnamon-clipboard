# Cinnamon Clipboard

> [!NOTE]
> ![WARN: LLM Generated](llm_generated.svg)<br/>
> This projectis is "inherited" from [Vaider13](https://github.com/Vaider13) and it is an AI developed codebase! All due credits goes to him.

A lightweight clipboard manager for Linux desktop environments, designed to integrate naturally with Cinnamon and other GTK-based desktops.

Cinnamon Clipboard maintains a persistent history of copied content and provides quick access to previously copied items through a system tray menu.

## Features

- Persistent clipboard history using SQLite.
- Support for:
  - Plain text.
  - Images.
  - Files and folders.
- Image previews.
- Search through clipboard history.
- Temporary clipboard history mode for sessions where you don't want to keep a persistent history.
- Pin important items to keep them at the top of the history.
- One-click copy back to the system clipboard.
- Delete individual items or clear the entire history.
- System tray integration.
- Quick menu for fast access to recent clipboard items, with keyboard navigation, type-to-search and a choice of three widths.
- Configurable initial focus, contributed by @xsak..
- Optional automatic paste when selecting an item from the menu, contributed by @xsak.
- Configurable global keyboard shortcut.
- Desktop notifications when previously copied files or images are unavailable.
- Privacy filter for clipboard content marked as sensitive by supported password managers.
- Ignore list: copies made in chosen applications (password managers by default) are never recorded.
- One-click pause of history recording from the quick menu.
- Native GTK integration with Linux desktop environments.
- File clipboard interoperability with common Linux file managers using X11 clipboard targets.
- Works in Cinnamon's Wayland session too, through a small Cinnamon extension that comes with the app.
- Automatic checks for new releases published on GitHub.
- Native desktop notifications when an update is available.
- Manual update checks and release information from the application preferences.
- Configurable automatic update checks, where supported by the installation method.

## Screenshots

![Main window](screenshots/main-window.png)

![Preferences](screenshots/preferences.png)

![Tray menu](screenshots/tray-menu.png)

## Requirements

- Linux
- Python 3.12 or newer
- GTK 3
- Python GObject (PyGObject)
- python-xlib
- A compatible Linux desktop environment
- For a Wayland session: Cinnamon 6.6 or newer

Cinnamon Clipboard is designed primarily for Cinnamon, with support for other GTK-based desktop environments such as Xfce and MATE in X11 sessions. Of the Wayland sessions, only Cinnamon's is supported: see [Wayland sessions](#wayland-sessions).

## Installation

### Debian / Ubuntu / Linux Mint — `.deb` package

Download the latest `.deb` package from the project's [GitHub Releases page](https://github.com/xsak/cinnamon-clipboard/releases).

Install it with:

```bash
sudo apt install ./cinnamon-clipboard_1.3.7_all.deb
```

The package installs the application, desktop entry, icon, available translation catalogs, and the Cinnamon extension the app needs in a Wayland session.

### From source

Clone the repository:

```bash
git clone https://github.com/xsak/cinnamon-clipboard.git
cd cinnamon-clipboard
```

Create and activate a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

Install the Python dependencies required by the application:

```bash
pip install PyGObject python-xlib
```

Depending on your distribution, PyGObject may also require GTK and GObject Introspection development packages provided by the system package manager.

Compile the translations (the compiled `.mo` files are not kept in Git):

```bash
for po in locale/*/LC_MESSAGES/cinnamon-clipboard.po; do msgfmt "$po" -o "${po%.po}.mo"; done
```

Run the application from the repository root:

```bash
PYTHONPATH=src python3 -m cinnamon_clipboard.app
```

Display the application version:

```bash
PYTHONPATH=src python3 -m cinnamon_clipboard.app --version
```

Run the tests (they need a display; on a machine without one, put `xvfb-run -a` before `python3`):

```bash
PYTHONPATH=src python3 -m unittest discover -s src/tests -t src
```

## Languages

Cinnamon Clipboard includes translations for the following languages:

- English
- Spanish
- Hungarian contributed by @xsak.
- Italian
- Portuguese (Brazil)
- French
- German
- Russian
- Japanese

The application uses the available system locale to select the appropriate translation. English is used as the fallback when a translation is unavailable.

Translation notes:
Some translations were generated with the assistance of AI and may contain inaccuracies or wording that could be improved. Other translations were reviewed or contributed by community members.

## Building the Debian package

The package is built from the standard `debian/` directory with `dpkg-buildpackage`. Install the build tools once:

```bash
sudo apt install debhelper gettext
```

Then build with the wrapper script:

```bash
bash build_deb.sh
```

The resulting `.deb` package is created in the project root.

Generated build files and Debian packages are intentionally excluded from version control.

### Releasing a new version

The version is kept in two places, and the build stops if they differ:

1. `src/cinnamon_clipboard/_version.py`
2. `debian/changelog` (add an entry, for example with `dch -v 1.3.4`)

Pre-releases use `~`, so they sort before the final release: `1.3.4~beta1` < `1.3.4~rc1` < `1.3.4`. Tag them on GitHub with `-` instead, because Git tags cannot contain `~` (for example `v1.3.4-beta1`). Publishing a GitHub release runs the tests, then builds the `.deb` and attaches it automatically; the workflow checks that the tag matches `debian/changelog`.

## Clipboard and file handling

Text and image clipboard entries are stored in the application's local history database.

For files and folders, Cinnamon Clipboard stores their paths rather than copying the actual file contents into the history database.

Copied files can also be pasted as text, for example into a terminal or a text editor: their paths are given on one line, separated by spaces and quoted for the shell where needed (`'/home/me/my file.txt' /home/me/notes.txt`).

Moving or deleting a file after it has been copied may make the corresponding history entry unavailable. When this happens, Cinnamon Clipboard displays a notification instead of silently failing.

File clipboard support uses X11 clipboard targets and has been tested with common Linux file managers. Compatibility may vary depending on the file manager and desktop session. In Cinnamon's Wayland session, files are put on the clipboard through Xwayland, and Wayland applications receive them from there.

## Wayland sessions

On Wayland, an ordinary application can neither see clipboard changes nor type a paste shortcut into another window. In Cinnamon's Wayland session, Cinnamon Clipboard therefore works through the **Cinnamon Clipboard bridge**, a Cinnamon extension without an icon or settings that runs inside Cinnamon and passes the clipboard, the paste keys and the menu position to the app over D-Bus. In X11 sessions the extension is not used.

- The `.deb` package installs the extension for all users in `/usr/share/cinnamon/extensions/`. When run from source, the app copies it to `~/.local/share/cinnamon/extensions/`.
- The first time the app starts in a Wayland session, it asks whether to turn the extension on. **Turn on** enables it right away. With **Not now**, it is not asked again: enable **Cinnamon Clipboard bridge** in **System Settings → Extensions** later.
- Until the extension runs, the app cannot record copies, and a notification says so.
- After an upgrade, a running Cinnamon may keep the older extension. The app reloads it, and if that is not enough, a notification asks you to log out and back in.
- The global shortcut is a Cinnamon custom shortcut, **Cinnamon Clipboard**, in **System Settings → Keyboard → Shortcuts → Custom Shortcuts**. It runs `cinnamon-clipboard --menu`. The app keeps it in step with its own setting; change it in the app's preferences.
- The quick menu opens at the pointer, as on X11.

Limitations:

- Other Wayland compositors (GNOME, KDE Plasma, sway and others) are not supported.
- Removing the package leaves the custom shortcut and the extension's entry in each user's settings. Delete the shortcut in **System Settings → Keyboard → Shortcuts → Custom Shortcuts**.

### What the extension allows

The extension offers its service on the session D-Bus, and that service is not limited to Cinnamon Clipboard: any program running under your account can call it. Such a program can read the clipboard, put something on it and type keys into the focused window. That is about the access every program has in an X11 session, and a program running as you can also read the history database directly.

The extension and the app limit what such a call can do:

- The notice of a clipboard change names only the formats and the window it came from, never the content.
- Keys are typed only into the window the caller names. Typing stops, and any keys held are released, when another window gets the focus, the screen is locked or a Cinnamon menu, dialog or window switcher holds the keyboard.
- Reads and writes have size and time limits, and a read fails if the clipboard has changed since the caller was notified.
- Files pass only through a private folder, `$XDG_RUNTIME_DIR/cinnamon-clipboard-bridge`, which must belong to you; links are refused.
- The app uses the bridge only when Cinnamon itself provides it, so another program cannot pose as the bridge and receive what the app copies.

None of this keeps out a program that already runs under your account: it has other ways to reach your data. If you do not use Cinnamon Clipboard in a Wayland session, turn the extension off in **System Settings → Extensions**.

## Keyboard shortcuts

The global keyboard shortcut can be configured from the application's preferences.

Shortcut availability and behavior depend on the desktop environment and its existing global keybindings. In Cinnamon's Wayland session, the shortcut is a Cinnamon custom shortcut: see [Wayland sessions](#wayland-sessions).

### Pasting into terminals

With **Paste automatically when selecting an item** turned on, the item is pasted with Ctrl+V, except in terminals, where text and files are pasted with Ctrl+Shift+V. Images always get Ctrl+V: terminals cannot paste images, but programs running in a terminal may read the image from the clipboard on Ctrl+V.

The terminals are listed under **Preferences → System and Shortcut → Terminal applications** as window class names (find one with `xprop WM_CLASS` and a click on the window). The list comes pre-filled with common terminals, including GNOME Terminal, Velocitty (Linux Mint 27), Konsole, Tilix, Alacritty, kitty, WezTerm, Ghostty, Rio, Warp and foot. A reverse-DNS class name such as WezTerm's `org.wezfurlong.wezterm` also matches its last part, `wezterm`. As long as the list is left unchanged, terminals added to it in later versions apply automatically.

If a terminal pastes with another shortcut, add it after an equals sign, in the same format as the global shortcut. For example, kitty with `kitty_mod ctrl+super` in `kitty.conf` pastes with Ctrl+Super+V:

```text
alacritty, kitty=<Ctrl><Super>v, xterm=<Shift>Insert
```

A paste shortcut needs Ctrl, Shift, Alt or Super with a key. If one saved in `config.json` does not, Ctrl+Shift+V is used instead.

## Data and privacy

Cinnamon Clipboard stores its clipboard history locally. No cloud service or external account is required.

Clipboard contents are stored on the local machine unless the user explicitly copies or moves them elsewhere. The history database and saved images are readable only by your own user account. As with any local clipboard history, stored content may be accessible to other processes or users who have sufficient access to the same account.

The application includes a privacy filter that checks for the `x-kde-passwordManagerHint` clipboard metadata used by supported password managers to identify sensitive content.

**This filter is a best-effort measure, not a universal security guarantee.** Not every password manager or sensitive application necessarily provides this metadata. If the metadata is missing or cannot be read, sensitive content may still be recorded in the history.

Users should not treat the privacy filter as a substitute for the security features of their password manager or operating system.

Copies made in the applications listed under **Preferences → History and Privacy → Ignored applications** are never recorded. The list holds window class names (find one with `xprop WM_CLASS` and a click on the window) and comes pre-filled with common password managers: KeePassXC, KeePass 2, Bitwarden, 1Password, Enpass and Passwords and Keys (Seahorse). The pause button in the quick menu stops recording entirely until you click it again.

In a Wayland session, see [What the extension allows](#what-the-extension-allows) for what other programs can do through the Cinnamon extension.

Deleted history items are overwritten inside the database file (SQLite `secure_delete`), so they cannot be recovered from `history.db`.

### Network access

The only network connection the application makes on its own is the update check: at startup it asks the GitHub API for the latest release of this project. GitHub sees your IP address and the application name; no clipboard content or settings are sent. The welcome wizard asks whether to enable it, and it can be turned off at any time under **Preferences → Updates → Check for updates at startup**.

## Development and AI assistance

A substantial part of Cinnamon Clipboard was developed with assistance from artificial intelligence tools.

AI assistance was used during implementation and problem-solving. The project was tested and refined through practical use, with development decisions, testing, corrections, and release preparation carried out as part of the project owner's work.

This disclosure is included to be transparent about how the project was developed.

## License

Cinnamon Clipboard is free software licensed under the **GNU General Public License, version 3 or later (GPL-3.0-or-later)**.

See the [`LICENSE`](LICENSE) file for the complete license text.

## Maintainer

**Akos Keresztes** ([xsak](https://github.com/xsak))

* Repository: [xsak/cinnamon-clipboard](https://github.com/xsak/cinnamon-clipboard)
* Releases: [Download Cinnamon Clipboard](https://github.com/xsak/cinnamon-clipboard/releases)

## Original Author

**Pablo / Vaider13**

* GitHub: [Vaider13](https://github.com/Vaider13)
