# Halyard

Use Proton Drive in GNOME Files. Sync folders for offline access, browse
your photo library and manage transfers from Halyard.

> **This is a third-party application not officially supported by Proton.**
> It is not affiliated with, endorsed by, or produced by Proton AG. It is built
> on Proton's open-source Drive SDK, but Proton provides no support for it.

![Halyard's Folders view with Photos and Activity tabs and folder sync progress](docs/screenshots/halyard.png)

## Features

- **Writable mount** — open My Files in GNOME Files at `~/Halyard Drive`.
  Browse on demand, edit files, move folders and send items to Drive Trash.
- **Offline access** — keep files, folders or all of My Files on this computer.
  Keep individual exceptions inside a folder. Halyard reuses existing folder pairs.
- **Two-way sync:** pair local and Proton Drive folders to sync additions,
  edits and deletions. Add multiple pairs and exclude files or folders by pattern.
- **Conflict handling:** keeps both versions when a file is edited on both
  sides, and preserves edits when the other side deletes a file.
- **Efficient moves:** detects renames and moves without re-transferring files.
- **Photos:** browse galleries and albums, preview photos, play videos,
  download originals, and upload JPEG, PNG or WebP images.
- **Background sync:** keeps running when the window is closed, with transfer
  history in Activity and an optional tray icon.
- **Browser sign-in:** Halyard never sees your password. Sessions are stored
  in your keyring and the local metadata cache is encrypted.

## Installation

Download a package from [Releases](https://github.com/VottonDev/halyard/releases)
and run the matching command in the download directory:

```bash
# Debian/Ubuntu
sudo apt install ./halyard_*_all.deb

# Arch Linux
sudo pacman -U ./halyard-bin-*-any.pkg.tar.zst
```

Open Halyard from the application menu. Packages install runtime dependencies.
Bun and an SDK build are only needed when building from source.

### Requirements

- GNOME on Wayland or X11, with a Secret Service provider such as `gnome-keyring`
- Node 22.13+
- Python 3 with PyGObject, GTK 4.10+ and libadwaita 1.6+

Ubuntu 26.04 and current Arch provide the required runtime versions. Debian 13
needs a Node 22.13+ apt repository enabled first. Ubuntu 24.04's standard
repositories do not provide the required libadwaita version. See the
[packaging guide](packaging/README.md) for details.

### From source

Source builds require Node 22.15+ and Bun. Bun applies a required crypto package
patch. npm is not supported.

```bash
git clone --recurse-submodules https://github.com/VottonDev/halyard
cd halyard
./packaging/install.sh
systemctl --user enable --now halyard-daemon.service
halyard
```

The installer builds the pinned Proton SDK and daemon, then installs Halyard
for your user without administrator access.

### Update Halyard

Select **Check for Updates…** in the app menu. Halyard checks published releases.
For a manual installation, select **Update and Restart**. You do not need Git or Bun for updates.
For a system package, select **Download Package**. Complete the installation in your package manager.

## Usage

Open Halyard. Sign in through your browser.

### Work in GNOME Files

Halyard connects automatically when you sign in. Select the folder icon in the toolbar
or **Open in Files** in the app menu. Closing the window keeps the drive available.

In GNOME Files, select **Halyard** in the sidebar. Right-click a file or folder to change offline access.
The [user guide](docs/user-guide.md#offline-availability) explains the status icons and required packages.

If Halyard cannot connect, follow the instructions on **Folders** and select **Try Again**.
The drive requires FUSE 3, pyfuse3 and Trio.

### Choose what to keep offline

Open the app menu and select **Choose Offline Files…**. Browse to a file or folder.
Select **Keep Offline** to use it without an internet connection.
Select **Free Up Space** to keep the file online.

See [Offline availability](docs/user-guide.md#offline-availability) for nested exceptions and local file removal.

### Sync an existing computer folder

1. Select **Add folder** to pair a local folder with a folder in Proton Drive.
2. Sync starts automatically. Check **Activity** for transfers and select
   **Conflicts** from the app menu to review conflicting changes.

Halyard syncs deletions between paired folders. If the other copy changed,
Halyard keeps the edit. Otherwise, Halyard deletes the unchanged copy.
To recover a deleted item, open **Trash** from the app menu.
Select the item. Select **Restore**.

Closing the window leaves sync running. To stop it, select **Stop service** in
Preferences or run `systemctl --user stop halyard-daemon`.

See the [user guide](docs/user-guide.md) for exclusion patterns, conflict
resolution, troubleshooting and uninstall instructions.

## Limitations

- Linux and GNOME only. One account at a time.
- No resumable transfers. Interrupted uploads restart.
- Halyard skips symbolic links.
- Shared folder sync requires permission to edit the folder.

## Development

The Node daemon in `daemon/` handles Proton Drive access and sync. The Python
GTK UI in `ui/` communicates with it through the [D-Bus API](docs/dbus-api.md).

From a checkout with the source-build requirements installed:

```bash
git submodule update --init
./scripts/build-proton-sdk.sh
cd daemon
bun install
bun run test
node scripts/build.mjs
./node_modules/.bin/tsc --noEmit
```

The daemon runs from `dist/`, so rebuild it after changing `daemon/src/`.
For UI work, run `./run-dev.sh` from `ui/` to start the app with a mock daemon.
The [mount test](ui/README.md#test-the-mount) uses a real FUSE mount and a
mock daemon. It requires a graphical session, pyfuse3, Trio and access to
`/dev/fuse`.

Read [AGENTS.md](AGENTS.md) for build constraints and sync invariants. Live test
scripts (`daemon/scripts/live-test*.mjs`) write to the connected Proton Drive
account and require the account owner's permission before running.

## Licence

Halyard is licensed under the [MIT License](LICENSE). It bundles Proton Drive
SDK code under its own MIT licence. See the
[third-party notices](THIRD_PARTY_NOTICES.md). Use of Proton's hosted services
remains subject to Proton's terms.
