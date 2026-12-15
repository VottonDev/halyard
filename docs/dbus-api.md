# Halyard D-Bus API

The contract between the Node sync daemon and the GTK user interface.

| | |
|---|---|
| Application ID | `io.github.votton.Halyard` |
| Bus name | `io.github.votton.Halyard.Daemon` |
| Object path | `/io/github/votton/Halyard/Daemon` |
| Interface | `io.github.votton.Halyard.Daemon` |
| Bus | session |

The UI honours `HALYARD_BUS_NAME` to target a different bus name for
development. It defaults to the value above. `ui/tests/mock_daemon.py` uses
`io.github.votton.Halyard.MockDaemon` and refuses to claim the production name.

An installed D-Bus service file lets a method call start the daemon on demand.
The UI first tries the systemd user service, then D-Bus activation.
It can also spawn the bundle directly when service files are absent.
The daemon keeps syncing after the UI window closes.

## Conventions

Every structured payload crosses the bus as a **JSON string** (signature `s`)
rather than as a typed D-Bus struct. Sync state contains nested data that changes
as the API develops. Encoding it as `a{sv}` would make both clients harder to maintain.
Scalars stay native types.

Times are epoch milliseconds (`number`). Sizes are bytes. Use `null` for
absent values. Some methods specify an empty string as an explicit input
or a marker for a folder.

Any method may fail with `io.github.votton.Halyard.Error.Failed` and a
human-readable message. The UI shows that message verbatim.

## Methods

### Writable My Files mount

`MountOperation(s request) → s` exchanges JSON with the desktop FUSE helper.
The daemon owns the SDK and issues separate file and sharing tokens per mount.
Send `op` with each request. After `start`, include the returned `token`.
The token expires when the user signs out, the service stops or a new
mount session starts.

A mount item contains `uid`, `parent`, `name`, `folder` (boolean), `revision`
(empty string for folders), `size` in bytes and `mtime` in epoch milliseconds.
UIDs, names, stage IDs and revisions are strings. Use the observed revision
for mutations so the daemon can reject stale requests.

| op | Additional fields | Result |
|---|---|---|
| `start` | none | `{token, sharingToken, root, path}` with the My Files UID and local mount path |
| `list` | `parent`, optional `version` | `{entries: MountItem[], version?: string}` or `{unchanged: true, version: string}` |
| `sharing` | `uid, parent, name, revision, relative, change` with the sharing token | `Sharing` |
| `status` | `uid` | Availability for a listed item or the root |
| `availability` | `uid, parent, name, revision, rule, confirmed` | Updated availability. Use empty parent, name and revision for the root |
| `stage` | `uid, revision, parent, name, truncate` (boolean flag) | `{stage, file}` with an owner-only working path. Empty UID and revision create a new working file |
| `save` | `stage, uid, revision, parent, name` | Mount item with the saved local or Drive revision. Use this UID and revision on the next save |
| `release` | `stage` | `{}`. The helper deletes a clean working copy or keeps unsaved changes |
| `mkdir` | `parent, name` | Created mount item |
| `rename` | `uid, revision, sourceParent, sourceName, parent, name, target, targetRevision` | Moved mount item. Parent and name describe the destination. Empty target fields mean no replacement |
| `trash` | `uid, revision, parent, name` | `{}`. Directories must be empty |
| `stop` | none | `{}`. Cancels transfers and invalidates the mount |

Use a listing version only for the same directory and mount session.
Omit the version to request the full list. A missing or null version disables reuse.
After 30 seconds, the helper requests the full list to check local state.
The daemon can use encrypted metadata for this request.

The `status` and `availability` operations return `{rule, availability, linked}`.
Listed items also include these fields. The helper exposes this JSON in `user.halyard.status`.
GNOME Files reads `user.halyard.badge` for the status icon.
It provides `availability`, `rule` and `linked` from a recent directory listing or a status request.
The UI emits `io.github.votton.Halyard.RefreshBadges(b pendingOnly)` at `/io/github/votton/Halyard`.
GNOME Files uses the listing even for pending downloads.
After the signal, it reads `user.halyard.status` for each affected item.
A true value refreshes pending downloads. A false value refreshes all known items after a setting change.

Read `user.halyard.availability` for the state and `user.halyard.rule` for the setting.

- `rule` is `automatic`, `offline` or `online`. Automatic clears the explicit rule.
- `availability` is `online`, `pending`, `offline` or `linked`.
- `linked` is true for a computer folder pair and its contents.
  For `online` and `automatic` in a pair, send `confirmed: true` only after confirmation.
  Write `confirmed-online` or `confirmed-automatic` to the rule attribute for these changes.
  For other changes, write the rule name.
- A `local:` revision identifies a working local version.
  A `local:` UID is temporary. Wait for sync before you set a rule on this item.

The daemon checks the source name, parent UID and revision before a change.
For `rename`, use `sourceParent` and `sourceName` for the original path.
If the replacement succeeds but backup cleanup fails, the result includes
a `warning` string. Show this warning. Do not repeat the rename.

The daemon accepts only stage IDs that it generated for this session.
The helper and daemon share a private working file for each open file.
They exchange its path and stage ID over D-Bus. File contents stay off the bus.
The helper runs in the desktop mount namespace. GNOME Files can access the
mount while the daemon runs in its systemd sandbox.

### Sharing mounted items

GNOME Files activates the GTK `share` action with one absolute path in Halyard Drive.
The desktop reads `user.halyard.share` with an O_PATH handle. It returns JSON
`{uid, parent, name, revision, token}` where `token` is the mount's `sharingToken`.
Only `MountOperation` with `op: "sharing"` accepts this token. Add the mount-relative
path as `relative` and one `change` object. The daemon checks the selected revision
and hierarchy under My Files. The root, local-only items, stale entries and items
in Trash are unavailable. Disconnecting the mount invalidates the token.

```typescript
type Change =
  | { action: 'read' | 'enable' | 'disable' }
  | { action: 'password' | 'expiry', value: string | null }
  | { action: 'invite' | 'role', email: string, role: 'viewer' | 'editor' }
  | { action: 'remove', email: string };
type Sharing = {
  link: null | { url: string, role: string, password: string | null, expires: string | null },
  people: { email: string, role: string, status: 'member' | 'invited' | 'external' }[]
};
```

Every operation returns the direct access list and current link. New links are
view-only. Use a future UTC timestamp (`YYYY-MM-DDTHH:mm:ssZ`) for expiry.
A null value removes only the selected setting. Disabling a link preserves
direct access and invitations. Removing a person preserves the link.
The URL fragment and password are secrets. Never log or persist the payloads
or include them in a filesystem attribute.

### Trash recovery

| Method | Signature | Returns |
|---|---|---|
| `ListTrash` | `(s query) → s` | `TrashPage` |
| `CancelTrashListing` | `(s requestId) → ()` | |
| `StartTrashRestore` | `(s request) → s` | `TrashRestore` |
| `ListTrashRestores` | `() → s` | `TrashRestore[]`, newest first |
| `CancelTrashRestore` | `(s id) → ()` | |

```typescript
type TrashSource = 'drive' | 'photos';
type TrashQuery = { source: TrashSource; requestId: string; cursor?: string };
type TrashItem = {
  uid: string; source: TrashSource; name: string; type: string;
  size: number | null; trashedAt: number | null; error: string | null;
};
type TrashPage = { items: TrashItem[]; nextCursor: string | null };
type TrashRestoreRequest = { source: TrashSource; uids: string[] };
type TrashRestoreResult = TrashItem & {
  status: 'pending' | 'restored' | 'alreadyRestored' | 'failed' | 'unknown' | 'cancelled';
};
type TrashRestore = {
  id: string; source: TrashSource; createdAt: number;
  status: 'running' | 'completed' | 'cancelled';
  results: TrashRestoreResult[]; refreshError: string | null;
};
```

Trash is account-scoped and fetched only on demand, through the public SDK's
`iterateTrashedNodes`. Files/folders and Photos have separate listings and
clients. The Photos source also supports albums and folders where returned by
the public Photos SDK. A missing Photos volume gives an empty listing without
creating one.

Items are in SDK order, at most 50 per page. Sizes are client
claims and can be absent. Undecryptable names/unsupported types are visible
with an error and cannot be selected for restore.

The GTK table sorts the loaded items, initially by deletion time newest first.
Name, Deleted and Size headings change the sort. Newly loaded pages join that
order. This does not imply the SDK has returned the newest items first: the
count says "loaded" while more pages remain. Sorting preserves selected item
identities.

Use a fresh `requestId` (1–80 ASCII letters, digits, underscores or hyphens)
when refreshing, then pass the returned `nextCursor` with that same ID to load
more. Cursors expire after five minutes idle and after a restore that may have
changed Trash. At most eight listings are retained. `CancelTrashListing`
aborts network work and releases the cursor. The UI also cancels on source
changes, navigation away and window destruction. Superseded replies are
discarded.

Listings and up to 20,000 recently listed identities are in memory,
with no new plaintext metadata persistence.

`StartTrashRestore` requires 1–100 recently listed item UIDs from one source.
The daemon ignores duplicate UIDs. It returns promptly while one restore job runs
in the background. The daemon refreshes/revalidates nodes before mutation, restores
selected parents before their children, and includes related photo assets
(up to 1,000 total items). Selecting a photo companion also follows its main
photo and that photo's other assets. Already-live items are reported `alreadyRestored`.

A trashed/missing parent produces a per-item failure: restore the parent
first, or use the web app if the original location is unavailable. The SDK's
`restoreNodes` restores to original locations. Halyard does not rename, move,
overwrite, or offer another destination to bypass name collisions. SDK
errors for each item keep their original text. Before submission, the UI
asks the user to approve the restore. It explains how sync handles conflicts.

`TrashRestoresChanged(s)` carries the complete `TrashRestore[]` list after state changes.
The daemon throttles intermediate per-item updates to 250 ms.
It keeps up to 20 recent jobs in memory and clears them at sign-out.

`completed` means the attempt finished. It does not mean all items succeeded.
Inspect each result. An interrupted submitted batch or a missing
SDK result is `unknown`. Refresh Trash before retrying.

Cancellation stops the remaining work. It keeps known results and leaves
restored items in place. `cancelled` on an item
means it was not submitted. Cancelling a finished job is a no-op. Sign-out and
shutdown cancel and await outstanding work.

A daemon crash can leave remote outcomes unknown.
Refresh Trash after restarting to check those outcomes.

The pinned SDK can synthesise successful results for omitted per-link response
entries. For each success, Halyard reads the node once to check its state.
If the read fails or the item remains in Trash, the result is `unknown`.
Halyard does not poll for changes.

Successful/already-live/unconfirmed results invalidate affected SDK metadata.
For Drive, a normal sync cycle requests actual Drive events. The existing SDK
scheduler handles later events. Restored folders enter through the usual
event-driven catch-up path. Recovery never writes the durable sync base or
manufactures events.

Photos invalidate the gallery's disposable views while retaining its event
cursor/scheduler, then reload on demand. Local edits and
root-loss guards remain governed by ordinary reconciliation. A refresh failure
is reported separately in `refreshError` and never changes successful restore
results. `Notify` reports completion and partial failures.

Permanent deletion and Empty Trash are not exposed. Version history stays in
the web app. The pinned SDK's `restoreRevision` only acknowledges acceptance
of an asynchronous request. It returns no confirmation identity and warns
that the revision may not apply. It only marks the SDK node cache stale.

Historical revision downloads exist, but are outside this Trash feature by
user preference. This feature uses the pinned SDK without an upgrade.

### Account

| Method | Signature | Returns |
|---|---|---|
| `GetStorage` | `() → s` | `{used: number, total: number, split: boolean}` |
| `GetAccount` | `() → s` | `Account` |
| `BeginLogin` | `() → s` | `{ "signInUrl": string }` |
| `CancelLogin` | `() → ()` | |
| `Logout` | `() → ()` | |

GetStorage returns bytes used and the limit across the account on shared plans.
When `split` is true, both values refer to the Drive allowance. This request is
independent of sign-in and sync status. Refresh on sign-in and user request.

`BeginLogin` starts Proton's browser sign-in process (a sign-in fork) and returns a URL.
The UI must open that URL in the user's browser. The daemon then polls for
completion and emits `LoginStateChanged`. Sign-in happens entirely in the
browser. The app never sees the password. Proton handles two-factor
authentication (2FA) and single sign-on (SSO).

```jsonc
// Account — signed in
{ "loggedIn": true, "email": "you@proton.me", "displayName": "You" }

// Account — signed out. The fields are always present, never omitted.
{ "loggedIn": false, "email": null, "displayName": null }
```

### Folder pairs

| Method | Signature | Returns |
|---|---|---|
| `ListPairs` | `() → s` | `Pair[]` |
| `AddPair` | `(s newPair) → s` | the created `Pair` |
| `UpdatePair` | `(s id, s patch) → s` | the updated `Pair` |
| `RemovePair` | `(s id, b deleteLocalState) → ()` | |
| `SyncNow` | `(s id) → ()` | empty `id` means every pair |
| `SetPaused` | `(b paused) → ()` | global pause |

`AddPair` takes `{ localPath, remoteUid, remotePath, excludes? }` for an existing
Drive folder. To create a Drive folder, pass `createRemote: true` instead of
`remoteUid`. You can also supply `remoteName`.

The daemon creates the folder at the top level of My Files.
It uses `remoteName` if supplied, or the local folder's name otherwise.
It pairs the folders and fills `remoteUid` and `remotePath` from the new Drive folder.
Supply exactly one of `remoteUid` or `createRemote: true`.
The daemon ignores the supplied `remotePath` when `createRemote` is set.

`UpdatePair` accepts any subset of `{ enabled, localPath, remoteUid, remotePath, excludes }`.
The daemon ignores other keys. A patch with no supported key fails with an error.

Changing `localPath` or `remoteUid` changes the paired folders and discards their recorded sync state.
The next sync treats both sides as new and merges them without deletions.
Differing files become conflicts, with both copies kept.

`RemovePair` cancels the pair's active sync and prevents queued cycles from
starting. It waits for running work to stop, then hides the pair.
With `deleteLocalState: false`, it retains the pair's sync state.
With `deleteLocalState: true`, it deletes that state and the pair's Activity history.
The daemon does not log cancellation as a sync failure.
It keeps local files and files on Proton Drive.

Updates and removals of the same pair run in request order. An update queued
after removal fails with `No such pair`. A later removal can still discard
retained state.

### Exclusions

`excludes` is a list of gitignore-style patterns, relative to the paired folder's root.
Use these patterns to skip parts of a paired folder.
For example, sync `~/Documents` but exclude the `GitHub` checkout inside it.

| Pattern | Matches |
|---|---|
| `GitHub` | a segment named `GitHub` at any depth, and everything under it |
| `/GitHub` | only at the top level of the pair |
| `Archive/old` | anchored path (any interior slash anchors) |
| `*.iso` | glob within one path segment |
| `**/cache` | explicit any-depth match |
| `build/` | trailing slash accepted and ignored |
| `# note` | comment, ignored |

The daemon rejects negation (`!pattern`). Negation would make exclusions depend
on their order. Silently ignoring an unsupported pattern could upload files
that the user intended to keep private.
An invalid pattern fails the whole call. The error message names the pattern
so the UI can identify its row.

Sending `excludes` as an empty list clears every exclusion. Omitting the key
leaves them unchanged.

Excluding a folder never deletes anything, on either side. Content already
synced simply stops being tracked and is left where it is, locally and on
Drive. Un-excluding later merges the two sides afresh, which can raise
conflicts (both copies kept) but never deletions.

Removing a pair never touches the user's files. `deleteLocalState` only discards
Halyard's own sync database for that pair. Removing with `deleteLocalState`
false and later re-adding the same two folders resumes from the retained state
instead of re-hashing and re-transferring everything.

```jsonc
// Pair
{
  "id": "p_7f3a",
  "localPath": "/home/you/Documents/Work",
  "remotePath": "/Work",              // display path
  "remoteUid": "volumeId~nodeId",
  "enabled": true,
  "excludes": ["GitHub", "*.iso"],    // gitignore-style, relative to the pair
  // waiting means a temporary connection/service failure; Halyard retries it.
  // paused means the user explicitly paused syncing or disabled this pair.
  "status": "idle",                   // setup|scanning|syncing|idle|waiting|paused|error
  "lastSyncAt": 1752940800000,
  "error": null,
  "stats": {
    "pending": 0, "conflicts": 0,
    "filesUp": 12, "filesDown": 3,
    "bytesUp": 4194304, "bytesDown": 91234
  }
}
```

### Browsing the remote drive

| Method | Signature | Returns |
|---|---|---|
| `ListRemoteFolders` | `(s parentUid) → s` | `RemoteFolder[]` |
| `CreateRemoteFolder` | `(s parentUid, s name) → s` | the created `RemoteFolder` |

An empty `parentUid` lists folders at the root of My Files followed by accepted
folders shared with the user. The daemon sorts each group by name. The UI shows
the shared folders in a separate **Shared with me** group below My Files.
Folders only — the picker has no use for files. Pending invitations and shared
links/bookmarks are not included. Opening a folder lists only its children.

```jsonc
// RemoteFolder
{
  "uid": "volumeId~nodeId", "name": "Trips",
  "path": "/Shared with me/Trips", "hasChildren": true,
  "sharedWithMe": true, "canWrite": true
}
```

`sharedWithMe` is also true for descendants of a shared folder. `canWrite`
reflects the highest role along the accessible hierarchy (editor or admin).
Older daemons may omit these fields. The UI defaults `sharedWithMe` to false
and `canWrite` to true.

Read-only folders remain browsable but cannot be paired for
two-way sync or used for `CreateRemoteFolder`. The daemon enforces this for
pair creation, retargeting, and each sync cycle. Lost access pauses sync and
preserves local files and durable sync state.

`CreateRemoteFolder` returns the full folder path and the same sharing
metadata, including for folders created inside an editable share. An empty
`parentUid` still creates a folder at the root of My Files.

### Status and conflicts

| Method | Signature | Returns |
|---|---|---|
| `GetStatus` | `() → s` | `Status` |
| `ListConflicts` | `(s pairId) → s` | `Conflict[]` |
| `ResolveConflict` | `(s conflictId, s resolution) → ()` | |
| `GetVersion` | `() → s` | version string, **not** JSON |
| `Quit` | `() → ()` | stops the daemon |

An empty `pairId` on `ListConflicts` means every pair, matching `SyncNow`.

There is no dedicated conflict-change signal. `StatusChanged` carries
`stats.conflicts` per pair, so the UI can refetch when that count moves.

`resolution` is one of `keepLocal`, `keepRemote`, or `dismiss`.
A separate preserved copy has a non-null `keptCopyPath` that differs from `path`.
For these conflicts, the choices have these effects:

| Resolution | Effect |
|---|---|
| `keepLocal` | Renames the preserved local copy to `path`, replacing the file at that local path. Clears both paths' base entries. |
| `keepRemote` | Keeps the file at `path` and deletes the preserved local copy. Clears the preserved path's base entry. |
| `dismiss` | Leaves both files in place. |

Each successful call clears the conflict entry and requests a sync cycle if the pair has an active syncer.
The cycle follows normal pause and enablement rules.
Transfers can continue after the entry clears. Check Activity for failures.

Deletion/edit conflicts keep the edited file at its original path.
They have no separate preserved copy. For these conflicts, all three values
only clear the entry. The UI offers `dismiss` as **Keep edited file**.

```jsonc
// Status
{
  "version": "0.2.1",
  "loggedIn": true,
  "email": "you@proton.me",
  "paused": false,
  // False while a temporary connection or Proton service failure is cooling
  // down. The daemon retries automatically; this is not a pair-specific error.
  "online": true,
  // null until Halyard manages offline copies outside user folder pairs.
  "offlineStorage": { "status": "idle", "error": null, "conflicts": 0, "pending": 0 },
  // One representative active folder-sync file, not a transfer list.
  // Folder-sync downloads and photo downloads share a five-file limit.
  // This object switches to another active file when the current file finishes.
  "activity": {                       // null when idle
    "pairId": "p_7f3a",
    "kind": "upload",                 // upload|download
    "path": "notes/todo.md",
    "bytesDone": 524288,
    "bytesTotal": 1048576
  },
  "pairs": [ /* Pair[] */ ]
}

// Conflict
{
  "id": "c_19ab",
  "pairId": "p_7f3a",
  "path": "notes/todo.md",
  "kind": "bothModified",             // bothModified|localDeletedRemoteModified|remoteDeletedLocalModified
  "detectedAt": 1752940800000,
  "keptCopyPath": "notes/todo (conflict 2026-07-19).md",
  "localModifiedAt": 1752940000000,
  "remoteModifiedAt": 1752940700000
}
```

### Activity log

| Method | Signature | Returns |
|---|---|---|
| `ListHistory` | `(s filter) → s` | `HistoryEntry[]`, newest first |
| `ClearHistory` | `(s pairId) → ()` | empty `pairId` clears every pair |

The daemon records completed and failed file actions for the UI's Activity screen.
This helps users understand file changes without reading a log file.
Sync decisions never depend on this history.
Entries expire after 90 days or 20 000 rows, whichever comes first.
`deletePair` discards a pair's entries along with its base.

`filter` is a JSON object. Every field narrows the results, and an omitted field means
"any". An empty string is a valid filter meaning "everything".

```jsonc
{
  "pairId": "p_7f3a",               // omit for every pair
  "actions": ["deletedLocal"],      // any of the action values below
  "outcome": "failed",              // ok|failed
  "search": "budget",               // case-insensitive substring of the path
  "beforeId": 412,                  // paging: only entries older than this id
  "limit": 100                      // clamped to 1..1000, default 200
}
```

Ids descend with time, so paging is "ask again with `beforeId` set to the id of
the oldest entry you hold". A reply shorter than `limit` means there is nothing
older to fetch.

```jsonc
// HistoryEntry
{
  "id": 412,                        // monotonic; also the paging cursor
  "pairId": "p_7f3a",
  "at": 1752940800000,
  "action": "deletedLocal",
  "path": "archive/old-notes.txt",
  "toPath": null,                   // destination, for moves only
  "type": "file",                   // file|folder
  "size": 1048576,                  // null when it does not apply
  "outcome": "ok",                  // ok|failed
  "error": null                     // the failure message when outcome is failed
}
```

`action` gives more detail than the engine's internal actions.
It distinguishes new downloads from replacements and identifies which side deleted the file first.

| Action | Means |
|---|---|
| `downloaded` | New file arrived from Drive |
| `updatedLocal` | Drive's copy changed, so the local file was overwritten |
| `uploaded` | New local file copied to Drive |
| `updatedRemote` | Local file changed, so Drive was updated |
| `deletedLocal` | Halyard deleted the local copy after a deletion on Drive |
| `trashedRemote` | Moved to Drive's Trash because it was deleted locally |
| `movedLocal` / `movedRemote` | Moved or renamed to match the other side |
| `createdLocalFolder` / `createdRemoteFolder` | Folder created to match |

There is no activity signal. The log is only read while its screen is open, and
pushing an event per file would flood the bus during a large sync.

## Signals

| Signal | Signature | Meaning |
|---|---|---|
| `StatusChanged` | `(s status)` | Full `Status`. Throttled to ~4/second while transferring. |
| `LoginStateChanged` | `(s state)` | `{ "state": "pending"\|"success"\|"failed"\|"cancelled", "error": string\|null }` |
| `Notify` | `(s notification)` | `{ "kind": "info"\|"warning"\|"error", "title": string, "body": string }` |

`StatusChanged` carries the whole status. The UI only needs the latest signal
to show the current state. Throttling prevents transfer progress from
saturating the bus.

The UI surfaces `Notify` as a desktop notification via
`Gio.Application.send_notification` without a libnotify dependency.
Stock GNOME shows status in notifications and the app window.
Halyard also provides a tray icon when a StatusNotifier extension is available.
GNOME only renders notifications once the app's `.desktop` file is installed
in `XDG_DATA_DIRS`.

## Photos (0.2.0)

These methods require a signed-in account. All structured arguments and results
are JSON strings. The daemon owns the Photos SDK, including crypto and remote
access. Opening Folders does not access the photo gallery.

| Method | Signature | Argument / result |
|---|---|---|
| `ListPhotos` | `s → s` | `PhotoQuery` / `PhotoPage` |
| `ListPhotoAlbums` | `() → s` | `PhotoAlbum[]` |
| `GetPhoto` | `s → s` | photo uid / `Photo` |
| `GetPhotoThumbnails` | `s → s` | `{uids: string[], preview?: boolean}` / `PhotoThumbnail[]` |
| `StartPhotoDownload` | `s → s` | `{uids: string[], destination: string}` / `PhotoDownload` |
| `ListPhotoDownloads` | `() → s` | `PhotoDownload[]` |
| `ControlPhotoDownload` | `ss → ()` | job id, action |
| `StartPhotoUpload` | `s → s` | `{files: UploadInput[]}` / `PhotoUpload` |
| `ListPhotoUploads` | `() → s` | `PhotoUpload[]` |
| `ControlPhotoUpload` | `ss → ()` | job id, action |

`PhotoQuery` accepts `albumUid`, `cursor`, `limit` (1 to 100, default 60),
`search` (filename substring), `kind` (`all`, `favourites`, `videos`), `year`
(`YYYY`) and `month` (`YYYY-MM`, in UTC). Leave `albumUid` absent for the
timeline. A cursor is opaque
and must be used with the same query. A gallery event invalidates old cursors.
Reload from the first page after `PhotosChanged`. Filtered requests examine at
most 600 entries, so an empty page can have a non-null `nextCursor`.

Year/month filtering uses SDK date placeholders before fetching decrypted nodes.
Pagination ends once the SDK iterator has passed the chosen period and no
matching cached placeholders remain. This ends only that query. Older dates
and all-dates browsing still use the same lazy collection.

The UI follows those pages on a date jump and loads further gallery pages near
the bottom of the viewport. Continuation requests run sequentially. A failed
request exposes a manual retry instead of repeating automatically. A stale
continuation refreshes once while retaining selection and the requested extent.
Explicit refresh also retains loaded pages and selection where photos remain.

```ts
type Photo = {
  uid: string;
  name: string;
  captureTime: number;             // epoch milliseconds
  size: number | null;
  mediaType: string;
  revisionUid: string;
  favourite: boolean;
  relatedUids: string[];           // related live/motion assets
  error: string | null;
  canFavourite: boolean;            // owned Photos volume only
  canTrash: boolean;                // owned Photos volume only
};
type PhotoPage = { photos: Photo[]; nextCursor: string | null; revision: number };
type PhotoAlbum = {
  uid: string; name: string; photoCount: number; coverPhotoUid: string | null;
  sharedWithMe: boolean; canWrite: boolean; canDelete: boolean;
};
type PhotoThumbnail = { uid: string; data: string | null; error: string | null };
```

Thumbnail `data` is base64 image bytes. Request no more than 12 uids per call.
`preview: false` requests SDK type 1, `true` requests type 2. A preview is not
the original file. Thumbnail responses are capped at 3 MiB per image before
base64 encoding. Their memory cache is capped at 32 MiB.

Account changes discard gallery state.
The initial SDK timeline iterator is retained between pages.
Subsequent remote changes come from the SDK event scheduler. There is no
periodic recursive gallery walk. Explicit SDK tree refresh events can discard
that iterator. Browsing an empty gallery never creates a Photos volume.

### Photo and album management

| Method | Signature | Argument / result |
|---|---|---|
| `CreatePhotoAlbum` | `s → s` | name / `PhotoAlbum` |
| `RenamePhotoAlbum` | `s → s` | `{uid: string, name: string}` / `PhotoAlbum` |
| `DeletePhotoAlbum` | `s → ()` | album uid |
| `ManagePhotos` | `s → s` | `PhotoManagementRequest` / `PhotoManagementResult` |
| `CancelPhotoOperation` | `s → ()` | operation id. Unknown or completed ids are a no-op. |

```ts
type PhotoManagementRequest = {
  operationId: string;             // unique per active call, 1..80 letters/digits/_/-
  action: 'favourite' | 'add' | 'remove';
  uids: string[];                  // 1..100 main photos; duplicates handled once
  favourite?: boolean;            // required for favourite
  albumUid?: string;              // required for add/remove
};
type PhotoManagementResult = {
  results: {uid: string; ok: boolean; error: string | null}[];
  cancelled: boolean;
  revision: number;
};
```

The UI processes larger selections in sequential calls of 25 photos,
with a unique operation ID per call. It keeps known outcomes across batches,
stops sending new batches on cancellation or a request error, and refreshes once
at the end. Management calls allow five minutes for fresh metadata, related
assets and preservation. Cancellation remains available while waiting.
The UI clears the selection only for successful album additions.

Albums include accepted albums shared with the user. `canWrite` reflects the
highest accessible SDK role, including inherited editor/admin access. Only
owned albums have `canDelete`. These flags guide the UI. The daemon checks fresh
album permissions again before writes.

Shared-album photos can be viewed, downloaded and added to writable albums.
Favourites and Trash are restricted
to the user's own Photos volume.

Cross-volume album additions use the SDK's copy semantics.
Shared album event scopes follow the SDK scheduler's cadence.
Explicit album listings discover accepted/revoked shares. There is no recurring
album enumeration.

With the pinned SDK, shared-album metadata access also requires the user's own
Photos volume. If that volume does not yet exist, browsing returns an empty
gallery without creating cloud storage. The user can explicitly create an album
or upload a supported photo to initialise their gallery. Accepted shared albums
then become available on reload.

Favourites use `updatePhotos` with `PhotoTag.Favorites` on the main photo, leaving
other tags and related-file tags intact. Favouriting an owned album-only photo
saves it to the timeline while retaining its album membership. Add includes
related assets through the SDK. The `remove` action also includes related assets.
First, it saves album-only photos to the timeline. It copies photos from
shared volumes. If Halyard cannot check that a photo is safe, it keeps the
photo in the album. The `remove` action never deletes originals.

If the album already contains the photo, Halyard checks the latest metadata.
It reports success only if the album also contains all related assets.
Otherwise it reports the SDK error.
After additions the UI clears successful items from selection, retaining failed
or unconfirmed items and keeping selection mode available for the next batch.
Error details offer dismissal without changing any mutation result.

`DeletePhotoAlbum` permanently deletes the album after UI confirmation. It
always passes `{saveToTimeline: true}` to the SDK and never `force`. Album-only
photos, including related assets, must be saved successfully before the SDK
retries deletion. Failure stops deletion. Already saved photos remain saved.

The SDK has no cancellation signal for create, rename or delete.
The UI must not offer cancellation for those calls. Explicit creation may initialise an
empty Photos volume. Names must contain 1..255 characters after trimming and
cannot contain slashes or control characters.

`ManagePhotos` remains pending while cancellable SDK work runs. Cancellation
aborts supported steps and preserves completed results. Every selected main
photo has a result. Missing SDK results and interrupted requests are errors,
never fabricated successes.

If the main photo stays in the album, some linked assets can still leave it.
Reload before retrying unconfirmed changes.
The GTK gallery and preview offer details identifying each failed photo.

Attempted writes invalidate gallery collections and album metadata and emit
`PhotosChanged`, even when a response fails or a cancellation races a write.
Affected SDK metadata is evicted too, so a lost reply cannot leave reload using
the pre-write state. Additions and favourite preparation retain SDK batching.
Account reset aborts work and suppresses old-account results. Client timeouts
also mean an outcome is unconfirmed. Check the library before retrying.

```ts
type PhotoDownloadFile = {
  uid: string; name: string; size: number | null; bytesDone: number;
  status: 'queued' | 'downloading' | 'completed' | 'failed' | 'cancelled';
  path: string | null; error: string | null;
};
type PhotoDownload = {
  id: string; destination: string; createdAt: number;
  status: 'queued' | 'downloading' | 'paused' | 'completed' | 'failed' | 'cancelled';
  files: PhotoDownloadFile[];
};
type UploadInput = {
  path: string;
  thumbnails: { type: 1 | 2; data: string }[]; // JPEG base64, one of each type
};
type PhotoUploadFile = {
  uid: string; name: string; path: string; size: number; bytesDone: number;
  status: 'queued' | 'uploading' | 'completed' | 'skipped' | 'failed' | 'cancelled';
  error: string | null;
};
type PhotoUpload = {
  id: string; destination: 'Proton Drive Photos'; createdAt: number;
  status: 'queued' | 'uploading' | 'paused' | 'completed' | 'failed' | 'cancelled';
  files: PhotoUploadFile[];
};
```

Download selections contain 1 to 1,000 photo uids. Related assets are included
once, with a maximum of 5,000 files per job. The destination must resolve inside
the user's home directory. Files first land in a `.halyard-part` temporary
file, are checked by the SDK, then published without overwriting existing
files. Collisions use numbered names. This does not create a folder pair.

A destination overlapping an existing pair follows that pair's normal rules.

Uploads accept 1 to 20 JPEG, PNG or WebP originals inside the user's home
directory. The GTK client prepares oriented JPEG previews off the main thread,
bounded to 256 and 2,048 pixels. The daemon checks paths, file type and previews
before queueing. Maximum preview data is 24 MiB per job. Original bytes are
streamed with expected size and SHA1 checks. A changed file fails and must be
chosen again.

The SDK duplicate check uses both name and content. Matching
copies receive `skipped` status. EXIF capture time is used where available in
the first 1 MiB of metadata. Otherwise the file modification date is used.
Upload may initialise a missing Photos volume. Local files remain in place.

Control actions are `pause`, `resume`, `cancel` and `retry`. Invalid transitions
fail with a user-facing error. Retry skips completed files and skipped uploads.

The daemon runs one download job and one upload job at a time. A download job
can transfer five files concurrently. Original downloads share a five-file
limit with folder sync across all pairs.

Pause stops every active transfer in the selected job and releases any download
capacity. Resume restarts unfinished
files from the beginning and retains completed files.
Cancellation returns promptly. The queue waits for all active files to stop
before retry or processing another job. Folder sync overlaps
independent downloads, keeping other actions ordered. Sync activity continues
to show one representative active file, switching when it finishes.

These queues are separate from folder reconciliation, the sync base and sync
history. Jobs and
previews are not persisted as plaintext. Jobs continue after the UI closes,
but do not survive daemon restart. Sign-out cancels jobs and clears their state.

### Photo signals

| Signal | Signature | Payload |
|---|---|---|
| `PhotosChanged` | `s` | `{revision: number}` |
| `PhotoDownloadsChanged` | `s` | `PhotoDownload[]` |
| `PhotoUploadsChanged` | `s` | `PhotoUpload[]` |

Progress signals are throttled to about four per second per queue. Transitions
are emitted immediately. `PhotosChanged` also follows successful uploads, so
a visible gallery can offer Reload without disturbing the current selection.

### Trash and video playback

| Method | Signature | Argument / result |
|---|---|---|
| `TrashPhotos` | `s → s` | `{uids: string[]}` / `PhotoTrashResult[]` |
| `StartVideoPreview` | `s → s` | video uid / `VideoPreview` |
| `ReleaseVideoPreview` | `s → ()` | preview id |

```ts
type PhotoTrashResult = { uid: string; ok: boolean; error: string | null };
type VideoPreview = {
  id: string; uid: string; status: 'ready' | 'failed';
  uri: string | null; size: number; error: string | null;
};
```

`TrashPhotos` accepts 1 to 100 selected photo/video uids and includes their
related assets (up to 1,000 files). The daemon checks that each node is a
photo before it makes any changes. It rejects folders and albums. The SDK
moves the selected photos and their related assets to Trash. You can restore
them from Proton Drive. The operation leaves local copies intact.

The UI requires a destructive-action
confirmation. Results cover individual assets, including partial failures.
Successful mutations update the gallery revision immediately and release
playback sessions for trashed videos.

`StartVideoPreview` creates an in-memory playback capability and returns an
unguessable URI on `http://127.0.0.1:<ephemeral-port>/video/<token>`. GTK uses it
as a media source. The daemon serves HTTP byte ranges through the SDK's
`getSeekableStream()`, which decrypts requested blocks and supports seeking.
It does not download the full video first or create a decrypted media file.

The listener rejects foreign origins, incorrect Host headers, unknown tokens,
multiple ranges, and invalid ranges. No CORS headers are exposed. There are at
most four previews and four concurrent requests per preview. Playback
capabilities are secrets and must not be logged or persisted.

Call `ReleaseVideoPreview` when leaving a video, changing selection or closing
the preview. Sign-out and daemon shutdown release all capabilities and abort
requests. Idle previews expire after 15 minutes without requests. The GTK
client stops its media stream before releasing the capability.

The pinned SDK seekable path does **not** perform full-file integrity checks.
Original downloads continue to use the verified download API. Videos with
unknown sizes or older revisions lacking claimed block sizes can require
Download instead. Each preview has a separate SDK client, sharing encrypted
caches and account dependencies, so unsupported seeking cannot consume the
original-download queue's capacity. Native codec support comes from GTK's
media backend. Failed streaming and codec errors provide a Download fallback.

`VideoPreviewChanged(s)` carries a `VideoPreview` when an active stream fails.
Its URI must pass the same local-host checks before GTK receives it.
