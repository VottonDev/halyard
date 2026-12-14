"""Interactive release checks and consent for an update."""

import os
from pathlib import Path
from threading import Thread

from gi.repository import Adw, Gio, GLib, Gtk

from . import __version__, updater
from .update_check import UPDATE_URL, fetch_newer_version


class Updates:
    def __init__(self, window):
        self.window = window
        self.banner = Adw.Banner(revealed=False, button_label="Update…", use_markup=False)
        self.banner.connect("button-clicked", self.prompt)
        self.version = None
        self.busy = self.installing = False

    def offer(self, version):
        self.version = version
        if not self.busy:
            self.banner.set_title(f"Halyard {version} is available")
            self.banner.set_button_label("Update…")
            self.banner.set_revealed(True)

    def _finish(self, message=None):
        self.busy = self.installing = False
        self.window.set_sensitive(True)
        self.banner.set_revealed(False)
        if self.version:
            self.offer(self.version)
        if message:
            self.window.toast(message)

    def _run(self, title, work, done, failure):
        self.busy = True
        self.banner.set_title(title)
        self.banner.set_button_label(None)
        self.banner.set_revealed(True)

        def run():
            try:
                result = work()
            except Exception:
                GLib.idle_add(failure)
            else:
                GLib.idle_add(done, result)

        Thread(target=run, daemon=True).start()

    def check(self, *_):
        if self.busy:
            return

        def checked(version):
            self.version = version
            self._finish(None if version else "Halyard is up to date.")
            if version:
                self.prompt()

        self._run("Checking for updates…", lambda: fetch_newer_version(__version__, quiet=False),
                  checked, lambda: self._finish("Could not check for updates. Try again later."))

    def prompt(self, *_):
        if self.busy or not self.version:
            return
        version = self.version
        kind = updater.installation()
        if kind == "source":
            self._notes(version)
            return
        local = kind == "user"
        dialog = Adw.AlertDialog(
            heading=f"Update to Halyard {version}?",
            body=("Save your work and close files in Halyard Drive. Halyard will restart and reconnect."
                  if local else "Halyard will save the package in Downloads. Use your package manager to install it."))
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("notes", "Release Notes")
        dialog.add_response("update", "Update and Restart" if local else "Download Package")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)

        def respond(_, choice):
            if choice == "notes":
                self._notes(version)
            elif choice == "update" and not self.busy:
                folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
                folder = Path(folder) if folder else Path.home() / "Downloads"
                self._run(f"Downloading Halyard {version}…",
                          lambda: updater.prepare(version, kind, folder), self._ready,
                          lambda: self._finish("Could not download or verify the update. Try again."))

        dialog.connect("response", respond)
        dialog.present(self.window)

    def _notes(self, version):
        Gtk.UriLauncher.new(f"{UPDATE_URL}/tag/v{version}").launch(self.window, None, None)

    def _ready(self, result):
        temp, path = result
        if not temp:
            self._finish(f"Package saved in {path.parent}")
            launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(str(path)))

            def opened(source, result):
                try:
                    source.launch_finish(result)
                except GLib.Error:
                    source.open_containing_folder(self.window, None, None)

            launcher.launch(self.window, None, opened)
            return

        window = self.window
        mount = window._mount
        connected = mount.open.get_visible()
        self.installing = True
        window.set_sensitive(False)

        def failed(message="Could not restart Halyard. Check the sync service and try again."):
            temp.cleanup()
            self._finish(message)
            if connected and window.account_logged_in and not mount.process:
                mount.signed_in()

        def restart(_):
            temp.cleanup()
            try:
                os.execv(updater.LAUNCHER, [str(updater.LAUNCHER)])
            except OSError:
                failed("Update installed. Reopen Halyard to finish.")

        def transferring():
            status = window._status
            return (window._transfer_bar.get_revealed() or status.activity
                    or status.storage_status in ("syncing", "setup", "scanning")
                    or any(p.is_busy for p in status.pairs))

        def disconnected(ok):
            if transferring():
                failed("Wait for sync to finish and try again.")
                return
            if not ok or mount.process:
                failed("Close files in Halyard Drive and try again.")
                return
            self._run("Restarting Halyard…", lambda: updater.activate(path), restart, failed)

        if transferring():
            failed("Wait for sync to finish and try again.")
        elif mount.process:
            mount.disconnect_drive(disconnected)
        else:
            disconnected(True)
