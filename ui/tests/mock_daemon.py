#!/usr/bin/env python3
"""Mock Halyard sync daemon.

A standalone stand-in for the real Node daemon, implementing the frozen D-Bus
contract in docs/dbus-api.md with believable fake data so the GTK user
interface can be developed and verified without a Proton account.

It deliberately answers some calls slowly, so that any accidental synchronous
D-Bus call in the UI shows up immediately as a frozen window.

It owns ``io.github.votton.Halyard.MockDaemon``, NOT the real daemon's name,
so it can run alongside a real daemon on the same session bus. Point the UI at
it with ``HALYARD_BUS_NAME=io.github.votton.Halyard.MockDaemon``.

Usage:
    python3 mock_daemon.py [options]

Options:
    --bus-name NAME     bus name to own (default: …Halyard.MockDaemon)
    --logged-in         start already signed in (default: signed out)
    --login-delay N     seconds before a login attempt succeeds (default: 4)
    --login-fails       make the next login attempt fail instead of succeed
    --offline           report the daemon as offline
    --no-activity       do not animate a transfer
    --quiet             do not emit periodic Notify signals
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import base64
import struct
import zlib
import uuid
import threading
import tempfile
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import random
import sys
import time

from gi.repository import Gio, GLib

#: The real daemon's name. The mock must never take this: a real daemon is
#: connected to someone's actual Proton Drive, and a UI pointed at the wrong
#: one would issue writes against live data.
PRODUCTION_BUS_NAME = "io.github.votton.Halyard.Daemon"

#: What the mock owns instead. Point the UI at it with
#: HALYARD_BUS_NAME=io.github.votton.Halyard.MockDaemon
DEFAULT_BUS_NAME = "io.github.votton.Halyard.MockDaemon"

OBJECT_PATH = "/io/github/votton/Halyard/Daemon"
INTERFACE = "io.github.votton.Halyard.Daemon"
ERROR_FAILED = "io.github.votton.Halyard.Error.Failed"

VERSION = json.loads((Path(__file__).resolve().parents[2] / "daemon/package.json").read_text())["version"] + "-mock"

INTROSPECTION = f"""
<node>
  <interface name="{INTERFACE}">
    <method name="GetStorage">
      <arg type="s" name="storage" direction="out"/>
    </method>
    <method name="GetAccount">
      <arg type="s" name="account" direction="out"/>
    </method>
    <method name="BeginLogin">
      <arg type="s" name="result" direction="out"/>
    </method>
    <method name="CancelLogin"/>
    <method name="Logout"/>

    <method name="MountOperation">
      <arg type="s" name="request" direction="in"/>
      <arg type="s" name="result" direction="out"/>
    </method>
    <method name="ListPairs">
      <arg type="s" name="pairs" direction="out"/>
    </method>
    <method name="AddPair">
      <arg type="s" name="newPair" direction="in"/>
      <arg type="s" name="pair" direction="out"/>
    </method>
    <method name="UpdatePair">
      <arg type="s" name="id" direction="in"/>
      <arg type="s" name="patch" direction="in"/>
      <arg type="s" name="pair" direction="out"/>
    </method>
    <method name="RemovePair">
      <arg type="s" name="id" direction="in"/>
      <arg type="b" name="deleteLocalState" direction="in"/>
    </method>
    <method name="SyncNow">
      <arg type="s" name="id" direction="in"/>
    </method>
    <method name="SetPaused">
      <arg type="b" name="paused" direction="in"/>
    </method>

    <method name="ListRemoteFolders">
      <arg type="s" name="parentUid" direction="in"/>
      <arg type="s" name="folders" direction="out"/>
    </method>
    <method name="CreateRemoteFolder">
      <arg type="s" name="parentUid" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="s" name="folder" direction="out"/>
    </method>

    <method name="ListTrash"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="CancelTrashListing"><arg type="s" direction="in"/></method>
    <method name="StartTrashRestore"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="ListTrashRestores"><arg type="s" direction="out"/></method>
    <method name="CancelTrashRestore"><arg type="s" direction="in"/></method>
    <signal name="TrashRestoresChanged"><arg type="s" name="payload"/></signal>

    <method name="TrashPhotos"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="CreatePhotoAlbum"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="RenamePhotoAlbum"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="DeletePhotoAlbum"><arg type="s" direction="in"/></method>
    <method name="ManagePhotos"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="CancelPhotoOperation"><arg type="s" direction="in"/></method>
    <method name="StartVideoPreview"><arg type="s" direction="in"/><arg type="s" direction="out"/></method>
    <method name="ReleaseVideoPreview"><arg type="s" direction="in"/></method>
    <signal name="VideoPreviewChanged"><arg type="s"/></signal>
    <method name="ListPhotos">
      <arg type="s" name="input0" direction="in"/>
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="ListPhotoAlbums">
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="GetPhoto">
      <arg type="s" name="input0" direction="in"/>
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="GetPhotoThumbnails">
      <arg type="s" name="input0" direction="in"/>
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="StartPhotoDownload">
      <arg type="s" name="input0" direction="in"/>
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="ListPhotoDownloads">
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="ControlPhotoDownload">
      <arg type="s" name="input0" direction="in"/>
      <arg type="s" name="input1" direction="in"/>
    </method>
    <method name="StartPhotoUpload">
      <arg type="s" name="input0" direction="in"/>
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="ListPhotoUploads">
      <arg type="s" name="output0" direction="out"/>
    </method>
    <method name="ControlPhotoUpload">
      <arg type="s" name="input0" direction="in"/>
      <arg type="s" name="input1" direction="in"/>
    </method>
    <signal name="PhotosChanged"><arg type="s" name="payload"/></signal>
    <signal name="PhotoDownloadsChanged"><arg type="s" name="payload"/></signal>
    <signal name="PhotoUploadsChanged"><arg type="s" name="payload"/></signal>

    <method name="GetStatus">
      <arg type="s" name="status" direction="out"/>
    </method>
    <method name="ListConflicts">
      <arg type="s" name="pairId" direction="in"/>
      <arg type="s" name="conflicts" direction="out"/>
    </method>
    <method name="ResolveConflict">
      <arg type="s" name="conflictId" direction="in"/>
      <arg type="s" name="resolution" direction="in"/>
    </method>
    <method name="ListHistory">
      <arg type="s" name="filter" direction="in"/>
      <arg type="s" name="entries" direction="out"/>
    </method>
    <method name="ClearHistory">
      <arg type="s" name="pairId" direction="in"/>
    </method>
    <method name="GetVersion">
      <arg type="s" name="version" direction="out"/>
    </method>
    <method name="Quit"/>

    <signal name="StatusChanged">
      <arg type="s" name="status"/>
    </signal>
    <signal name="LoginStateChanged">
      <arg type="s" name="state"/>
    </signal>
    <signal name="Notify">
      <arg type="s" name="notification"/>
    </signal>
  </interface>
</node>
"""


#: Keys UpdatePair understands. A patch with none of them is an error.
PATCH_KEYS = {"enabled", "localPath", "remoteUid", "remotePath", "excludes"}


def validate_excludes(patterns) -> list[str]:
    """Validate gitignore-style exclusions the way the contract describes.

    Raises ValueError naming the offending pattern, so the UI can show the
    message against the row it belongs to.
    """
    if not isinstance(patterns, list):
        raise ValueError("excludes must be a list of patterns.")
    cleaned: list[str] = []
    for raw in patterns:
        if not isinstance(raw, str):
            raise ValueError("excludes must be a list of strings.")
        pattern = raw.strip()
        if not pattern:
            continue
        if pattern.startswith("#"):
            cleaned.append(pattern)   # comment: kept verbatim, matches nothing
            continue
        if pattern.startswith("!"):
            raise ValueError(
                f'Exclusion "{pattern}": Patterns starting with ! are not supported. '
                'Choose the folders to exclude without using !.'
            )
        if ".." in pattern.split("/"):
            raise ValueError(
                f'Exclusion "{pattern}": Patterns cannot walk outside the '
                "pair with .."
            )
        if pattern.count("**") and "***" in pattern:
            raise ValueError(
                f'Exclusion "{pattern}": "***" is not a valid wildcard'
            )
        if pattern.startswith("~"):
            raise ValueError(
                f'Exclusion "{pattern}": Patterns are relative to the pair '
                "folder, so they cannot start with ~"
            )
        cleaned.append(pattern)
    return cleaned


def now_ms() -> int:
    return int(time.time() * 1000)


def minutes_ago(n: float) -> int:
    return now_ms() - int(n * 60_000)


HOME = os.path.expanduser("~")


def real_dir(*candidates: str) -> str:
    """First candidate that actually exists, else the first one.

    The mock never touches files, but pointing it at directories that exist
    means the UI's "folder no longer exists" validation and its subfolder
    exclusion suggestions behave the way they would in real use.
    """
    for path in candidates:
        if os.path.isdir(path):
            return path
    return candidates[0]


class MockState:
    """All the fake data, and the rules that make it move."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.logged_in = args.logged_in
        self.email = "jordan.reyes@proton.me"
        self.display_name = "Jordan Reyes"
        self.paused = False
        self.online = not args.offline
        self.login_pending = False
        self.login_timeout: int | None = None

        self.pairs: list[dict] = [
            {
                "id": "p_7f3a",
                "localPath": real_dir(f"{HOME}/Documents/Work", f"{HOME}/Documents"),
                "remotePath": "/Work",
                "remoteUid": "vol_1~node_work",
                "enabled": True,
                "excludes": ["GitHub", "*.iso"],
                "status": "syncing",
                "lastSyncAt": minutes_ago(0.5),
                "error": None,
                "stats": {
                    "pending": 14, "conflicts": 2,
                    "filesUp": 128, "filesDown": 31,
                    "bytesUp": 734_003_200, "bytesDown": 91_234_567,
                },
            },
            {
                "id": "p_2c81",
                "localPath": real_dir(f"{HOME}/Pictures/Camera", f"{HOME}/Pictures"),
                "remotePath": "/Photos/Camera Roll",
                "remoteUid": "vol_1~node_camera",
                "enabled": True,
                "excludes": [],
                "status": "idle",
                "lastSyncAt": minutes_ago(6),
                "error": None,
                "stats": {
                    "pending": 0, "conflicts": 0,
                    "filesUp": 2841, "filesDown": 12,
                    "bytesUp": 18_253_611_008, "bytesDown": 4_194_304,
                },
            },
            {
                "id": "p_9d44",
                "localPath": real_dir(f"{HOME}/Notes", f"{HOME}/Music"),
                "remotePath": "/Notes",
                "remoteUid": "vol_1~node_notes",
                "enabled": True,
                "excludes": [],
                "status": "error",
                "lastSyncAt": minutes_ago(94),
                "error": "The remote folder no longer exists. It may have been "
                         "moved to trash in Proton Drive.",
                "stats": {
                    "pending": 7, "conflicts": 1,
                    "filesUp": 63, "filesDown": 63,
                    "bytesUp": 1_048_576, "bytesDown": 2_097_152,
                },
            },
            {
                "id": "p_4b06",
                "localPath": real_dir(f"{HOME}/Documents/Design Assets", f"{HOME}/Videos"),
                "remotePath": "/Design/Assets",
                "remoteUid": "vol_1~node_assets",
                "enabled": True,
                "excludes": ["/Renders", "**/cache"],
                "status": "scanning",
                "lastSyncAt": minutes_ago(38),
                "error": None,
                "stats": {
                    "pending": 219, "conflicts": 0,
                    "filesUp": 0, "filesDown": 0,
                    "bytesUp": 0, "bytesDown": 0,
                },
            },
            {
                "id": "p_5e17",
                "localPath": real_dir(f"{HOME}/Archive/2024", f"{HOME}/Downloads"),
                "remotePath": "/Archive/2024",
                "remoteUid": "vol_1~node_archive",
                "enabled": False,
                "excludes": [],
                "status": "paused",
                "lastSyncAt": minutes_ago(60 * 24 * 3),
                "error": None,
                "stats": {
                    "pending": 0, "conflicts": 0,
                    "filesUp": 9317, "filesDown": 0,
                    "bytesUp": 47_284_318_208, "bytesDown": 0,
                },
            },
        ]

        self.conflicts: list[dict] = [
            {
                "id": "c_19ab",
                "pairId": "p_7f3a",
                "path": "proposals/q3-roadmap.md",
                "kind": "bothModified",
                "detectedAt": minutes_ago(22),
                "keptCopyPath": "proposals/q3-roadmap (conflict 2026-07-19).md",
                "localModifiedAt": minutes_ago(25),
                "remoteModifiedAt": minutes_ago(23),
            },
            {
                "id": "c_2f70",
                "pairId": "p_7f3a",
                "path": "budget/2026-forecast.ods",
                "kind": "remoteDeletedLocalModified",
                "detectedAt": minutes_ago(140),
                "keptCopyPath": "budget/2026-forecast.ods",
                "localModifiedAt": minutes_ago(150),
                "remoteModifiedAt": None,
            },
            {
                "id": "c_88c2",
                "pairId": "p_9d44",
                "path": "daily/2026-07-14.md",
                "kind": "localDeletedRemoteModified",
                "detectedAt": minutes_ago(300),
                "keptCopyPath": "daily/2026-07-14.md",
                "localModifiedAt": None,
                "remoteModifiedAt": minutes_ago(310),
            },
        ]

        # Remote folder tree: uid -> list of child folders.
        self.remote_tree: dict[str, list[dict]] = {
            "": [
                {"uid": "vol_1~node_work", "name": "Work", "path": "/Work",
                 "hasChildren": True},
                {"uid": "vol_1~node_photos", "name": "Photos", "path": "/Photos",
                 "hasChildren": True},
                {"uid": "vol_1~node_notes", "name": "Notes", "path": "/Notes",
                 "hasChildren": False},
                {"uid": "vol_1~node_design", "name": "Design", "path": "/Design",
                 "hasChildren": True},
                {"uid": "vol_1~node_archive_root", "name": "Archive",
                 "path": "/Archive", "hasChildren": True},
                {"uid": "vol_shared~trips", "name": "Trips",
                 "path": "/Shared with me/Trips", "hasChildren": True,
                 "sharedWithMe": True, "canWrite": True},
                {"uid": "vol_shared~reference", "name": "Reference",
                 "path": "/Shared with me/Reference", "hasChildren": False,
                 "sharedWithMe": True, "canWrite": False},
            ],
            "vol_1~node_work": [
                {"uid": "vol_1~node_proposals", "name": "proposals",
                 "path": "/Work/proposals", "hasChildren": False},
                {"uid": "vol_1~node_budget", "name": "budget",
                 "path": "/Work/budget", "hasChildren": False},
                {"uid": "vol_1~node_contracts", "name": "contracts",
                 "path": "/Work/contracts", "hasChildren": True},
            ],
            "vol_1~node_photos": [
                {"uid": "vol_1~node_camera", "name": "Camera Roll",
                 "path": "/Photos/Camera Roll", "hasChildren": False},
                {"uid": "vol_1~node_2025", "name": "2025",
                 "path": "/Photos/2025", "hasChildren": False},
            ],
            "vol_1~node_design": [
                {"uid": "vol_1~node_assets", "name": "Assets",
                 "path": "/Design/Assets", "hasChildren": False},
                {"uid": "vol_1~node_mockups", "name": "Mockups",
                 "path": "/Design/Mockups", "hasChildren": False},
            ],
            "vol_1~node_archive_root": [
                {"uid": "vol_1~node_archive", "name": "2024",
                 "path": "/Archive/2024", "hasChildren": False},
                {"uid": "vol_1~node_archive23", "name": "2023",
                 "path": "/Archive/2023", "hasChildren": False},
            ],
            "vol_1~node_contracts": [
                {"uid": "vol_1~node_signed", "name": "signed",
                 "path": "/Work/contracts/signed", "hasChildren": False},
            ],
            "vol_1~node_notes": [],
            "vol_1~node_camera": [],
            "vol_1~node_2025": [],
            "vol_1~node_assets": [],
            "vol_1~node_mockups": [],
            "vol_1~node_archive": [],
            "vol_1~node_archive23": [],
            "vol_1~node_signed": [],
            "vol_shared~trips": [
                {"uid": "vol_shared~summer", "name": "Summer",
                 "path": "/Shared with me/Trips/Summer", "hasChildren": False,
                 "sharedWithMe": True, "canWrite": True},
            ],
            "vol_shared~summer": [],
            "vol_shared~reference": [],
        }

        for folders in self.remote_tree.values():
            for folder in folders:
                folder.setdefault("sharedWithMe", False)
                folder.setdefault("canWrite", True)

        # Activity log. Deliberately spread across several days and both
        # directions, with one failure and one deletion, so the grouping,
        # filters and error styling all have something to render.
        self.history: list[dict] = self._seed_history()

        self._transfer_queue = [
            ("upload", "proposals/q3-roadmap.md", 1_048_576),
            ("upload", "budget/2026-forecast.ods", 8_912_896),
            ("download", "contracts/signed/msa-2026.pdf", 3_407_872),
            ("upload", "design/hero-shot@2x.png", 24_117_248),
        ]
        if getattr(args, "no_pairs", False):
            self.pairs = []
            self.conflicts = []
            self.history = []

        self._transfer_index = 0
        self.activity: dict | None = None
        if not args.no_activity and self.pairs:
            self._start_next_transfer()

    # -- fake activity ---------------------------------------------------

    @staticmethod
    def _seed_history() -> list[dict]:
        """Newest first, with ids descending, exactly as the daemon returns."""
        rows = [
            # (minutes ago, pairId, action, path, toPath, type, size, error)
            (3, "p_7f3a", "updatedRemote", "proposals/q3-roadmap.md",
             None, "file", 1_048_576, None),
            (8, "p_7f3a", "uploaded", "design/hero-shot@2x.png",
             None, "file", 24_117_248, None),
            (19, "p_2c81", "downloaded", "2026-07-19_143022.jpg",
             None, "file", 4_194_304, None),
            (44, "p_7f3a", "deletedLocal", "archive/old-notes.txt",
             None, "file", None, None),
            (52, "p_9d44", "uploaded", "recipes/sourdough.md",
             None, "file", 8_192, "Permission denied"),
            (95, "p_7f3a", "movedRemote", "budget/2026-forecast.ods",
             "finance/2026-forecast.ods", "file", None, None),
            (140, "p_2c81", "createdLocalFolder", "2026/July",
             None, "folder", None, None),
            (60 * 26, "p_7f3a", "trashedRemote", "scratch/tmp-export.csv",
             None, "file", None, None),
            (60 * 27, "p_9d44", "updatedLocal", "recipes/focaccia.md",
             None, "file", 12_288, None),
            (60 * 50, "p_2c81", "downloaded", "2026-07-17_090114.jpg",
             None, "file", 3_355_443, None),
            (60 * 74, "p_7f3a", "movedLocal", "drafts/intro.md",
             "proposals/intro.md", "file", None, None),
            (60 * 96, "p_7f3a", "deletedLocal", "archive/2024-invoices.zip",
             None, "file", None, None),
        ]
        return [
            {
                "id": len(rows) - index,
                "pairId": pair_id,
                "at": minutes_ago(minutes),
                "action": action,
                "path": path,
                "toPath": to_path,
                "type": kind,
                "size": size,
                "outcome": "failed" if error else "ok",
                "error": error,
            }
            for index, (minutes, pair_id, action, path, to_path, kind, size,
                        error) in enumerate(rows)
        ]

    # -- serialisation ---------------------------------------------------

    def account(self) -> dict:
        if not self.logged_in:
            return {"loggedIn": False, "email": None, "displayName": None}
        return {
            "loggedIn": True,
            "email": self.email,
            "displayName": self.display_name,
        }

    def status(self) -> dict:
        pairs = [
            {
                **pair,
                "status": (
                    "waiting"
                    if self.logged_in and not self.online
                    and pair["enabled"] and pair["status"] != "error"
                    else pair["status"]
                ),
            }
            for pair in self.pairs
        ]
        return {
            "version": VERSION,
            "loggedIn": self.logged_in,
            "email": self.email if self.logged_in else None,
            "paused": self.paused,
            "online": self.online,
            "offlineStorage": None,
            "activity": self.activity,
            # The real daemon lists pairs from its database regardless of the
            # login state; hiding them here made the mock kinder than reality.
            "pairs": pairs,
        }

    def find_pair(self, pair_id: str) -> dict | None:
        return next((p for p in self.pairs if p["id"] == pair_id), None)

    def remote_folder(self, uid: str) -> dict | None:
        return next((folder for folders in self.remote_tree.values()
                     for folder in folders if folder["uid"] == uid), None)

    def require_writable_folder(self, uid: str) -> None:
        folder = self.remote_folder(uid)
        if folder and not folder["canWrite"]:
            raise ValueError("This Proton Drive folder is read-only. "
                             "Two-way sync requires editing access. Your local files are kept.")

    # -- remote folder creation -----------------------------------------

    def create_folder(self, parent_uid: str, name: str) -> dict:
        """Add a folder under ``parent_uid`` and return it.

        Shared by CreateRemoteFolder and AddPair's create-remote path so both
        behave identically. An empty ``parent_uid`` creates it at the root.
        """
        name = name.strip()
        if not name:
            raise ValueError("Folder name cannot be empty.")
        if "/" in name:
            raise ValueError("Folder names cannot contain “/”.")
        parent = self.remote_folder(parent_uid)
        if parent and not parent["canWrite"]:
            raise ValueError("This Proton Drive folder is read-only. "
                             "Two-way sync requires editing access. Your local files are kept.")
        siblings = self.remote_tree.setdefault(parent_uid, [])
        if any(f["name"].lower() == name.lower() for f in siblings):
            raise ValueError(f"A folder called “{name}” already exists here.")
        parent_path = ""
        for children in self.remote_tree.values():
            for folder in children:
                if folder["uid"] == parent_uid:
                    parent_path = folder["path"]
                    break
        folder = {
            "uid": f"vol_1~node_{random.randint(0x100000, 0xffffff):06x}",
            "name": name,
            "path": f"{parent_path}/{name}",
            "hasChildren": False,
            "sharedWithMe": bool(parent and parent["sharedWithMe"]),
            "canWrite": True,
        }
        siblings.append(folder)
        self.remote_tree[folder["uid"]] = []
        for children in self.remote_tree.values():
            for existing in children:
                if existing["uid"] == parent_uid:
                    existing["hasChildren"] = True
        return folder

    # -- the animated transfer ------------------------------------------

    def _start_next_transfer(self) -> None:
        kind, path, total = self._transfer_queue[
            self._transfer_index % len(self._transfer_queue)
        ]
        self._transfer_index += 1
        pair_id = "p_7f3a" if not path.startswith("design/") else "p_4b06"
        self.activity = {
            "pairId": pair_id,
            "kind": kind,
            "path": path,
            "bytesDone": 0,
            "bytesTotal": total,
        }

    def tick(self) -> bool:
        """Advance the fake transfer. Returns True if something changed."""
        if self.paused or not self.online or not self.logged_in:
            if self.activity is not None:
                self.activity = None
                return True
            return False
        if self.args.no_activity or not self.pairs:
            return False
        if self.activity is None:
            # Signing in (or resuming) picks the transfer back up, so the UI
            # always has live progress to render.
            self._start_next_transfer()
            return True

        act = self.activity
        step = max(int(act["bytesTotal"] * random.uniform(0.03, 0.11)), 16384)
        act["bytesDone"] = min(act["bytesDone"] + step, act["bytesTotal"])

        pair = self.find_pair(act["pairId"])
        if pair is not None and pair["status"] not in ("syncing",):
            pair["status"] = "syncing"

        if act["bytesDone"] >= act["bytesTotal"]:
            finished = dict(act)
            if pair is not None:
                pair["lastSyncAt"] = now_ms()
                pair["stats"]["pending"] = max(
                    0, pair["stats"]["pending"] - 1
                )
                if finished["kind"] == "upload":
                    pair["stats"]["filesUp"] += 1
                    pair["stats"]["bytesUp"] += finished["bytesTotal"]
                else:
                    pair["stats"]["filesDown"] += 1
                    pair["stats"]["bytesDown"] += finished["bytesTotal"]
            self._start_next_transfer()
        return True


def mock_photo(index):
    year, month = divmod(2026 * 12 + 9 - index // 32, 12)
    return {"uid": f"photo-{index}", "name": f"IMG_{index % 24:04d}.jpg", "captureTime": int(time.mktime((year, month + 1, 1 + index % 28, 12, 0, 0, 0, 0, -1)) * 1000),
            "size": 3200000 + index * 7000, "mediaType": "video/webm" if index % 17 == 0 else "image/jpeg", "revisionUid": f"rev-{index}",
            "favourite": index % 5 == 0, "relatedUids": ["photo-related"] if index == 1 else [], "error": None,
            "canFavourite": True, "canTrash": True}


def mock_preview(index):
    width, height = 256, 192
    raw = b"".join(b"\0" + bytes(v for x in range(width) for v in ((x + index * 37) % 256, (y + index * 23) % 256, 145)) for y in range(height))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


class MockDaemon:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.bus_name = args.bus_name
        self.photos = [] if args.no_photos else sorted([mock_photo(i) for i in range(args.photo_count)], key=lambda p: p["captureTime"], reverse=True)
        self.photo_revision = 0
        self.photo_timeline = {p["uid"] for p in self.photos}
        self.photo_albums = [{"uid": "album-1", "name": "Summer", "sharedWithMe": False, "canWrite": True, "canDelete": True}] if self.photos else []
        self.album_members = {"album-1": {p["uid"] for i, p in enumerate(self.photos) if i % 3 == 0}}
        self.photo_operations = {}
        if args.photo_management_fixture:
            self.photo_albums.extend([
                {"uid": "shared-viewer", "name": "Shared read-only", "sharedWithMe": True, "canWrite": False, "canDelete": False},
                {"uid": "shared-editor", "name": "Shared editable", "sharedWithMe": True, "canWrite": True, "canDelete": False}])
            shared = dict(mock_photo(97), uid="shared-photo", canFavourite=False, canTrash=False)
            self.photos.append(shared)
            self.album_members.update({"shared-viewer": {shared["uid"]}, "shared-editor": {shared["uid"]}})
            self.photo_timeline.discard("photo-1")
            self.album_members["album-1"].add("photo-1")
        self.downloads = []
        self.trash_listings = {}
        self.trash_restores = []
        self.trash_items = {source: [] for source in ("drive", "photos")}
        for source, entries in {
            "drive": [("report", "Report.md", "file"), ("folder", "Project notes", "folder"),
                      ("collision", "Budget.xlsx", "file"), ("missing", "Orphan.txt", "file"),
                      ("child", "Old notes.txt", "file"), ("unknown", "Interrupted.pdf", "file")]
                     + [(f"archived-{n}", f"Archived {n:02d}.txt", "file") for n in range(49)],
            "photos": [("live", "IMG_2042.jpg", "photo"), ("companion", "IMG_2042.mov", "photo"),
                       ("album", "Summer", "album"), ("photo-folder", "Photo folder", "folder")],
        }.items():
            deleted_at = minutes_ago(180 * 24 * 60)
            for uid, name, kind in entries:
                self.trash_items[source].append({"uid": uid, "source": source, "name": name, "type": kind,
                    "size": None if kind in ("folder", "album") else 4096,
                    "trashedAt": deleted_at, "error": None})
        # Deliberately unordered dates and mixed sizes, including a newer item
        # on the second page, exercise client sorting across SDK pages.
        overrides = {
            "report": {"trashedAt": minutes_ago(10), "size": 2_700_000},
            "folder": {"trashedAt": minutes_ago(20 * 24 * 60)},
            "collision": {"trashedAt": minutes_ago(60 * 24 * 60), "size": 3_145_728},
            "missing": {"trashedAt": minutes_ago(120 * 24 * 60)},
            "unknown": {"trashedAt": minutes_ago(45 * 24 * 60)},
            "archived-47": {"name": "Archived 100.txt"},
            "archived-48": {"name": "Archived 9.txt", "trashedAt": minutes_ago(5), "size": 0},
        }
        for entry in self.trash_items["drive"]: entry.update(overrides.get(entry["uid"], {}))
        self.trash_items["drive"].append({"uid": "unreadable", "source": "drive", "name": "Unavailable name", "type": "file",
                                         "size": None, "trashedAt": None, "error": "The item name could not be decrypted."})
        self.uploads = []
        self.video_server = None
        self.video_sessions = {}
        self.state = MockState(args)
        self.mount_work = tempfile.TemporaryDirectory()
        self.mount_token = None
        self.mount_items = {
            pair["remoteUid"]: dict(uid=pair["remoteUid"], parent="root", folder=True,
                                    name=pair["remotePath"][1:], revision="")
            for pair in self.state.pairs if pair["remotePath"].count("/") == 1
        }
        self.sharing_token = None
        self.shares = {}
        self.mount_rules = {}
        self.mount_bytes = {}
        self.loop = GLib.MainLoop()
        self.connection: Gio.DBusConnection | None = None
        self.reg_id = 0
        self.exit_code = 0
        self.node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION)

    # -- lifecycle -------------------------------------------------------

    def run(self) -> int:
        Gio.bus_own_name(
            Gio.BusType.SESSION,
            self.bus_name,
            # Never REPLACE and never ALLOW_REPLACEMENT: the mock must lose
            # cleanly rather than fight another process for a name.
            Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
            self._on_bus_acquired,
            self._on_name_acquired,
            self._on_name_lost,
        )
        GLib.timeout_add(250, self._on_tick)
        if not self.args.quiet:
            GLib.timeout_add_seconds(21, self._on_periodic_notify)
        self.loop.run()
        return self.exit_code

    def _on_bus_acquired(self, connection: Gio.DBusConnection, name: str) -> None:
        self.connection = connection
        register = (
            getattr(connection, "register_object_with_closures2", None)
            or getattr(connection, "register_object_with_closures", None)
            or connection.register_object
        )
        self.reg_id = register(
            OBJECT_PATH,
            self.node_info.interfaces[0],
            self._on_method_call,
            None,
            None,
        )

    def _on_name_acquired(self, connection, name) -> None:
        log(f"owning {name}")
        log(f"point the UI at it with HALYARD_BUS_NAME={name}")
        log(f"signed {'in' if self.state.logged_in else 'out'}; "
            f"{len(self.state.pairs)} pairs, "
            f"{len(self.state.conflicts)} conflicts")

    def _on_name_lost(self, connection, name) -> None:
        # With DO_NOT_QUEUE this means somebody else already owns the name.
        log(f"could not take {name} — another process already owns it.")
        log("Refusing to fight over the bus name. Exiting.")
        self.exit_code = 1
        self.loop.quit()

    # -- signal emission -------------------------------------------------

    def emit(self, signal: str, payload) -> None:
        if self.connection is None:
            return
        body = payload if isinstance(payload, str) else json.dumps(payload)
        self.connection.emit_signal(
            None, OBJECT_PATH, INTERFACE, signal, GLib.Variant("(s)", [body])
        )

    def emit_status(self) -> None:
        self.emit("StatusChanged", self.state.status())

    def _on_tick(self) -> bool:
        self._tick_photos()
        if self.state.tick():
            self.emit_status()
        return True

    def _on_periodic_notify(self) -> bool:
        if not self.state.logged_in:
            return True
        self.emit("Notify", {
            "kind": "info",
            "title": "Sync complete",
            "body": "Work is up to date — 14 files uploaded.",
        })
        return True

    # -- method dispatch -------------------------------------------------

    def _on_method_call(self, connection, sender, object_path, interface_name,
                        method_name, parameters, invocation) -> None:
        args = list(parameters.unpack())
        log(f"call {method_name}" if "Photo" in method_name or method_name == "MountOperation" else f"call {method_name}{tuple(args) if args else '()'}")
        handler = getattr(self, f"_do_{method_name}", None)
        if handler is None:
            invocation.return_dbus_error(
                "org.freedesktop.DBus.Error.UnknownMethod",
                f"No such method {method_name}",
            )
            return
        try:
            handler(invocation, *args)
        except Exception as exc:  # surfaced to the UI verbatim, as documented
            invocation.return_dbus_error(ERROR_FAILED, str(exc))

    @staticmethod
    def _reply_json(invocation, payload, delay_ms: int = 0) -> None:
        body = json.dumps(payload)

        def send() -> bool:
            invocation.return_value(GLib.Variant("(s)", [body]))
            return False

        if delay_ms:
            GLib.timeout_add(delay_ms, send)
        else:
            send()

    @staticmethod
    def _reply_void(invocation, delay_ms: int = 0) -> None:
        def send() -> bool:
            invocation.return_value(None)
            return False

        if delay_ms:
            GLib.timeout_add(delay_ms, send)
        else:
            send()

    # -- account ---------------------------------------------------------

    def _do_GetStorage(self, invocation):
        if not self.state.logged_in:
            raise ValueError("Sign in first.")
        self._reply_json(invocation, dict(used=38_000_000_000, total=500_000_000_000, split=False))

    def _do_GetAccount(self, invocation) -> None:
        self._reply_json(invocation, self.state.account(), delay_ms=120)

    def _do_BeginLogin(self, invocation) -> None:
        st = self.state
        if st.logged_in:
            invocation.return_dbus_error(ERROR_FAILED, "Already signed in.")
            return
        st.login_pending = True
        url = ("https://account.proton.me/authorize"
               f"?app=halyard&fork={random.randint(10**7, 10**8)}")
        # The real daemon contacts Proton before it can hand back a URL.
        self._reply_json(invocation, {"signInUrl": url}, delay_ms=700)

        def announce_pending() -> bool:
            if st.login_pending:
                self.emit("LoginStateChanged", {"state": "pending", "error": None})
            return False

        GLib.timeout_add(800, announce_pending)

        def finish() -> bool:
            if not st.login_pending:
                return False
            st.login_pending = False
            st.login_timeout = None
            if self.args.login_fails:
                self.emit("LoginStateChanged", {
                    "state": "failed",
                    "error": "The sign-in session expired before it was "
                             "approved. Please try again.",
                })
                return False
            st.logged_in = True
            self.emit("LoginStateChanged", {"state": "success", "error": None})
            self.emit_status()
            self.emit("Notify", {
                "kind": "info",
                "title": "Signed in to Proton Drive",
                "body": f"Connected as {st.email}.",
            })
            return False

        st.login_timeout = GLib.timeout_add_seconds(
            max(self.args.login_delay, 1) + 1, finish
        )

    def _do_CancelLogin(self, invocation) -> None:
        st = self.state
        if st.login_timeout is not None:
            GLib.source_remove(st.login_timeout)
            st.login_timeout = None
        was_pending = st.login_pending
        st.login_pending = False
        self._reply_void(invocation)
        if was_pending:
            self.emit("LoginStateChanged", {"state": "cancelled", "error": None})

    def _do_Logout(self, invocation) -> None:
        self.mount_token = None
        self.shares.clear()
        self.state.logged_in = False
        self.downloads.clear(); self.uploads.clear(); self.video_sessions.clear()
        self.trash_listings.clear(); self.trash_restores.clear()
        self.emit("TrashRestoresChanged", [])
        self.emit("PhotoDownloadsChanged", []); self.emit("PhotoUploadsChanged", [])
        self.state.activity = None
        self._reply_void(invocation, delay_ms=300)
        GLib.timeout_add(350, lambda: (self.emit_status(), False)[1])

    # -- pairs -----------------------------------------------------------

    def _do_ListTrash(self, invocation, raw):
        query = json.loads(raw)
        source, uid = query.get("source"), query.get("requestId")
        if not self.state.logged_in: raise ValueError("Not signed in to Proton Drive")
        if source not in self.trash_items or not uid: raise ValueError("The Trash listing request is invalid.")
        cursor = query.get("cursor")
        if cursor:
            listing = self.trash_listings.get(uid)
            if not listing or listing[0] != source or cursor != f"{uid}:{listing[1]}":
                raise ValueError("This Trash page has expired. Refresh to continue.")
            offset = listing[1]
        else:
            offset = 0
            self.trash_listings[uid] = (source, offset)
        items = self.trash_items[source][offset:offset + 50]
        offset += len(items)
        next_cursor = f"{uid}:{offset}" if offset < len(self.trash_items[source]) else None

        def finish():
            if uid not in self.trash_listings:
                invocation.return_dbus_error(ERROR_FAILED, "Trash loading was cancelled.")
            else:
                if next_cursor: self.trash_listings[uid] = (source, offset)
                else: self.trash_listings.pop(uid, None)
                self._reply_json(invocation, {"items": items, "nextCursor": next_cursor})
            return False
        GLib.timeout_add(180, finish)

    def _do_CancelTrashListing(self, invocation, uid):
        self.trash_listings.pop(uid, None)
        self._reply_void(invocation)

    def _do_ListTrashRestores(self, invocation): self._reply_json(invocation, self.trash_restores)

    def _do_StartTrashRestore(self, invocation, raw):
        request = json.loads(raw)
        source, uids = request.get("source"), request.get("uids")
        if not self.state.logged_in: raise ValueError("Not signed in to Proton Drive")
        if any(job["status"] == "running" for job in self.trash_restores): raise ValueError("Wait for the current restore to finish or cancel it.")
        if source not in self.trash_items or not isinstance(uids, list) or not 1 <= len(uids) <= 100: raise ValueError("Select between 1 and 100 items to restore.")
        chosen = list(dict.fromkeys(uids))
        if source == "photos" and any(uid in chosen for uid in ("live", "companion")):
            for uid in ("live", "companion"):
                if uid not in chosen: chosen.append(uid)
        results = []
        for uid in chosen:
            entry = next((entry for entry in self.trash_items[source] if entry["uid"] == uid), None)
            if not entry: raise ValueError("This Trash item is no longer listed. Refresh and select it again.")
            if entry["error"]: raise ValueError(entry["error"])
            results.append({**entry, "status": "pending"})
        results.sort(key=lambda r: r["type"] != "folder")
        job = {"id": uuid.uuid4().hex, "source": source, "createdAt": now_ms(), "status": "running", "results": results, "refreshError": None}
        self.trash_restores.insert(0, job)
        self.emit("TrashRestoresChanged", self.trash_restores)
        self._reply_json(invocation, job)

        def step():
            if job not in self.trash_restores or job["status"] != "running": return False
            pending = next((entry for entry in results if entry["status"] == "pending"), None)
            if not pending:
                job["status"] = "completed"
                self.trash_listings.clear()
                if source == "photos": self.photo_revision += 1; self.emit("PhotosChanged", {"revision": self.photo_revision})
                self.emit("TrashRestoresChanged", self.trash_restores)
                return False
            uid = pending["uid"]
            errors = {"collision": "An item with this name already exists in the original folder.",
                      "missing": "The original parent is unavailable. Restore this item using Proton Drive on the web.",
                      "child": "The original parent folder is in Trash. Restore that folder first, then retry this item."}
            if uid == "child" and any(r["uid"] == "folder" and r["status"] == "restored" for r in results): errors.pop("child")
            if uid in errors: pending.update(status="failed", error=errors[uid])
            elif uid == "unknown": pending.update(status="unknown", error="Could not confirm the restore. Refresh Trash before retrying.")
            else:
                pending["status"] = "restored"
                self.trash_items[source] = [entry for entry in self.trash_items[source] if entry["uid"] != uid]
            self.emit("TrashRestoresChanged", self.trash_restores)
            return True
        GLib.timeout_add(220, step)

    def _do_CancelTrashRestore(self, invocation, uid):
        job = next((job for job in self.trash_restores if job["id"] == uid), None)
        if not job: raise ValueError("This restore request is no longer available.")
        if job["status"] == "running":
            job["status"] = "cancelled"
            for entry in job["results"]:
                if entry["status"] == "pending": entry["status"] = "cancelled"
            self.trash_listings.clear()
            self.emit("TrashRestoresChanged", self.trash_restores)
        self._reply_void(invocation)

    def _mount_status(self, uid):
        rule = self.mount_rules.get(uid, "automatic")
        roots = {pair["remoteUid"] for pair in self.state.pairs}
        inherited = None
        while uid != "root" and uid not in roots:
            inherited = inherited or self.mount_rules.get(uid)
            uid = self.mount_items[uid]["parent"]
        linked = uid in roots
        effective = inherited or self.mount_rules.get(uid, "offline" if linked else "online")
        return dict(rule=rule, availability="linked" if linked and effective == "offline"
                    else effective, linked=linked)

    def _sharing(self, req):
        uid = req["uid"]
        item = self.mount_items[uid]
        parts = []
        while item:
            parts.insert(0, item["name"])
            item = self.mount_items.get(item["parent"])
        if req["relative"] != "/".join(parts):
            raise ValueError("Select the item again.")
        state = self.shares.setdefault(uid, dict(people=[], link=None))
        change = req["change"]
        action = change["action"]
        if action == "enable" and not state["link"]:
            state["link"] = dict(url="https://example.invalid/share/#" + uuid.uuid4().hex,
                                 password=None, expires=None, role="viewer")
        elif action == "disable":
            state["link"] = None
        elif action in ("password", "expiry"):
            state["link"]["password" if action == "password" else "expires"] = change["value"]
        elif action in ("invite", "role", "remove"):
            email = change["email"]
            if "@" not in email:
                raise ValueError("Enter one email address.")
            state["people"] = [p for p in state["people"] if p["email"] != email]
            if action != "remove":
                state["people"].append(dict(email=email, role=change["role"], status="invited"))
        elif action not in ("enable", "read"):
            raise ValueError("Invalid sharing request.")
        return state

    def _do_MountOperation(self, invocation, raw):
        req = json.loads(raw)
        op = req["op"]
        result = {}
        if not self.state.logged_in:
            raise ValueError("Sign in first.")
        if op == "start":
            self.mount_token = uuid.uuid4().hex
            self.sharing_token = uuid.uuid4().hex
            result = dict(token=self.mount_token, sharingToken=self.sharing_token, root="root", path=str(Path.home() / "Halyard Drive"))
        elif not self.mount_token or req["token"] != (self.sharing_token if op == "sharing" else self.mount_token):
            raise ValueError("Mount expired.")
        elif op == "stop":
            self.mount_token = None
        elif req.get("uid") not in (None, "", "root") and op in (
            "stage", "save", "trash", "rename", "availability", "sharing"
        ) and (
            self.mount_items[req["uid"]]["parent"] != req.get("sourceParent", req.get("parent"))
            or self.mount_items[req["uid"]]["name"] != req.get("sourceName", req.get("name"))
            or self.mount_items[req["uid"]]["revision"] != req["revision"]
        ):
            raise ValueError("The item changed on Drive. Refresh the folder and try again.")
        elif op == "sharing":
            result = self._sharing(req)
        elif op in ("availability", "status"):
            uid = req["uid"]
            if op == "availability":
                if self._mount_status(uid)["linked"] and req["rule"] != "offline" and not req.get("confirmed"):
                    raise ValueError("Confirm removal of local copies in the paired folder.")
                if req["rule"] == "automatic":
                    self.mount_rules.pop(uid, None)
                elif req["rule"] in ("online", "offline"):
                    self.mount_rules[uid] = req["rule"]
                else:
                    raise ValueError("Invalid offline setting.")
            result = self._mount_status(uid)
        elif op == "list":
            # Local-backed directories always return a fresh overlay.
            result = dict(version=None, entries=[dict(item, **self._mount_status(item["uid"]))
                                   for item in self.mount_items.values()
                                   if item["parent"] == req["parent"]])
        elif op == "stage":
            stage = uuid.uuid4().hex
            file = Path(self.mount_work.name) / stage
            file.write_bytes(b"" if req["truncate"] else self.mount_bytes[req["uid"]])
            result = dict(stage=stage, file=str(file))
        elif op in ("save", "mkdir", "rename"):
            uid = req.get("uid") or uuid.uuid4().hex
            if op == "save":
                stage = uuid.UUID(req["stage"]).hex
                self.mount_bytes[uid] = (Path(self.mount_work.name) / stage).read_bytes()
            if req.get("target"):
                self.mount_items.pop(req["target"])
            result = dict(uid=uid, parent=req["parent"], name=req["name"],
                          folder=op == "mkdir" or self.mount_items.get(uid, {}).get("folder", False),
                          size=len(self.mount_bytes.get(uid, b"")), revision=uuid.uuid4().hex)
            self.mount_items[uid] = result
        elif op == "trash":
            self.mount_items.pop(req["uid"])
        elif op != "release":
            raise ValueError("Unknown mount operation.")
        self._reply_json(invocation, result)

    def _do_ListPairs(self, invocation) -> None:
        self._reply_json(invocation, self.state.pairs, delay_ms=150)

    def _do_AddPair(self, invocation, new_pair_json: str) -> None:
        data = json.loads(new_pair_json)
        local = data.get("localPath")
        if not local:
            raise ValueError("localPath is required.")
        if any(p["localPath"] == local for p in self.state.pairs):
            raise ValueError(f"{local} is already synced.")
        excludes = validate_excludes(data.get("excludes") or [])

        remote_uid = data.get("remoteUid") or ""
        remote_path = data.get("remotePath") or "/"
        if data.get("createRemote") and not remote_uid:
            # Make a folder at the top of My Files and pair with it, the way
            # the real daemon does when there is no remote counterpart yet.
            name = (data.get("remoteName")
                    or os.path.basename(local.rstrip("/")))
            folder = self.state.create_folder("", name)
            remote_uid = folder["uid"]
            remote_path = folder["path"]
        elif not remote_uid:
            raise ValueError(
                "remoteUid is required unless createRemote is set."
            )

        self.state.require_writable_folder(remote_uid)
        pair = {
            "id": f"p_{random.randint(0x1000, 0xffff):04x}",
            "localPath": local,
            "remotePath": remote_path,
            "remoteUid": remote_uid,
            "enabled": True,
            "excludes": excludes,
            "status": "setup",
            "lastSyncAt": None,
            "error": None,
            "stats": {"pending": 0, "conflicts": 0, "filesUp": 0,
                      "filesDown": 0, "bytesUp": 0, "bytesDown": 0},
        }
        self.state.pairs.append(pair)
        self._reply_json(invocation, pair, delay_ms=600)

        def progress() -> bool:
            pair["status"] = "scanning"
            pair["stats"]["pending"] = random.randint(20, 400)
            self.emit_status()
            return False

        GLib.timeout_add_seconds(2, progress)

        def settle() -> bool:
            pair["status"] = "idle"
            pair["stats"]["pending"] = 0
            pair["lastSyncAt"] = now_ms()
            self.emit_status()
            self.emit("Notify", {
                "kind": "info",
                "title": "Folder pair ready",
                "body": f"{os.path.basename(local)} is now syncing with "
                        f"{pair['remotePath']}.",
            })
            return False

        GLib.timeout_add_seconds(7, settle)

    def _do_UpdatePair(self, invocation, pair_id: str, patch_json: str) -> None:
        pair = self.state.find_pair(pair_id)
        if pair is None:
            raise ValueError(f"No folder pair with id {pair_id}.")
        patch = json.loads(patch_json)
        if not isinstance(patch, dict) or not (PATCH_KEYS & set(patch)):
            raise ValueError(
                "The update contained nothing that can be changed."
            )
        if "remoteUid" in patch:
            self.state.require_writable_folder(patch["remoteUid"])
        if "excludes" in patch:
            # Validated before anything is mutated, so a bad pattern leaves
            # the pair exactly as it was.
            pair["excludes"] = validate_excludes(patch["excludes"])
        for key in ("localPath", "remotePath", "remoteUid", "enabled"):
            if key in patch:
                pair[key] = patch[key]
        if "enabled" in patch:
            if not patch["enabled"]:
                pair["status"] = "paused"
                if (self.state.activity or {}).get("pairId") == pair_id:
                    self.state.activity = None
            elif pair["status"] == "paused":
                pair["status"] = "idle"
        self._reply_json(invocation, pair, delay_ms=250)
        GLib.timeout_add(300, lambda: (self.emit_status(), False)[1])

    def _do_RemovePair(self, invocation, pair_id: str,
                       delete_local_state: bool) -> None:
        pair = self.state.find_pair(pair_id)
        if pair is None:
            raise ValueError(f"No folder pair with id {pair_id}.")
        self.state.pairs.remove(pair)
        self.state.conflicts = [
            c for c in self.state.conflicts if c["pairId"] != pair_id
        ]
        if (self.state.activity or {}).get("pairId") == pair_id:
            self.state.activity = None
        self._reply_void(invocation, delay_ms=400)
        GLib.timeout_add(450, lambda: (self.emit_status(), False)[1])

    def _do_SyncNow(self, invocation, pair_id: str) -> None:
        targets = (
            self.state.pairs if not pair_id
            else [p for p in self.state.pairs if p["id"] == pair_id]
        )
        # An unknown id is a silent no-op, matching the real daemon: SyncNow
        # is fire-and-forget there and filters targets without complaint.
        for pair in targets:
            if pair["enabled"] and pair["status"] != "error":
                pair["status"] = "scanning"
        self._reply_void(invocation, delay_ms=200)
        self.emit_status()

        def settle() -> bool:
            for pair in targets:
                if pair["status"] == "scanning":
                    pair["status"] = "idle"
                    pair["lastSyncAt"] = now_ms()
            self.emit_status()
            return False

        GLib.timeout_add_seconds(4, settle)

    def _do_SetPaused(self, invocation, paused: bool) -> None:
        self.state.paused = paused
        for pair in self.state.pairs:
            if paused:
                if pair["status"] in ("syncing", "scanning", "idle", "waiting"):
                    pair["status"] = "paused"
            elif pair["enabled"] and pair["status"] == "paused":
                pair["status"] = "idle"
        if paused:
            self.state.activity = None
        self._reply_void(invocation, delay_ms=150)
        self.emit_status()

    # -- remote browsing -------------------------------------------------

    def _do_ListRemoteFolders(self, invocation, parent_uid: str) -> None:
        if parent_uid not in self.state.remote_tree:
            raise ValueError("That folder is no longer available in "
                             "Proton Drive.")
        folders = sorted(
            self.state.remote_tree[parent_uid],
            key=lambda f: (f["sharedWithMe"], f["name"].lower())
        )
        # Deliberately slow: proves the UI stays responsive during the call.
        self._reply_json(invocation, folders, delay_ms=750)

    def _do_CreateRemoteFolder(self, invocation, parent_uid: str,
                               name: str) -> None:
        folder = self.state.create_folder(parent_uid, name)
        self._reply_json(invocation, folder, delay_ms=550)

    # -- status and conflicts --------------------------------------------

    def _do_GetStatus(self, invocation) -> None:
        self._reply_json(invocation, self.state.status(), delay_ms=100)

    def _do_ListConflicts(self, invocation, pair_id: str) -> None:
        # An empty pairId means "every pair", matching the SyncNow convention.
        conflicts = [
            c for c in self.state.conflicts
            if not pair_id or c["pairId"] == pair_id
        ]
        self._reply_json(invocation, conflicts, delay_ms=200)

    def _do_ResolveConflict(self, invocation, conflict_id: str,
                            resolution: str) -> None:
        if resolution not in ("keepLocal", "keepRemote", "dismiss"):
            raise ValueError(f"Unknown resolution “{resolution}”.")
        conflict = next(
            (c for c in self.state.conflicts if c["id"] == conflict_id), None
        )
        if conflict is None:
            raise ValueError("That conflict has already been resolved.")
        self.state.conflicts.remove(conflict)
        pair = self.state.find_pair(conflict["pairId"])
        if pair is not None:
            pair["stats"]["conflicts"] = max(
                0, pair["stats"]["conflicts"] - 1
            )
        self._reply_void(invocation, delay_ms=350)
        GLib.timeout_add(400, lambda: (self.emit_status(), False)[1])

    # Photo fixture calls never read or write local or cloud files.
    def _require_photos(self):
        if not self.state.logged_in: raise ValueError("Sign in to Proton Drive first.")
        if self.args.offline: raise ValueError("Could not connect to Proton Drive. Please try again.")

    def _do_ListPhotos(self, invocation, raw):
        self._require_photos()
        query = json.loads(raw)
        if query.get("cursor") and self.args.photo_page_change_once:
            self.args.photo_page_change_once = False
            self._photos_changed()
        if query.get("albumUid"):
            self._photo_album(query["albumUid"])
            members = self.album_members.get(query["albumUid"], set())
        else:
            members = self.photo_timeline
        photos = [p for p in self.photos if p["uid"] in members]
        if query.get("year"): photos = [p for p in photos if datetime.fromtimestamp(p["captureTime"] / 1000, timezone.utc).strftime("%Y") == query["year"]]
        if query.get("month"): photos = [p for p in photos if datetime.fromtimestamp(p["captureTime"] / 1000, timezone.utc).strftime("%Y-%m") == query["month"]]
        if query.get("kind") == "favourites": photos = [p for p in photos if p["favourite"]]
        if query.get("kind") == "videos": photos = [p for p in photos if p["mediaType"].startswith("video/")]
        if query.get("search"): photos = [p for p in photos if query["search"].lower() in p["name"].lower()]
        cursor = query.get("cursor", f"{self.photo_revision}:0").split(":")
        if int(cursor[0]) != self.photo_revision: raise ValueError("Your photo library changed. Reload to continue browsing.")
        offset, limit = int(cursor[1]), min(100, query.get("limit", 60))
        self._reply_json(invocation, {"photos": photos[offset:offset + limit], "revision": self.photo_revision,
            "nextCursor": f"{self.photo_revision}:{offset + limit}" if offset + limit < len(photos) else None}, delay_ms=300)

    def _do_ListPhotoAlbums(self, invocation):
        self._require_photos()
        self._reply_json(invocation, [self._photo_album_payload(a) for a in self.photo_albums], delay_ms=200)

    def _photo_album(self, uid, editing=False, deleting=False):
        self._require_photos()
        album = next((a for a in self.photo_albums if a["uid"] == uid), None)
        if not album: raise ValueError("This album is no longer available.")
        if deleting and not album["canDelete"]: raise ValueError("Only albums you own can be deleted here.")
        if editing and not album["canWrite"]: raise ValueError("This album is read-only. Editing access is required.")
        return album

    def _photo_album_payload(self, album):
        members = [p for p in self.photos if p["uid"] in self.album_members.get(album["uid"], set())]
        return dict(album, photoCount=len(members), coverPhotoUid=members[0]["uid"] if members else None)

    def _photos_changed(self):
        self.photo_revision += 1
        self.emit("PhotosChanged", {"revision": self.photo_revision})

    def _do_CreatePhotoAlbum(self, invocation, name):
        self._require_photos()
        if not name.strip(): raise ValueError("Enter an album name.")
        album = {"uid": str(uuid.uuid4()), "name": name.strip(), "sharedWithMe": False, "canWrite": True, "canDelete": True}
        self.photo_albums.append(album)
        self.album_members[album["uid"]] = set()
        self._photos_changed()
        self._reply_json(invocation, self._photo_album_payload(album), delay_ms=150)

    def _do_RenamePhotoAlbum(self, invocation, raw):
        data = json.loads(raw)
        album = self._photo_album(data["uid"], editing=True)
        if not data["name"].strip(): raise ValueError("Enter an album name.")
        album["name"] = data["name"].strip()
        self._photos_changed()
        self._reply_json(invocation, self._photo_album_payload(album), delay_ms=150)

    def _do_DeletePhotoAlbum(self, invocation, uid):
        album = self._photo_album(uid, deleting=True)
        if self.args.photo_management_errors and album["name"] == "Cannot delete":
            self._photos_changed()
            raise ValueError("An album-only photo could not be saved. Album kept.")
        self.photo_timeline.update(self.album_members.get(uid, set()))
        self.photo_albums.remove(album)
        self.album_members.pop(uid, None)
        self._photos_changed()
        self._reply_void(invocation)

    def _do_CancelPhotoOperation(self, invocation, uid):
        if uid in self.photo_operations: self.photo_operations[uid]["cancelled"] = True
        self._reply_void(invocation)

    def _do_ManagePhotos(self, invocation, raw):
        self._require_photos()
        data = json.loads(raw)
        action, operation_id = data["action"], data["operationId"]
        uids = list(dict.fromkeys(data["uids"]))
        if not 1 <= len(uids) <= 100 or action not in ("favourite", "add", "remove"): raise ValueError("Choose between 1 and 100 photos and a valid photo action.")
        if operation_id in self.photo_operations: raise ValueError("This photo action is already running.")
        if action != "favourite": self._photo_album(data["albumUid"], editing=True)
        state = {"cancelled": False, "results": []}
        self.photo_operations[operation_id] = state
        def step():
            if not self.state.logged_in: state["cancelled"] = True
            uid = uids[len(state["results"])]
            photo = next((p for p in self.photos if p["uid"] == uid), None)
            error = None
            if state["cancelled"]: error = "Cancelled before this photo was changed."
            elif not photo: error = "This photo is no longer available."
            elif self.args.photo_management_errors and uid == self.args.photo_management_error_uid: error = "Permission denied for this photo."
            elif action == "favourite" and not photo["canFavourite"]: error = "Only photos in your own library can have their favourites changed here."
            elif action == "remove" and uid not in self.album_members[data["albumUid"]]: error = "This photo is no longer in the album."
            if not error:
                if action == "favourite":
                    photo["favourite"] = data["favourite"]
                    if data["favourite"]: self.photo_timeline.add(uid)
                elif action == "add": self.album_members[data["albumUid"]].add(uid)
                else:
                    self.photo_timeline.add(uid)
                    self.album_members[data["albumUid"]].discard(uid)
            state["results"].append({"uid": uid, "ok": error is None, "error": error})
            if len(state["results"]) < len(uids): return True
            self.photo_operations.pop(operation_id, None)
            self._photos_changed()
            self._reply_json(invocation, dict(state, revision=self.photo_revision))
            return False
        GLib.timeout_add(self.args.photo_management_delay, step)

    def _do_GetPhoto(self, invocation, uid):
        self._require_photos()
        photo = next((p for p in self.photos if p["uid"] == uid), None)
        if not photo: raise ValueError("This photo is no longer available.")
        self._reply_json(invocation, photo)

    def _do_GetPhotoThumbnails(self, invocation, raw):
        self._require_photos()
        request = json.loads(raw)
        self._reply_json(invocation, [{"uid": uid, "data": mock_preview(sum(uid.encode()) % 20), "error": None} for uid in request["uids"][:12]], delay_ms=100)

    def _start_photo_job(self, invocation, files, destination, upload=False):
        self._require_photos()
        job = {"id": str(uuid.uuid4()), "destination": destination, "createdAt": now_ms(), "status": "queued", "files": files}
        (self.uploads if upload else self.downloads).insert(0, job)
        self.emit("PhotoUploadsChanged" if upload else "PhotoDownloadsChanged", self.uploads if upload else self.downloads)
        self._reply_json(invocation, job, delay_ms=150)

    def _do_StartPhotoDownload(self, invocation, raw):
        data = json.loads(raw)
        files = []
        for uid in data["uids"]:
            photo = next((p for p in self.photos if p["uid"] == uid), None)
            if not photo: raise ValueError("This photo is no longer available.")
            for asset in [photo] + ([{"uid": "photo-related", "name": "IMG_0001.mov", "size": 1500000}] if photo["relatedUids"] else []):
                files.append({"uid": asset["uid"], "name": asset["name"], "size": asset["size"], "bytesDone": 0, "status": "queued", "path": None, "error": None})
        self._start_photo_job(invocation, files, data["destination"])

    def _do_TrashPhotos(self, invocation, raw):
        self._require_photos()
        uids = json.loads(raw)["uids"]
        results = []
        for uid in dict.fromkeys(uids):
            photo = next((p for p in self.photos if p["uid"] == uid), None)
            if not photo: results.append({"uid": uid, "ok": False, "error": "Photo unavailable"}); continue
            self.photos.remove(photo)
            self.photo_timeline.discard(uid)
            results.extend({"uid": item, "ok": True, "error": None} for item in [uid] + photo["relatedUids"])
        self.photo_revision += 1; self.emit("PhotosChanged", {"revision": self.photo_revision})
        self._reply_json(invocation, results, delay_ms=150)

    def _do_StartVideoPreview(self, invocation, uid):
        self._require_photos()
        photo = next((p for p in self.photos if p["uid"] == uid), None)
        if not photo or not photo["mediaType"].startswith("video/"): raise ValueError("Choose a video to play.")
        if self.video_server is None:
            sessions = self.video_sessions
            data = (Path(__file__).parent / "fixtures/video.webm").read_bytes()
            class VideoHandler(BaseHTTPRequestHandler):
                def log_message(self, *_): pass
                def do_HEAD(self): self.do_GET()
                def do_GET(self):
                    if self.path not in sessions.values(): self.send_error(404); return
                    start, end = 0, len(data) - 1
                    partial = self.headers.get("Range")
                    if partial:
                        try:
                            bounds = partial.removeprefix("bytes=").split("-")
                            start = int(bounds[0]) if bounds[0] else max(0, len(data) - int(bounds[1]))
                            end = min(end, int(bounds[1])) if bounds[0] and bounds[1] else end
                            if start < 0 or start >= len(data) or end < start: raise ValueError()
                        except ValueError: self.send_error(416); return
                    self.send_response(206 if partial else 200)
                    self.send_header("Content-Type", "video/webm")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(end - start + 1))
                    if partial: self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                    self.end_headers()
                    if self.command != "HEAD":
                        try: self.wfile.write(data[start:end + 1])
                        except (BrokenPipeError, ConnectionResetError): pass
            self.video_server = ThreadingHTTPServer(("127.0.0.1", 0), VideoHandler)
            self.video_server.daemon_threads = True
            threading.Thread(target=self.video_server.serve_forever, daemon=True).start()
        preview_id = str(uuid.uuid4())
        self.video_sessions[preview_id] = f"/video/{uuid.uuid4().hex}"
        self._reply_json(invocation, {"id": preview_id, "uid": uid, "status": "ready", "uri": f"http://127.0.0.1:{self.video_server.server_port}{self.video_sessions[preview_id]}", "size": (Path(__file__).parent / "fixtures/video.webm").stat().st_size, "error": None})

    def _do_ReleaseVideoPreview(self, invocation, preview_id):
        self.video_sessions.pop(preview_id, None)
        self._reply_void(invocation)

    def _do_StartPhotoUpload(self, invocation, raw):
        data = json.loads(raw)
        if not 1 <= len(data["files"]) <= 20: raise ValueError("Choose between 1 and 20 images to upload.")
        files = [{"uid": "", "name": os.path.basename(item["path"]), "path": item["path"], "size": 3000000, "bytesDone": 0, "status": "queued", "error": None} for item in data["files"]]
        self._start_photo_job(invocation, files, "Proton Drive Photos", True)

    def _do_ListPhotoDownloads(self, invocation): self._reply_json(invocation, self.downloads)
    def _do_ListPhotoUploads(self, invocation): self._reply_json(invocation, self.uploads)
    def _do_ControlPhotoDownload(self, invocation, uid, action): self._control_photo(invocation, self.downloads, uid, action)
    def _do_ControlPhotoUpload(self, invocation, uid, action): self._control_photo(invocation, self.uploads, uid, action)

    def _control_photo(self, invocation, jobs, uid, action):
        job = next(j for j in jobs if j["id"] == uid)
        job["status"] = {"pause": "paused", "resume": "queued", "cancel": "cancelled", "retry": "queued"}[action]
        if action in ("cancel", "retry"):
            for file in job["files"]:
                if file["status"] != "completed": file.update(status="cancelled" if action == "cancel" else "queued", bytesDone=0)
        self.emit("PhotoUploadsChanged" if jobs is self.uploads else "PhotoDownloadsChanged", jobs)
        self._reply_void(invocation)

    def _tick_photos(self):
        for jobs, uploading in ((self.downloads, False), (self.uploads, True)):
            verb = "uploading" if uploading else "downloading"
            job = next((j for j in jobs if j["status"] in ("queued", verb)), None)
            if not job: continue
            job["status"] = verb
            file = next((f for f in job["files"] if f["status"] != "completed"), None)
            if file:
                file["status"] = verb
                file["bytesDone"] = min(file["size"], file["bytesDone"] + 700000)
                if file["bytesDone"] == file["size"]:
                    file["status"] = "completed"
                    if uploading:
                        photo = mock_photo(len(self.photos))
                        photo.update(uid=f"uploaded-{uuid.uuid4()}", name=file["name"], captureTime=now_ms(), mediaType="image/jpeg")
                        file["uid"] = photo["uid"]; self.photos.insert(0, photo)
                        self.photo_timeline.add(photo["uid"])
                        self.photo_revision += 1; self.emit("PhotosChanged", {"revision": self.photo_revision})
                    else: file["path"] = os.path.join(job["destination"], file["name"])
            if all(f["status"] == "completed" for f in job["files"]): job["status"] = "completed"
            self.emit("PhotoUploadsChanged" if uploading else "PhotoDownloadsChanged", jobs)

    def _do_ListHistory(self, invocation, raw_filter: str) -> None:
        try:
            query = json.loads(raw_filter) if raw_filter else {}
        except ValueError:
            raise ValueError("The activity filter was not valid JSON.")
        if not isinstance(query, dict):
            query = {}

        pair_id = query.get("pairId") or ""
        actions = query.get("actions") or []
        outcome = query.get("outcome") or ""
        search = (query.get("search") or "").lower()
        before_id = query.get("beforeId")
        limit = max(1, min(int(query.get("limit") or 200), 1000))

        entries = [
            e for e in self.state.history
            if (not pair_id or e["pairId"] == pair_id)
            and (not actions or e["action"] in actions)
            and (not outcome or e["outcome"] == outcome)
            and (not search or search in e["path"].lower())
            and (before_id is None or e["id"] < before_id)
        ]
        entries.sort(key=lambda e: e["id"], reverse=True)
        self._reply_json(invocation, entries[:limit], delay_ms=180)

    def _do_ClearHistory(self, invocation, pair_id: str) -> None:
        if pair_id:
            self.state.history = [
                e for e in self.state.history if e["pairId"] != pair_id
            ]
        else:
            self.state.history = []
        self._reply_void(invocation, delay_ms=200)

    def _do_GetVersion(self, invocation) -> None:
        invocation.return_value(GLib.Variant("(s)", [VERSION]))

    def _do_Quit(self, invocation) -> None:
        self._reply_void(invocation)
        log("Quit requested — exiting")
        GLib.timeout_add(200, lambda: (self.loop.quit(), False)[1])


def log(message: str) -> None:
    print(f"[mock-daemon] {message}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Mock Halyard sync daemon")
    parser.add_argument("--logged-in", action="store_true",
                        help="start already signed in")
    parser.add_argument("--login-delay", type=int, default=4,
                        help="seconds before a login attempt completes")
    parser.add_argument("--login-fails", action="store_true",
                        help="make login attempts fail")
    parser.add_argument("--offline", action="store_true",
                        help="report the daemon as offline")
    parser.add_argument("--no-activity", action="store_true",
                        help="do not animate a transfer")
    parser.add_argument("--quiet", action="store_true",
                        help="do not emit periodic Notify signals")
    parser.add_argument("--no-photos", action="store_true", help="start with an empty photo gallery")
    parser.add_argument("--photo-management-fixture", action="store_true", help="include shared albums and album-only photos")
    parser.add_argument("--photo-management-errors", action="store_true", help="simulate per-photo and safe album-deletion failures")
    parser.add_argument("--photo-count", type=int, default=96, help="number of generated photo fixtures")
    parser.add_argument("--photo-management-delay", type=int, default=100, help="milliseconds per mock management result")
    parser.add_argument("--photo-management-error-uid", default="photo-2", help="UID rejected when management errors are enabled")
    parser.add_argument("--photo-page-change-once", action="store_true", help="invalidate the first continuation page like a delayed SDK event")
    parser.add_argument("--no-pairs", action="store_true",
                        help="start with no folder pairs (empty state)")
    parser.add_argument("--bus-name", default=DEFAULT_BUS_NAME,
                        help=f"bus name to own (default: {DEFAULT_BUS_NAME})")
    parser.add_argument("--allow-production-name", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.bus_name == PRODUCTION_BUS_NAME and not args.allow_production_name:
        log(f"refusing to own {PRODUCTION_BUS_NAME}: that is the real "
            "daemon's name, and a real daemon is connected to a live "
            "Proton Drive account.")
        log(f"use the default ({DEFAULT_BUS_NAME}) and point the UI at it "
            "with HALYARD_BUS_NAME.")
        return 2

    return MockDaemon(args).run()


if __name__ == "__main__":
    sys.exit(main())
