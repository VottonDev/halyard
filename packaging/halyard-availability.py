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
        menu = Nautilus.MenuItem(
            name="Halyard::availability", label="Offline Availability…",
            tip="Choose which files Halyard keeps on this computer")
        menu.connect("activate", self._activate, name)
        return [menu]

    def _activate(self, _item, name):
        # No filesystem requests on the file manager's main thread.
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        actions = Gio.DBusActionGroup.get(
            connection, "io.github.votton.Halyard", "/io/github/votton/Halyard")
        actions.activate_action("availability", GLib.Variant("s", name))
