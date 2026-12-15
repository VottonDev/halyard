"""Manage offline preferences through the desktop mount."""

import json
import os
import threading
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

ACTIONS = {
    "offline": "Always Keep on This Device",
    "online": "Free Up Space",
    "automatic": "Use Folder Setting",
}
STATES = {
    "offline": "Available offline",
    "online": "Online only",
    "pending": "Waiting for download",
    "linked": "Available offline · Synced folder",
}


def _access(root, path, identity=None, value=None, *, display=False, share=False):
    # O_PATH does not open the file for reading, which would download it.
    # Keep the inode fixed if the file moves or the mount disappears.
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        handle = f"/proc/self/fd/{fd}"
        stats = os.fstat(fd)
        current = stats.st_dev, stats.st_ino
        if (not root.is_mount() or stats.st_dev != root.stat().st_dev
                or Path(os.readlink(handle)) != path or not path.is_relative_to(root)
                or (identity and identity != current)):
            raise ValueError("Select the file or folder again in Halyard Drive.")
        if share:
            if root == path:
                raise ValueError("Choose a file or folder inside Halyard Drive.")
            target = json.loads(os.getxattr(handle, "user.halyard.share"))
            if not target.get("token") or target.get("name") != path.name:
                raise ValueError("Reconnect Halyard Drive and select the item again.")
            return dict(target, relative=str(path.relative_to(root)))
        if value is not None:
            os.setxattr(handle, "user.halyard.rule", value.encode())
            return
        attribute = "user.halyard.badge" if display else "user.halyard.status"
        return current, json.loads(os.getxattr(handle, attribute))
    finally:
        os.close(fd)


class Availability:
    def __init__(self, row, browser=None):
        self.row = row
        self.mount = row.process
        self.browser = browser

    def _run(self, action, callback, failed=None):
        # FUSE operations can wait for a transfer. Never block the GTK thread.
        def finish(result, error):
            if self.browser and self.browser.closed:
                return
            if self.mount is not self.row.process or not self.row.open.get_visible():
                if self.browser:
                    self.browser.close()
                return
            if error:
                (failed or self.row.toast)(error)
            else:
                callback(result)

        def run():
            try:
                result = action()
            except ValueError as error:
                GLib.idle_add(finish, None, str(error))
            except OSError:
                GLib.idle_add(finish, None, "Close any open files and try again.")
            else:
                GLib.idle_add(finish, result, None)

        if self.mount is self.row.process and self.row.open.get_visible():
            threading.Thread(target=run, daemon=True).start()

    def share(self, path, ready):
        def read():
            try:
                return _access(self.row.path, path, share=True)
            except OSError as error:
                raise ValueError("Wait for the item to sync, then select it again.") from error
        self._run(read, ready)

    def inspect(self, path, rule=None, expected=None):
        def ready(result):
            identity, status = result
            if rule in ACTIONS:
                self.change(path, identity, status, rule)
            else:
                self._show(path, identity, status)

        self._run(lambda: _access(self.row.path, path, expected), ready)

    def _show(self, path, identity, status):
        root = path == self.row.path
        title = "Entire drive" if root else path.name
        hint = ("Synced folders keep their own settings." if root else
                "Files with their own settings keep them.")
        dialog = Adw.AlertDialog(
            heading=title, body=f"{STATES[status['availability']]}\n{hint}")
        dialog.add_response("cancel", "Cancel")
        dialog.set_close_response("cancel")
        for rule, label in ACTIONS.items():
            if rule != status["rule"]:
                if rule == "automatic" and root:
                    label = "Use Default Setting"
                dialog.add_response(rule, label)
        dialog.connect("response", lambda _, choice:
                       self.change(path, identity, status, choice) if choice in ACTIONS else None)
        dialog.present(self.browser or self.row.banner.get_root())

    def change(self, path, identity, status, rule):
        def saved(_):
            from .cloud_provider import refresh_badges
            refresh_badges()
            text = {"offline": "Halyard will keep this on your device.",
                    "online": "Halyard will free up space after sync.",
                    "automatic": "Halyard will use the default for this location."}[rule]
            if self.browser:
                self.browser.overlay.add_toast(Adw.Toast(title=text))
                self.browser.load(self.browser.path)
            else:
                self.row.toast(text)

        def save(value):
            self._run(lambda: _access(self.row.path, path, identity, value), saved)

        if rule == status["rule"]:
            self.row.toast("This setting already applies.")
            return
        root = path == self.row.path
        if not root and (rule == "offline" or not status["linked"]):
            save(rule)
            return
        if root and rule == "offline":
            heading = "Keep all files on this device?"
            body = ("Halyard will download your drive. Make sure you have enough disk space. "
                    "Synced folders and individual exceptions keep their settings.")
        else:
            heading = "Free up space on this device?" if rule == "online" else "Use the default setting?"
            body = (f"Halyard can remove local copies of “{path.name}” after sync. "
                    "Your files stay in Proton Drive. Individual exceptions keep their settings.")
            if root and not status["linked"]:
                body += " Synced folders stay on this computer."
        warning = Adw.AlertDialog(heading=heading, body=body)
        warning.add_response("cancel", "Cancel")
        warning.add_response("confirm", "Continue" if rule == "automatic" else ACTIONS[rule])
        warning.set_response_appearance("confirm", Adw.ResponseAppearance.SUGGESTED
                                        if rule == "offline" else Adw.ResponseAppearance.DESTRUCTIVE)
        warning.set_close_response("cancel")
        value = f"confirmed-{rule}" if status["linked"] and rule != "offline" else rule
        warning.connect("response", lambda _, answer: save(value) if answer == "confirm" else None)
        warning.present(self.browser or self.row.banner.get_root())


class OfflineFiles(Adw.Dialog):
    """Read only the current folder. Never open file contents to show status."""

    PAGE_SIZE = 50

    def __init__(self, row):
        super().__init__(title="Offline Files", content_width=570, content_height=590)
        self.access = Availability(row, self)
        self.root = self.path = row.path
        self._buttons = []
        self._compact = False
        small = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 440sp"))
        small.connect("apply", lambda *_: self._adapt(True))
        small.connect("unapply", lambda *_: self._adapt(False))
        self.add_breakpoint(small)
        self.generation = 0
        self.closed = False
        self.overlay = Adw.ToastOverlay()
        self.set_child(self.overlay)
        view = Adw.ToolbarView()
        self.overlay.set_child(view)
        header = Adw.HeaderBar()
        self.back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Back")
        self.back.connect("clicked", lambda *_: self.load(self.path.parent))
        header.pack_start(self.back)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh")
        refresh.connect("clicked", lambda *_: self.load(self.path))
        header.pack_end(refresh)
        view.add_top_bar(header)
        self.content = view
        self.connect("closed", self._closed)
        self.load(self.root)

    def _adapt(self, compact):
        self._compact = compact
        for button, label, icon in self._buttons:
            if compact:
                button.set_icon_name(icon)
            else:
                button.set_label(label)

    def _closed(self, *_):
        self.closed = True
        self.generation += 1

    def load(self, path):
        if not path.is_relative_to(self.root):
            return
        self.generation += 1
        generation = self.generation
        self._buttons.clear()
        self.path = path
        self.back.set_visible(path != self.root)
        self.content.set_content(Adw.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                                          width_request=32, height_request=32))

        def read():
            current = _access(self.root, path)
            with os.scandir(path) as entries:
                files = sorted(((entry.is_dir(follow_symlinks=False), entry.name) for entry in entries),
                               key=lambda item: (not item[0], item[1].casefold()))
            return current, files

        def ready(result):
            if generation != self.generation:
                return
            current, files = result
            page = Adw.PreferencesPage()
            group = Adw.PreferencesGroup(
                description="Choose which files you can open without an internet connection.")
            group.add(self._row(path, True, current, current_folder=True))
            page.add(group)
            children = Adw.PreferencesGroup(title="Contents" if files else "This folder is empty")
            page.add(children)
            self.content.set_content(page)
            if files:
                self._batch(generation, children, files)

        def failed(message):
            if generation == self.generation:
                self.content.set_content(Adw.StatusPage(title="Could not open this folder",
                                                     description=message, icon_name="dialog-warning-symbolic"))

        self.access._run(read, ready, failed)

    def _batch(self, generation, group, files):
        folder = self.path
        more = Adw.ActionRow(title="Loading…")
        group.add(more)

        def read():
            results = []
            for directory, name in files[:self.PAGE_SIZE]:
                if self.generation != generation:
                    break
                child = folder / name
                try:
                    results.append((child, directory, _access(self.root, child, display=True)))
                except (OSError, ValueError):
                    results.append((child, directory, None))
            return results

        def ready(items):
            if generation != self.generation:
                return
            group.remove(more)
            for item in items:
                group.add(self._row(*item))
            if len(files) > self.PAGE_SIZE:
                button = Gtk.Button(label="Show more", css_classes=["flat"])
                def next_page(*_):
                    group.remove(button)
                    self._batch(generation, group, files[self.PAGE_SIZE:])
                button.connect("clicked", next_page)
                group.add(button)

        self.access._run(read, ready)

    def _row(self, path, directory, result, current_folder=False):
        title = "Entire drive" if path == self.root else path.name
        item = Adw.ActionRow(title=title, title_lines=1, use_markup=False)
        if not result:
            item.set_subtitle("Refresh to check availability")
            return item
        identity, status = result
        state = status["availability"]
        label = STATES[state]
        if path == self.root and not status["linked"]:
            label = "Online by default" if state == "online" else label
        item.set_subtitle(label)
        item.set_tooltip_text(title)
        icon = Gtk.Image(icon_name="folder-symbolic" if directory else "text-x-generic-symbolic")
        item.add_prefix(icon)
        if state in ("linked", "offline"):
            item.add_prefix(Gtk.Image(icon_name="object-select-symbolic", css_classes=["success"]))
        else:
            item.add_prefix(Gtk.Image(icon_name="weather-overcast-symbolic" if state == "online"
                                      else "content-loading-symbolic", css_classes=["dim-label"]))
        rule = "offline" if state == "online" else "online"
        label = "Keep Offline" if rule == "offline" else "Free Up Space"
        symbol = "folder-download-symbolic" if rule == "offline" else "weather-overcast-symbolic"
        action = Gtk.Button(valign=Gtk.Align.CENTER, tooltip_text=f"{label} — {title}")
        self._buttons.append((action, label, symbol))
        if self._compact:
            action.set_icon_name(symbol)
        else:
            action.set_label(label)
        action.connect("clicked", lambda *_: self.access.inspect(path, rule, identity))
        item.add_suffix(action)
        if directory and not current_folder:
            item.add_suffix(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
            item.connect("activated", lambda *_: self.load(path))
        else:
            item.connect("activated", lambda *_: self.access.inspect(path))
        item.set_activatable(True)
        if status["rule"] != "automatic":
            reset = Gtk.Button(icon_name="edit-undo-symbolic", css_classes=["flat"],
                               valign=Gtk.Align.CENTER, tooltip_text="Use the default for this location")
            reset.connect("clicked", lambda *_: self.access.inspect(path, "automatic", identity))
            item.add_suffix(reset)
        return item
