# Halyard desktop user interface

This is the GTK4 and libadwaita front end for Halyard, an unofficial two-way
sync client for Proton Drive.

> Halyard is an independent open-source project. It is not made, endorsed, or
> supported by Proton AG. "Proton" and "Proton Drive" are trademarks of
> Proton AG, used here only to describe what this application connects to.

The UI contains no sync logic. It communicates asynchronously with the sync
daemon over the session bus. Both processes follow the contract in
[`../docs/dbus-api.md`](../docs/dbus-api.md).

## Requirements

- Python 3.11+
- GTK 4.10 or newer and libadwaita 1.6 or newer
- PyGObject
- A session D-Bus

The optional mount also needs FUSE 3, pyfuse3 and Trio.
The desktop starts the helper in its own mount namespace.
The daemon handles all Drive operations.

## Running it

Run the following commands from `ui/`.
You can run the UI without the sync daemon. `tests/mock_daemon.py` implements the
contract with test data, and `run-dev.sh` starts it together
with the UI:

```sh
./run-dev.sh                  # signed out, so the sign-in flow runs
./run-dev.sh --logged-in      # straight to the folder pair list
./run-dev.sh --logged-in --offline
./run-dev.sh --login-fails    # exercise the sign-in failure path
./run-dev.sh --logged-in --no-pairs   # the empty state
```

The script passes arguments to the mock daemon. See `--help` for the full set.

### Bus names

The mock owns `io.github.votton.Halyard.MockDaemon`, not the real daemon's
`io.github.votton.Halyard.Daemon`. Both can therefore run on the same
session bus without fighting over the name. The UI picks its target from the
`HALYARD_BUS_NAME` environment variable and defaults to the real daemon:

```sh
# against the mock
HALYARD_BUS_NAME=io.github.votton.Halyard.MockDaemon python3 -m halyard.main

# against the real daemon (the default)
python3 -m halyard.main
```

`run-dev.sh --no-mock` points the UI at the real daemon.

> A real daemon connects to a live Proton Drive account.
> Methods such as `AddPair`, `RemovePair`, `SyncNow`, `CreateRemoteFolder`,
> `MountOperation`, `ResolveConflict`, `BeginLogin` and `Logout` can change configuration, credentials or Drive data.
> Use the mock for mutation tests. The mock refuses to claim the production bus name.

### Running the UI on its own

```sh
PYTHONPATH=. python3 -m halyard.main
```

With no daemon on the bus the UI shows a "Sync service not running" state and
recovers when one appears. It watches the bus name instead of polling.

## Layout

```
halyard/
  main.py           Adw.Application: styles, actions, desktop notifications
  dbus_client.py    async D-Bus client; bus-name watching; error mapping
  models.py         tolerant parsers for the JSON payloads in the contract
  window.py         main window, header bar, navigation, global state
  login_view.py     signed-out screen and the browser sign-in hand-off
  pairs_view.py     folder pair list, per-row status and actions
  mount_row.py      Automatic connection and recovery banner
  mount.py          FUSE helper for My Files
  availability.py   Offline settings and confirmation for paired folders
  photos_view.py    lazy gallery, albums, previews and upload/download dialogs
  photo_transfers_view.py background photo transfer progress and controls
  pair_dialog.py    add/edit a pair; lazy Proton Drive folder browser
  conflicts_view.py conflict list and resolution
  preferences.py    preferences dialog, autostart via the XDG portal
  util.py           formatting helpers; Background portal client
  data/             .desktop file, GSettings schema, CSS, icon
tests/
  mock_daemon.py    standalone fake daemon implementing the full contract
run-dev.sh          mock daemon + UI, in one command
```

## Design notes

The GTK client calls D-Bus asynchronously. The FUSE helper uses a worker thread. The mock takes
about 750 ms to return folder listings so a synchronous call freezes the window
long enough to notice.

Closing the window does not stop syncing. Halyard explains this in a dialog the
first time you close the window, then keeps a reminder in the footer and in
Preferences. Stock GNOME has no system tray. If a StatusNotifier extension is
installed, Halyard adds a tray icon. Otherwise status stays in the window and
in notifications.

Notifications go through `Gio.Application.send_notification`, so there is
no libnotify dependency. For the desktop to show them, the shipped
`data/io.github.votton.Halyard.desktop` must be installed somewhere in
`XDG_DATA_DIRS` with a name matching the application ID.

Start on login uses the XDG Background portal
(`org.freedesktop.portal.Background.RequestBackground` with `autostart`).
The user grants permission through the portal. This works the same inside and
outside a sandbox. Do not write `~/.config/autostart` files directly.

The stylesheet uses libadwaita's named colours. It does not hardcode colours,
so light, dark, and custom accent colours all work.

GSettings stores window geometry and two one-time flags
(`data/io.github.votton.Halyard.gschema.xml`). `run-dev.sh` compiles the schema
into a temporary directory. If the schema is not installed the app still runs.
It uses in-memory defaults and does not persist them.

## Mock daemon

`tests/mock_daemon.py` is a standalone script that needs only PyGObject:

```sh
python3 tests/mock_daemon.py --help
```

The mock provides:

- Five folder pairs: syncing, up to date, error, scanning and disabled.
- Three conflicts, one of each kind.
- A browsable remote folder tree with folder creation.
- An animated transfer that emits `StatusChanged` roughly four times a second.
- A sign-in flow that completes a few seconds after `BeginLogin`.

## Release updates

Halyard checks the latest stable GitHub release once at startup.
Select **Check for Updates…** in the main menu to check again.
The request has a five-second timeout. It sends no Proton credentials or file names.
Halyard ignores startup errors and shows errors from manual checks.

For a manual installation, **Update and Restart** downloads the release archive.
Halyard verifies the size and SHA-256 digest against the GitHub release metadata.
It prepares the UI and bundled daemon in a separate directory.
The update requires a running Halyard systemd user service.
If the service fails to restart, Halyard restores the previous application files.
System installations use the distribution package manager.
A checkout opens the release page.

Run the offline update-check tests without starting the UI or daemon:

```sh
PYTHONPATH=. python3 -m unittest discover -s tests -p 'test_update*.py'
```

## Test the mount

Run this test from the repository root in a graphical session.
It requires access to `/dev/fuse`. The test uses a temporary home folder
and a mock daemon on a private session bus. It does not contact Proton.

```sh
dbus-run-session -- python3 ui/tests/integration_mount.py
```

The test uses the GTK controls to mount and unmount **My Files**.
It checks nested availability rules, confirmation and automatic connection.
It also checks retry and banner dismissal.
It checks edits, moves, file replacement and recovery after sign-out.

## Conflict choices

From the repository root, run the GTK conflict checks in a graphical session.
They check the controls for separate versions and deletion conflicts without
starting a daemon or using a Proton account:

```sh
python3 ui/tests/integration_conflicts.py
```

## Photos

The app opens on Folders. Photos offers gallery and album browsing, previews,
video playback, selected downloads, uploads and Trash. Activity shows photo
transfers alongside folder sync history. For mock development use
`dbus-run-session -- ./run-dev.sh --logged-in`.
Add `--no-photos` or `--offline` to test empty and error states.

Run the GTK Photos integration checks from the repository root in a graphical
session. Video checks require GTK's media backend with WebM/VP8 support:

```sh
dbus-run-session -- python3 ui/tests/integration_photos_mock.py
```

The real-account checks require a signed-in daemon built from the same checkout
and Pillow. They are read-only by default. `--gtk` also checks gallery rendering
and preview navigation:

```sh
python3 ui/tests/integration_photos_real_daemon.py --gtk
```

Add `--video` to check real GTK playback, pause/resume and seeking. It uses the
first video in the gallery, or accepts a filename to search for:

```sh
python3 ui/tests/integration_photos_real_daemon.py --video example.mp4
```

With the account owner's authorization, add `--writes` to test generated
JPEG/PNG/WebP uploads, duplicate detection, downloads and filename collisions.
It moves only its own new uploads to recoverable Proton Trash and retains local
originals and downloads in a unique `~/halyard-photos-test-*` folder. These
checks do not install or restart the daemon. Build the current bundle before testing.
Run that bundle for the real-account checks.
