"""Nautilus 4 menu for the Halyard mount. Halyard handles confirmation."""

import json
import os
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi
from gi.repository import Gio, GLib, GObject, Nautilus

try:
    gi.require_version("CloudProviders", "0.3")
    from gi.repository import CloudProviders as Cloud
except (ImportError, ValueError):
    Cloud = None

try:
    from gi.repository.GioUnix import mount_entry_at
except ImportError:  # GLib before 2.84
    from gi.repository.Gio import unix_mount_at as mount_entry_at


ROOT = Path.home() / "Halyard Drive"
BADGES = {"online": "online", "offline": "offline", "linked": "offline", "pending": "pending"}


def drive_path(item):
    path = item.get_location().get_path()
    if path and Path(path).is_relative_to(ROOT) and ".." not in Path(path).parts:
        return path


def read_status(path, refresh=False):
    try:
        attribute = "user.halyard.status" if refresh else "user.halyard.badge"
        return json.loads(os.getxattr(path, attribute, follow_symlinks=False))
    except (OSError, ValueError):
        return None


class Sidebar:
    """Hide the generic volume in Files only while its cloud row is ready."""

    def __init__(self):
        self.hidden = None
        self.handlers = []
        self.volumes = Gio.VolumeMonitor.get()
        self.collector = Cloud.Collector.dup_singleton()
        self.volumes.connect("mount-added", self._sync)
        self.volumes.connect("mount-removed", self._sync)
        self.collector.connect("providers-changed", self._watch)
        self._watch()

    def _watch(self, *_):
        for obj, handler in self.handlers:
            obj.disconnect(handler)
        self.handlers.clear()
        for provider in self.collector.get_providers():
            self.handlers.append((provider, provider.connect("accounts-changed", self._watch)))
            for account in provider.get_accounts():
                for field in ("status", "name", "icon", "path"):
                    handler = account.connect("notify::" + field, self._sync)
                    self.handlers.append((account, handler))
        self._sync()

    def _sync(self, *_):
        ready = any(account.get_path() == str(ROOT) and account.get_name() == "Halyard"
                    and account.get_icon() and account.get_status() != Cloud.AccountStatus.INVALID
                    for provider in self.collector.get_providers()
                    for account in provider.get_accounts())
        mount = next((m for m in self.volumes.get_mounts()
                      if m.get_root().get_path() == str(ROOT) and m.get_name() == "Halyard Drive"),
                     None) if ready else None
        if mount == self.hidden:
            return
        previous, self.hidden = self.hidden, mount
        if previous:
            previous.unshadow()
            self.volumes.emit("mount-changed", previous)
        if mount:
            # GMount shadowing is local to this process. It neither unmounts
            # the drive nor affects file access or other applications.
            mount.shadow()
            self.volumes.emit("mount-changed", mount)


class HalyardAvailability(GObject.GObject, Nautilus.InfoProvider, Nautilus.MenuProvider):
    def __init__(self):
        super().__init__()
        self._sidebar = Sidebar() if Cloud else None
        self._workers = ThreadPoolExecutor(max_workers=2)
        self._states = OrderedDict()
        self._tasks = {}
        self._pending_revision = self._settings_revision = 0
        app = "io.github.votton.Halyard"
        Gio.bus_get_sync(Gio.BusType.SESSION, None).signal_subscribe(
            app, app, "RefreshBadges", "/io/github/votton/Halyard", None,
            Gio.DBusSignalFlags.NONE, self._refresh)

    def _refresh(self, _bus, _sender, _object, _interface, _signal, params):
        pending_only, = params.unpack()
        if pending_only:
            self._pending_revision += 1
        else:
            self._settings_revision += 1
        for path, state in list(self._states.items()):
            if pending_only and isinstance(state, dict) and state["availability"] != "pending":
                continue
            item = Nautilus.FileInfo.lookup(Gio.File.new_for_path(path))
            if item:
                # A completed download can be newer than the folder listing.
                state["refresh"] = True
                item.invalidate_extension_info()
            else:
                self._states.pop(path, None)

    def update_file_info_full(self, provider, handle, closure, item):
        path = drive_path(item)
        if path:
            # Return immediately. FUSE can be busy saving an open document.
            refresh = self._states.get(path, {}).get("refresh", False)
            self._queue(item, path, refresh)
        return Nautilus.OperationResult.COMPLETE

    def _queue(self, item, path, refresh):
        pending, settings = self._pending_revision, self._settings_revision
        task = self._workers.submit(read_status, path, refresh)
        old = self._tasks.pop(path, None)
        if old:
            old.cancel()
        self._tasks[path] = task
        task.add_done_callback(lambda future: GLib.idle_add(
            self._decorate, item, path, future, pending, settings))

    def cancel_update(self, provider, handle):
        pass

    def _decorate(self, item, path, future, pending, settings):
        if self._tasks.get(path) is not future:
            return
        del self._tasks[path]
        self._states.pop(path, None)
        if drive_path(item) != path:
            return
        state = future.result()
        availability = state.get("availability") if isinstance(state, dict) else None
        # A refresh signal can arrive before the first badge reaches _states.
        if settings != self._settings_revision or (
                availability == "pending" and pending != self._pending_revision):
            self._queue(item, path, True)
            return
        if isinstance(availability, str) and availability in BADGES:
            self._states[path] = state
            if len(self._states) > 8192:
                self._states.popitem(last=False)
            item.add_emblem("emblem-halyard-" + BADGES[availability])

    def get_file_items(self, files):
        if len(files) != 1:
            return []
        return self._menu(files[0])

    def get_background_items(self, folder):
        return self._menu(folder)

    def _menu(self, item):
        name = drive_path(item)
        if not name:
            return []
        # Consult the local mount table without a blocking FUSE stat call.
        mount, _ = mount_entry_at(str(ROOT))
        if not mount or mount.get_device_path() != "Halyard Drive":
            return []
        state = self._states.get(name, {})
        rule = state.get("rule")
        result = []
        for action, label, tip in (
            ("share", "Share with Halyard…", "Manage links and invitations"),
            ("keep-offline", "Always Keep on This Device", "Download and keep a local copy"),
            ("free-space", "Free Up Space", "Keep this in Proton Drive and download it when needed"),
            ("availability", "Offline Settings…", "Check offline access or use the folder setting"),
        ):
            if action == "share" and Path(name) == ROOT:
                continue
            if (rule == "offline" and action == "keep-offline" or
                    state.get("availability") == "online" and action == "free-space"):
                continue
            menu = Nautilus.MenuItem(name=f"Halyard::{action}", label=label, tip=tip)
            menu.connect("activate", self._activate, action, name)
            result.append(menu)
        return result

    def _activate(self, _item, action, name):
        # File operations and confirmation belong to Halyard.
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        connection.call(
            "io.github.votton.Halyard", "/io/github/votton/Halyard",
            "org.gtk.Actions", "Activate",
            GLib.Variant("(sava{sv})", (action, [GLib.Variant("s", name)], {})),
            None, Gio.DBusCallFlags.NO_AUTO_START, 5000, None, None)
