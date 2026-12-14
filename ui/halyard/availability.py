"""Manage offline preferences through the desktop mount."""

import json
import os
import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

RULES = ("automatic", "offline", "online")
STATES = {
    "offline": "Available offline",
    "online": "Online only",
    "pending": "Waiting for download",
    "linked": "Synced to a folder on this computer",
}


def _access(root, path, identity=None, value=None):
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
        if value is not None:
            os.setxattr(handle, "user.halyard.rule", value.encode())
            return
        return current, json.loads(os.getxattr(handle, "user.halyard.status"))
    finally:
        os.close(fd)


class Availability:
    def __init__(self, row):
        self.row = row
        self.mount = row.process

    def choose(self, kind):
        if kind == "drive":
            self.inspect(self.row.path)
            return
        folder = kind == "folder"
        dialog = Gtk.FileDialog(
            title="Choose a folder in Halyard Drive" if folder else "Choose a file in Halyard Drive",
            initial_folder=Gio.File.new_for_path(str(self.row.path)), modal=True)

        def chosen(source, result):
            try:
                item = source.select_folder_finish(result) if folder else source.open_finish(result)
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.row.toast(error.message)
                return
            name = item.get_path() if item else None
            if not name or not Path(name).is_relative_to(self.row.path):
                self.row.toast("Select a file or folder in Halyard Drive.")
                return
            self.inspect(Path(name))

        select = dialog.select_folder if folder else dialog.open
        select(self.row.get_root(), None, chosen)

    def _run(self, action, callback):
        # FUSE operations can wait for a transfer. Never block the GTK thread.
        def finish(result, error):
            if self.mount is self.row.process and self.row.open.get_visible():
                if error:
                    self.row.toast(error)
                else:
                    callback(result)

        def run():
            try:
                result = action()
            except ValueError as error:
                GLib.idle_add(finish, None, str(error))
            except OSError:
                GLib.idle_add(finish, None, "Could not access this item. Close open files and try again.")
            else:
                GLib.idle_add(finish, result, None)

        if self.mount is self.row.process and self.row.open.get_visible():
            threading.Thread(target=run, daemon=True).start()

    def inspect(self, path):
        self._run(lambda: _access(self.row.path, path),
                  lambda result: self._show(path, *result))

    def _show(self, path, identity, status):
        root = path == self.row.path
        state = STATES.get(status["availability"], "Unknown")
        if root:
            hint = "Automatic leaves unpaired files online. Synced folders keep their own settings."
        else:
            hint = "Automatic uses the parent folder’s setting."
            if status["linked"]:
                hint += " At the top of a synced folder, it keeps files offline."
        body = f"{path.name}\n{state}\n\n{hint} Items with their own settings keep them."
        dialog = Adw.AlertDialog(heading="Offline availability", body=body)
        choices = Gtk.StringList.new(["Automatic", "Always available offline", "Online only"])
        setting = Adw.ComboRow(title="Setting", model=choices, selected=RULES.index(status["rule"]))
        group = Adw.PreferencesGroup()
        group.add(setting)
        dialog.set_extra_child(group)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("apply", "Apply")
        dialog.set_response_appearance("apply", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("cancel")

        def apply(_dialog, response):
            rule = RULES[setting.get_selected()]
            if response != "apply" or rule == status["rule"]:
                return

            def save(value):
                self._run(lambda: _access(self.row.path, path, identity, value),
                          lambda _: self.row.toast("Offline setting saved."))

            if rule == "offline" or not status["linked"]:
                save(rule)
                return
            warning = Adw.AlertDialog(
                heading="Change the synced folder?",
                body=(f"This setting can remove local copies of {path.name} from your "
                      "synced folder after upload. The files stay in Proton Drive."))
            warning.add_response("cancel", "Cancel")
            warning.add_response("confirm", "Change setting")
            warning.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE)
            warning.set_close_response("cancel")
            warning.connect("response", lambda _, answer:
                            save(f"confirmed-{rule}") if answer == "confirm" else None)
            warning.present(self.row.get_root())

        dialog.connect("response", apply)
        dialog.present(self.row.get_root())
