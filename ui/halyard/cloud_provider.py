"""Publish the connected drive to GNOME Files over the session bus."""

import gi
from gi.repository import Gio, GLib

from . import APP_ID

try:
    gi.require_version("CloudProviders", "0.3")
    from gi.repository import CloudProviders as Cloud
except (ImportError, ValueError):
    Cloud = None


class DriveSidebar:
    def __init__(self, application):
        self.provider = self.account = None
        self.syncing = False
        if Cloud and application and application.get_application_id() == APP_ID:
            self.provider = Cloud.ProviderExporter.new(
                application.get_dbus_connection(), APP_ID, "/io/github/votton/Halyard/Cloud")
            self.provider.set_name("Halyard")

    def connect_drive(self, window):
        if not self.provider or self.account:
            return
        self.account = Cloud.AccountExporter.new(self.provider, "Drive")
        self.account.set_name("Halyard")
        self.account.set_icon(Gio.ThemedIcon.new(APP_ID))
        self.account.set_path(str(window._mount.path))
        group = Gio.SimpleActionGroup()
        menu = Gio.Menu()
        for name, label in (("offline-files", "Choose Offline Files…"), ("show", "Open Halyard")):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", self._activate, window)
            group.add_action(action)
            menu.append(label, "cloudprovider." + name)
        self.account.set_action_group(group)
        self.account.set_menu_model(menu)

    @staticmethod
    def _activate(action, _parameter, window):
        window.present()
        if action.get_name() == "offline-files":
            window.activate_action("win.offline-files", None)

    def disconnect_drive(self):
        if self.account:
            self.provider.remove_account(self.account)
            self.account = None

    def update(self, status, summary):
        busy = bool(status.activity or any(p.is_busy for p in status.pairs)
                    or status.storage_status in ("setup", "scanning", "syncing"))
        if self.syncing and not busy:
            refresh_badges(pending_only=True)
        self.syncing = busy
        if not self.account:
            return
        if status.storage_error or status.total_conflicts or any(p.error for p in status.pairs):
            state = Cloud.AccountStatus.ERROR
        elif busy:
            state = Cloud.AccountStatus.SYNCING
        else:
            state = Cloud.AccountStatus.IDLE
        self.account.set_status_details(summary)
        self.account.set_status(state)


def refresh_badges(pending_only=False):
    app = Gio.Application.get_default()
    if app and app.get_application_id() == APP_ID:
        app.get_dbus_connection().emit_signal(
            None, "/io/github/votton/Halyard", APP_ID, "RefreshBadges",
            GLib.Variant("(b)", (pending_only,)))
