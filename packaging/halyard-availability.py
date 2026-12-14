"""Nautilus 4 menu for the Halyard mount. Halyard handles confirmation."""

from pathlib import Path

from gi.repository import Gio, GLib, GObject, Nautilus


class HalyardAvailability(GObject.GObject, Nautilus.MenuProvider):
    def get_file_items(self, files):
        if len(files) != 1:
            return []
        return self._menu(files[0])

    def get_background_items(self, folder):
        return self._menu(folder)

    def _menu(self, item):
        name = item.get_location().get_path()
        if not name or not Path(name).is_relative_to(Path.home() / "Halyard Drive"):
            return []
        result = []
        for action, label, tip in (
            ("keep-offline", "Always Keep on This Device", "Download and keep a local copy"),
            ("free-space", "Free Up Space", "Keep this in Proton Drive and download it when needed"),
            ("availability", "Offline Settings…", "Check offline access or use the folder setting"),
        ):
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
