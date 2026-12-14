"""Keep the FUSE process in the desktop's mount namespace."""

import sys
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .availability import Availability


class MountRow(Adw.ActionRow):
    def __init__(self, toast, settings=None):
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
        self._restart = False
        self._auto = None
        actions = Gio.SimpleActionGroup()
        self.insert_action_group("mount", actions)
        self._choose = Gio.SimpleAction.new("choose", GLib.VariantType.new("s"))
        self._choose.connect("activate", lambda _, kind: Availability(self).choose(kind.get_string()))
        self._choose.set_enabled(False)
        actions.add_action(self._choose)
        menu = Gio.Menu()
        offline = Gio.Menu()
        offline.append("Entire Drive…", "mount.choose::drive")
        offline.append("Choose a Folder…", "mount.choose::folder")
        offline.append("Choose a File…", "mount.choose::file")
        menu.append_section("Offline availability", offline)
        # The installed schema can be older than a development checkout.
        key = "mount-at-startup"
        if settings and (not isinstance(settings, Gio.Settings) or settings.props.settings_schema.has_key(key)):
            self._auto = Gio.SimpleAction.new_stateful(
                "auto", None, GLib.Variant("b", settings.get_boolean(key)))

            def change(action, value):
                settings.set_boolean(key, value.get_boolean())
                action.set_state(value)

            self._auto.connect("change-state", change)
            actions.add_action(self._auto)
            menu.append("Mount when Halyard starts", "mount.auto")
        self.add_suffix(Gtk.MenuButton(
            icon_name="view-more-symbolic", menu_model=menu,
            tooltip_text="Offline availability and mount settings", valign=Gtk.Align.CENTER))

    def signed_in(self):
        if self._auto and self._auto.get_state().get_boolean():
            if not self.process:
                self._toggle()
            elif self.process.get_stdin_pipe().is_closed():
                # The previous service stopped and immediately reconnected.
                self._restart = True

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
            self._choose.set_enabled(True)
            self.toggle.set_label("Unmount")
            self.toggle.set_sensitive(True)
            self.set_subtitle("~/Halyard Drive · Choose what to keep offline")
        elif line != "READY":
            self.toast(line)
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._message)

    def stop(self):
        self._restart = False
        self._choose.set_enabled(False)
        if self.process:
            self.toggle.set_sensitive(False)
            self.open.set_visible(False)
            self.set_subtitle("Unmounting…")
            self.process.get_stdin_pipe().close(None)

    def _finished(self, process, result):
        process.wait_finish(result)
        self.process = None
        self._choose.set_enabled(False)
        self.open.set_visible(False)
        self.toggle.set_label("Mount")
        self.toggle.set_sensitive(True)
        self.set_subtitle("Browse and edit My Files on demand")
        if self._restart:
            self._restart = False
            self.signed_in()
