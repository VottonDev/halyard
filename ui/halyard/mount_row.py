"""Connect My Files in the desktop session and explain connection failures."""

import sys
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk


class MountBanner:
    def __init__(self, toast):
        self.banner = Adw.Banner(title="", revealed=False, use_markup=False)
        self.toast = toast
        self.path = Path.home() / "Halyard Drive"
        self.process = None
        self.open = Gtk.Button(icon_name="folder-open-symbolic", visible=False,
                               tooltip_text="Open Halyard Drive in Files")
        self.open.connect("clicked", self.open_files)
        self.banner.connect("button-clicked", self._respond)
        self._after_disconnect = None
        self._signed_in = False
        self._restart = False
        self._manual = False
        self._disconnecting = False
        self._dismissed = False
        self._failure = None

    def signed_in(self):
        self._signed_in = True
        if not self.process:
            self._start()
        elif self.process.get_stdin_pipe().is_closed():
            self._restart = True

    def window_hidden(self):
        self._dismissed = True
        self.banner.set_revealed(False)

    def window_shown(self):
        retry = self._dismissed and self._signed_in and not self.process
        self._dismissed = False
        if retry:
            self._start()

    def open_files(self, *_):
        if self.open.get_visible():
            launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(str(self.path)))
            launcher.launch(self.banner.get_root(), None, self._opened)

    def _opened(self, launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error as error:
            self.toast(error.message)

    def _respond(self, *_):
        if self.open.get_visible():
            self.open_files()
            self.banner.set_revealed(False)
        elif not self.process:
            self._start(manual=True)

    def _offer_retry(self):
        if not self._signed_in or self._dismissed:
            return
        self.banner.set_title(self._failure or "Halyard Drive is disconnected. Your synced folders still work.")
        self.banner.set_button_label("Try Again" if self._failure else "Connect")
        self.banner.set_revealed(True)

    def _start(self, manual=False):
        self._manual = manual
        self._failure = None
        self._disconnecting = False
        self.banner.set_revealed(False)
        try:
            self.process = Gio.Subprocess.new(
                [sys.executable, "-m", "halyard.mount"],
                Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE)
        except GLib.Error as error:
            self._failure = error.message
            self._offer_retry()
            return
        stream = Gio.DataInputStream.new(self.process.get_stdout_pipe())
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._message, self.process)

    def _disconnected(self, ok):
        callback, self._after_disconnect = self._after_disconnect, None
        if callback:
            callback(ok)

    def disconnect_drive(self, done=None):
        if self.open.get_visible() and not self._disconnecting:
            self._after_disconnect = done
            self._disconnecting = True
            try:
                self.process.get_stdin_pipe().write(b"U", None)
            except GLib.Error as error:
                self._disconnecting = False
                self.toast(error.message)
                self._disconnected(False)
        elif done:
            done(False)

    def _message(self, stream, result, process):
        try:
            line, _ = stream.read_line_finish_utf8(result)
        except GLib.Error as error:
            self._failure = error.message
            line = None
        if line is None:
            # Drain the error message before displaying the retry banner.
            process.wait_async(None, self._finished)
            return
        if line == "BUSY":
            self._disconnecting = False
            self._disconnected(False)
            self.toast("Close all files in Halyard Drive before you disconnect it.")
        elif line == "READY":
            if self._signed_in and not process.get_stdin_pipe().is_closed():
                self.open.set_visible(True)
                if self._manual and not self._dismissed:
                    self.banner.set_title("Halyard Drive is ready.")
                    self.banner.set_button_label("Open in Files")
                    self.banner.set_revealed(True)
        elif self.open.get_visible():
            self.toast(line)
        else:
            self._failure = line
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._message, process)

    def stop(self):
        self._signed_in = self._restart = False
        self.open.set_visible(False)
        self.banner.set_revealed(False)
        if self.process:
            self.process.get_stdin_pipe().close(None)

    def _finished(self, process, result):
        process.wait_finish(result)
        self.process = None
        self.open.set_visible(False)
        if self._restart:
            self._restart = False
            self.signed_in()
        else:
            self._offer_retry()
        self._disconnected(process.get_successful())
