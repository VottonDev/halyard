"""Keep the FUSE process in the desktop's mount namespace."""

import sys
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk


class MountRow(Adw.ActionRow):
    def __init__(self, toast):
        super().__init__(title="Halyard Drive", subtitle="Browse and edit My Files on demand")
        self.add_prefix(Gtk.Image(icon_name="drive-harddisk-symbolic"))
        self.toast = toast
        self.process = None
        self.path = Path.home() / "Halyard Drive"
        self.open = Gtk.Button(label="Open", valign=Gtk.Align.CENTER, visible=False)
        self.open.connect("clicked", self._open)
        self.add_suffix(self.open)
        self.toggle = Gtk.Button(label="Mount", valign=Gtk.Align.CENTER)
        self.toggle.connect("clicked", self._toggle)
        self.add_suffix(self.toggle)

    def _open(self, *_):
        launcher = Gtk.FileLauncher.new(Gio.File.new_for_path(str(self.path)))
        launcher.launch(self.get_root(), None, self._opened)

    def _opened(self, launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error as error:
            self.toast(error.message)

    def _toggle(self, *_):
        if self.process:
            self.toggle.set_sensitive(False)
            try:
                self.process.get_stdin_pipe().write(b"U", None)
            except GLib.Error as error:
                self.toast(error.message)
            return
        try:
            self.process = Gio.Subprocess.new(
                [sys.executable, "-m", "halyard.mount"],
                Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE)
        except GLib.Error as error:
            self.toast(error.message)
            return
        self.toggle.set_sensitive(False)
        self.set_subtitle("Mounting…")
        stream = Gio.DataInputStream.new(self.process.get_stdout_pipe())
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._message)
        self.process.wait_async(None, self._finished)

    def _message(self, stream, result):
        line, _ = stream.read_line_finish_utf8(result)
        if line is None:
            return
        if line == "BUSY":
            self.toast("Close all files in Halyard Drive before you unmount it.")
            self.toggle.set_sensitive(True)
        elif line == "READY" and self.process and not self.process.get_stdin_pipe().is_closed():
            self.open.set_visible(True)
            self.toggle.set_label("Unmount")
            self.toggle.set_sensitive(True)
            self.set_subtitle("~/Halyard Drive · Changes are saved to Drive")
        elif line != "READY":
            self.toast(line)
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._message)

    def stop(self):
        if self.process:
            self.toggle.set_sensitive(False)
            self.open.set_visible(False)
            self.set_subtitle("Unmounting…")
            self.process.get_stdin_pipe().close(None)

    def _finished(self, process, result):
        process.wait_finish(result)
        self.process = None
        self.open.set_visible(False)
        self.toggle.set_label("Mount")
        self.toggle.set_sensitive(True)
        self.set_subtitle("Browse and edit My Files on demand")
