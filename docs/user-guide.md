# Halyard user guide

[Back to the README](../README.md)

## Update Halyard

Halyard checks for a stable release when the application starts.
To check again, open the app menu and select **Check for Updates…**.
Select **Release Notes** to read about the changes.

- For a manual installation, save your work. Close files in Halyard Drive and wait for sync to finish.
  Select **Update and Restart**. Halyard checks the download and restarts the user service.
  It reconnects the drive when the application opens.
- For a system installation, select **Download Package**.
  Halyard saves the package in **Downloads**. Use your package manager to install it.
- If you run the UI directly from a checkout, Halyard opens the release page.

## Mounting My Files

Halyard Drive shows **My Files** in one place. If you already
[sync a folder](#folder-sync), Halyard uses that local copy.
You can keep other files offline without creating a folder pair.

### Check the requirements

- The mount needs FUSE 3, pyfuse3 and Trio. Your desktop session must have
  access to `/dev/fuse`. Halyard runs the helper as your user.
- On Arch Linux, the Halyard package requires `python-pyfuse3`.
- On Debian and Ubuntu, check for `fuse3`, `python3-pyfuse3` and
  `python3-trio` if you disabled recommended packages.
- Halyard creates `~/Halyard Drive` if necessary. If the folder exists,
  you must own it. It must be empty. A sync pair cannot include this folder
  or use a folder inside it.

### Open My Files

Halyard connects to My Files automatically when you sign in.
Select the folder icon in the toolbar or **Open in Files** in the app menu.
GNOME Files opens `~/Halyard Drive`.

If Halyard cannot connect, open **Folders**. Follow the instructions in the banner.
Select **Try Again**. When the drive is ready, select **Open in Files**.
Closing the window clears the banner and keeps the drive connected.

You can also open this path in other applications. The mount shows files
and folders in **My Files**. It excludes **Shared with me**, **Photos**,
symbolic links and online documents without a downloadable revision.

Halyard saves an encrypted list of each folder you open.
It can reuse this list after you restart the computer.
Drive events tell Halyard which items changed. Recent changes from another
device can take time to appear. Reopen the folder after sync finishes.

Halyard requests a new list if the cache is missing or too old to update.
It lists only the folder you open. A saved list does not make file contents available offline.

For an online file, Halyard downloads and verifies the file when you open it.
Thumbnail previews can also open files. Keep enough space for all open files.
Halyard uploads online changes when your application saves or closes the file.
For an offline file, Halyard saves the local copy first.
The sync service sends your changes to Drive when it can connect.
Pausing sync delays these transfers. You can still edit online files directly.

### Offline availability

1. Select **Choose Offline Files…** in the app menu.
2. Open a folder to see its contents. A check mark shows which items you can use offline.
3. Select **Keep Offline** to download a file or folder. Select **Free Up Space** to keep it online.
4. Read the warning before you approve local file removal.
5. Wait for downloads to finish before you disconnect. Use the refresh button to check progress.

The **Entire drive** row sets the default for My Files.
Existing synced folders keep their own settings.
Use the undo button beside a selection to use the parent folder’s setting again.

For example, sync Documents with `~/Documents`. Select **Free Up Space** for Archives inside Documents.
Select **Keep Offline** for Important.pdf inside Archives.
Halyard keeps the folder path and Important.pdf. Other files in Archives stay on Drive.
You can open them through Halyard Drive when you have a connection.

Each explicit setting follows the item when you move it within the same pair.
Changing a folder setting preserves each exception inside it.
Folder exclusions still apply.
To change a pair, select its folder in Halyard Drive.

**Free Up Space can delete local copies in a synced folder.**
Halyard checks the contents against the last synced copy before removal.
It keeps unsynced changes and unresolved conflicts. Close other editors before you change availability.
Do not use the trash button to free space. Sync can send that deletion to Drive Trash.

Halyard keeps other offline files in `~/.local/share/halyard/.halyard/offline/` by default.
Use the mount to edit them. The first selection can take time while Halyard lists My Files.
A file that is still downloading needs a connection. Offline browsing uses saved folder information.
If a folder does not appear, reconnect and open it once.

In GNOME Files, select **Halyard** in the sidebar.
Right-click **Halyard** and select **Choose Offline Files…** to browse the drive.
The sidebar entry needs a compatible version of `libcloudproviders` with Python bindings.

| Icon | Meaning |
| --- | --- |
| Blue cloud | Online only. Open the file to download it. |
| Green check | Available offline. Halyard can use a copy in a synced folder. |
| Amber clock | The download is pending. |

Right-click a file or folder in Halyard Drive.
Select **Always Keep on This Device** or **Free Up Space**.
Select **Offline Settings…** to check the current setting or use the parent folder setting.
The icons and menu need `nautilus-python` on Arch or `python3-nautilus` on Debian and Ubuntu.
Restart Files after installation. A manual installation without the extension provides
**Scripts** → **Halyard** with the same commands.

### Share a file or folder

Connect **Halyard Drive**, then open Halyard’s main menu and choose **Share File…**
or **Share Folder…**. Select one item inside **Halyard Drive**. You can also
right-click the item in Files and select **Share with Halyard…**.
For a synced computer folder, use its copy in Halyard Drive. Wait for new files
and local edits to finish syncing first. You can share online-only files without
downloading them.

- Enable **Share by link** to create a view-only link. Set an optional password
  or expiry date and select the check mark to save each change. Select **Copy link**
  and send the password separately. Turning off the link leaves invitations intact.
- Enter an email address, choose **Viewer** or **Editor**, then select **Invite**.
  Under **Direct access**, change the role or remove a person. Anyone with access
  through a parent folder or a separate link can still use that access.

### Check storage

Open **Folders** to see used, free and total space. **Account storage** includes
other products on shared plans. **Drive storage** shows the separate Drive allowance
on split plans. Use the refresh button to update the figures.

### Move files and use Trash

You can create, edit, rename, move and delete items in GNOME Files.
To move files between storage locations, copy the files. Check the destination before you discard the originals.
Wait for sync before you replace a local file. Some editors need a separate **Save As** location.
Halyard protects pair roots and the last local item at the top of a synced folder.
To recover files, use **Trash** in Halyard.

### Unmount My Files

1. Save your changes.
2. Close all files in the mount.
3. Select **Disconnect Halyard Drive** in the app menu.

Halyard cannot unmount **My Files** while an application has a file open.
Unmount **My Files** before you quit Halyard.
Closing the window keeps the mount active.
Halyard tries to connect again the next time you open the window.
Enable startup at login in Preferences to start Halyard with your desktop.
Signing out or stopping the sync service ends the mount.

### Recover a failed save

Halyard checks the revision on Drive before it uploads changes.
If another device changed the revision, Halyard rejects the save.
An upload can also fail if you lose your internet connection.

1. If the editor still contains your changes, save a copy outside the mount.
2. Otherwise, open `~/.local/share/halyard/.halyard/mount/`.
   If you set `XDG_DATA_HOME`, use `$XDG_DATA_HOME/halyard/.halyard/mount/`.
3. Check folders that end in `.recovered` for the original filename.
   A crash can leave files with generated names in the parent folder.
4. Copy your edits to a safe location before you try again.

Halyard stores local working copies as plaintext. Only your user has access
to these files by default. Halyard deletes each clean copy when the last
application closes it.

Some editors replace the original file with a new file during a save.
Drive handles this in several steps. If the operation stops before it
finishes, check for a hidden `.halyard-save-…` file beside the original.
Check Drive Trash before you try again.

## Folder sync

Select **Add folder** on **Folders**. Choose a folder on this computer.
Then select or create its Proton Drive folder. Sync starts at once.

Closing the window does not stop syncing. Open Preferences and select
**Stop service**, or run `systemctl --user stop halyard-daemon`.
Halyard runs as your user. Only installation of a distribution package uses
administrator access.

Select **Conflicts** from the app menu to review files that changed in both
places, or were edited in one place and deleted in the other.

For files edited in both places, Halyard keeps both versions under different
names. Select **Use this computer’s version** to replace the file at the
original path with your preserved version.
Select **Use Proton Drive’s version** to delete the preserved local copy.
Select **Keep both** to leave both files and clear the entry.

If a file was edited in one place and deleted in the other, Halyard keeps the
edited version. Select **Keep edited file** to clear the entry. Check Activity
for any transfers that could not finish.

### Excluding folders

A pair can cover a broad folder while leaving parts of it alone. For example,
sync `~/Documents` but not the `GitHub` folder inside it. Use names or patterns
to choose what Halyard skips. Write paths relative to the folder you are syncing:

| Pattern | Matches |
|---|---|
| `GitHub` | a folder named `GitHub` at any depth, and everything under it |
| `/GitHub` | only at the top level of the pair |
| `Archive/old` | the `Archive/old` path starting from the synced folder, and anything inside it |
| `*.iso` | names ending in `.iso` at any folder level, and anything inside matching folders |
| `**/cache` | a file or folder named `cache` at any depth, and anything inside it |

Excluding a path never deletes it. Existing content stays in place locally and
on Drive but is no longer tracked. Removing an exclusion later merges both
sides again. Negation patterns such as `!pattern` are not supported.

> `node_modules` is not excluded by default. A single
> JavaScript project can hold hundreds of megabytes across tens of thousands of
> reinstallable files, so exclude it explicitly if you sync code.

### What is not synced

Halyard skips `.git`, `.DS_Store`, `lost+found`, common temporary files, its own
partial downloads, and symlinks. Everything else syncs, including dotfiles.
Use `git` rather than Halyard to sync repositories.

## Sync behaviour

| Situation | What Halyard does |
|---|---|
| Same file edited in both places | Keeps both. The remote version keeps the original name. The local version gets a name such as `file (conflict 2026-07-19).ext`. |
| File deleted on one side and unchanged on the other | Applies the deletion. The remote copy remains recoverable from Proton's Trash. |
| File deleted on one side and edited on the other | Restores or uploads the edited file. |
| File renamed or moved | Detects the move without transferring the file contents again. |

When the safe answer is unclear, Halyard keeps both copies.

Open **Trash** from the app menu to browse deleted files and folders, or
switch to **Photos** for deleted photos and albums. Select items and choose
**Restore** to return them to their original locations in Drive. Files in
paired folders sync normally, with conflicting local edits kept as copies.

The results show each item's outcome. Cancelling stops remaining work without
undoing completed restores. Missing parents and name collisions may require
restoring the parent first or resolving the original location on the web.
Version history remains available through Proton Drive on the web.

## Photos

Browse your Proton Drive gallery and albums, preview photos, play videos,
download originals, upload JPEG, PNG or WebP images, and move items to Trash.
Halyard opens on Folders. Photo transfers appear in Activity and are separate
from folder sync.

## Troubleshooting

Check the service log first:

```bash
journalctl --user -u halyard-daemon -f
```

Press **Ctrl+C** to stop following the log.

For source checkouts, run the doctor from the repository root.
It requires Bun and the prepared source-build dependencies.
It checks local dependencies without accessing account data or making network calls.

```bash
cd daemon
bun run doctor
```

| Symptom | Likely cause |
|---|---|
| "No usable secret service found" at startup | `gnome-keyring` is not running, or the login keyring is locked. Unlock it and restart the daemon. |
| The app sits on "connecting" | Start the daemon with `systemctl --user start halyard-daemon`. |
| A pair shows an error and stalls | Read the error for details. Halyard retries failed items on the next sync cycle. One failed file does not stop the others. |
| Notifications never appear | GNOME needs the installed `.desktop` file to show notifications. Reinstall Halyard with your package manager or `packaging/install.sh`. |
| Nothing syncs after sign-in | Check that the folder pair is switched on and syncing is not paused. |

You can safely delete `~/.cache/halyard/`. Do not delete
`~/.local/share/halyard/sync.sqlite` as routine troubleshooting. It records the
last state shared by both sides.

## Uninstall

Unmount **My Files** first. Stop syncing in Preferences before you uninstall Halyard.

### Uninstall a distribution package

Use the command for your distribution.

```bash
# Debian/Ubuntu
sudo apt remove halyard
# Arch Linux
sudo pacman -R halyard-bin
```

Your files, saved sync state and credentials stay in place.

### Uninstall a manual installation

```bash
systemctl --user disable --now halyard-daemon.service
rm -f ~/.config/systemd/user/halyard-daemon.service \
      ~/.local/share/dbus-1/services/io.github.votton.Halyard.Daemon.service \
      ~/.local/share/nautilus-python/extensions/halyard-availability.py \
      "$HOME/.local/share/nautilus/scripts/Halyard/Always Keep on This Device" \
      "$HOME/.local/share/nautilus/scripts/Halyard/Free Up Space" \
      "$HOME/.local/share/nautilus/scripts/Halyard/Share with Halyard" \
      "$HOME/.local/share/nautilus/scripts/Halyard/Offline Settings" \
      ~/.local/share/icons/hicolor/scalable/emblems/emblem-halyard-*.svg \
      ~/.local/share/icons/hicolor/scalable/apps/io.github.votton.Halyard.svg \
      ~/.local/bin/halyard \
      ~/.local/share/applications/io.github.votton.Halyard.desktop
rm -rf ~/.local/lib/halyard ~/.local/share/doc/halyard
systemctl --user daemon-reload
```

Your synced files, saved sync state and credentials stay in place.

### Optional: delete saved data

This command deletes sync state, cache, logs, **managed offline files** and **all working copies from the mount**.
Check that Drive has your changes before you continue.
First, [recover any unsaved changes](#recover-a-failed-save).
If you delete the sync state, a later installation cannot resume from that state.

```bash
rm -rf ~/.local/share/halyard ~/.cache/halyard ~/.local/state/halyard
```

Files in your paired computer folders stay in place. These paths assume the default XDG directories.
If you changed them, use the corresponding `halyard` directories there instead.

To delete the stored session, open Passwords and Keys.
Delete the keyring entry "Halyard — Proton Drive session".

