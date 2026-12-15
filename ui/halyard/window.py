"""The main application window."""

from __future__ import annotations

import os
from pathlib import Path

from gi.repository import Adw, GLib, Gio, Gtk, Pango

from . import __version__
from . import daemon_control
from .cloud_provider import DriveSidebar
from .conflicts_view import ConflictsPage
from .dbus_client import DaemonClient
from .history_view import HistoryPage
from .trash_view import TrashPage
from .login_view import LoginView
from .models import STATUS_ERROR, STATUS_SETUP, Pair, Status
from .pair_dialog import PairDialog
from .pairs_view import PairsView
from .mount_row import MountBanner
from .photos_view import PhotosView, PhotoPreviewPage
from .photo_transfers_view import PhotoTransfersView
from .preferences import PreferencesDialog
from .update_ui import Updates
from .util import format_size, tilde_path


class HalyardWindow(Adw.ApplicationWindow):
    def __init__(self, application, client: DaemonClient, settings) -> None:
        super().__init__(application=application, title="Halyard")
        self._client = client
        self._settings = settings
        self._status = Status()
        self._account_logged_in: bool | None = None
        self._conflicts_page: ConflictsPage | None = None
        self._history_page: HistoryPage | None = None
        self._trash_page: TrashPage | None = None
        self._preview_page = None
        self._last_account_state = None
        self._storage_request = 0
        self._share_request = None
        self._sharing = None
        self._last_conflict_count = -1
        self._closing = False
        self._tray_available = False

        self.set_default_size(
            settings.get_int("window-width"),
            settings.get_int("window-height"),
        )
        if settings.get_boolean("window-maximized"):
            self.maximize()

        self._toasts = Adw.ToastOverlay()
        self.set_content(self._toasts)

        self._nav = Adw.NavigationView()
        self._toasts.set_child(self._nav)
        self._nav.connect("popped", self._on_page_popped)
        self._nav.add(self._build_main_page())

        self._install_actions()

        self._client_handlers = [
            client.connect("availability-changed", self._on_availability),
            client.connect("status-changed", self._on_status_changed),
            client.connect("login-state-changed", self._on_login_state),
        ]
        self.connect("destroy", self._on_destroy)

        self.connect("close-request", self._on_close_request)
        self._render()
        if client.available:
            self._refresh_everything()

    def _on_destroy(self, *_):
        self._storage_request += 1
        self._close_sharing()
        self._mount.stop()
        if self._trash_page: self._trash_page.dispose()
        if self._preview_page: self._preview_page.reset()
        self._photos_view.dispose()
        self._transfers_view.dispose()
        for handler in self._client_handlers: self._client.disconnect(handler)

    def show_update(self, version: str) -> None:
        self._updates.offer(version)

    # -- construction ----------------------------------------------------

    def _build_main_page(self) -> Adw.NavigationPage:
        page = Adw.NavigationPage(title="Halyard", tag="main")
        toolbar = Adw.ToolbarView()

        header = Adw.HeaderBar()
        self._window_title = Adw.WindowTitle(title="Halyard", subtitle="")
        header.set_title_widget(self._window_title)

        self._pause_button = Gtk.ToggleButton(
            icon_name="media-playback-pause-symbolic",
            tooltip_text="Pause syncing",
        )
        self._pause_handler = self._pause_button.connect(
            "toggled", self._on_pause_toggled
        )
        header.pack_start(self._pause_button)

        self._sidebar = DriveSidebar(self.get_application())
        self._mount = MountBanner(self.toast)
        header.pack_start(self._mount.open)
        self.connect("hide", lambda *_: self._mount.window_hidden())
        self.connect("show", lambda *_: self._mount.window_shown())
        menu = Gio.Menu()
        self._drive_menu = Gio.Menu()
        menu.append_section(None, self._drive_menu)
        self._mount.open.connect("notify::visible", self._drive_actions)

        sync_section = Gio.Menu()
        sync_section.append("Sync all now", "win.sync-all")
        sync_section.append("Conflicts", "win.conflicts")
        sync_section.append("Trash", "win.trash")
        menu.append_section(None, sync_section)

        app_section = Gio.Menu()
        app_section.append("Preferences", "win.preferences")
        app_section.append("Check for Updates…", "win.check-updates")
        app_section.append("About Halyard", "win.about")
        menu.append_section(None, app_section)

        self._menu_button = Gtk.MenuButton(
            icon_name="open-menu-symbolic",
            menu_model=menu,
            tooltip_text="Main menu",
            primary=True,
        )
        header.pack_end(self._menu_button)

        self._conflicts_button = Gtk.Button(
            icon_name="dialog-warning-symbolic",
            tooltip_text="Files need your attention",
            visible=False,
        )
        self._conflicts_button.add_css_class("warning")
        self._conflicts_button.connect("clicked",
                                       lambda *_: self._show_conflicts())
        header.pack_end(self._conflicts_button)

        toolbar.add_top_bar(header)
        self._updates = Updates(self)
        toolbar.add_top_bar(self._updates.banner)

        self._stack = Gtk.Stack(hhomogeneous=False,
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            vexpand=True,
        )

        self._disconnected_page = self._build_disconnected()
        self._stack.add_named(self._disconnected_page, "disconnected")

        self._stack.add_named(self._build_loading(), "loading")

        self._login_view = LoginView(self._client, self)
        self._stack.add_named(self._login_view, "login")

        self._pairs_view = PairsView()
        self._pairs_view.refresh_quota.connect("clicked", self._refresh_storage)
        self._pairs_view.prepend(self._mount.banner)
        self._pairs_view.connect("add-requested",
                                 lambda *_: self._open_pair_dialog())
        self._pairs_view.connect("edit-requested", self._on_edit_pair)
        self._pairs_view.connect("conflicts-requested",
                                 lambda *_: self._show_conflicts())
        self._pairs_view.connect("sync-requested", self._on_sync_pair)
        self._pairs_view.connect(
            "history-requested",
            lambda _view, pair_id: self._show_history(pair_id),
        )
        self._pairs_view.connect("remove-requested", self._on_remove_pair)
        self._pairs_view.connect("enabled-toggled", self._on_toggle_pair)
        self._views = Adw.ViewStack(vexpand=True, hhomogeneous=False)
        self._views.add_titled_with_icon(self._pairs_view, "folders", "Folders", "folder-symbolic")
        self._photos_view = PhotosView(self._client, self, self._settings)
        self._views.add_titled_with_icon(self._photos_view, "photos", "Photos", "image-x-generic-symbolic")
        self._activity = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._activity_stack = Adw.ViewStack(vexpand=True)
        self._history_page = HistoryPage(self._client, self, embedded=True)
        self._activity_stack.add_titled(self._history_page, "sync", "Folder sync")
        self._transfers_view = PhotoTransfersView(self._client, self)
        self._activity_stack.add_titled(self._transfers_view, "photos", "Photo transfers")
        self._activity.append(Adw.ViewSwitcher(stack=self._activity_stack, halign=Gtk.Align.CENTER))
        self._activity.append(self._activity_stack)
        self._views.add_titled_with_icon(self._activity, "activity", "Activity", "document-open-recent-symbolic")
        self._views.set_visible_child_name("folders")
        self._views.connect("notify::visible-child-name", self._on_main_tab)
        self._activity_stack.connect("notify::visible-child-name", self._on_activity_tab)
        self._switcher = Adw.ViewSwitcher(stack=self._views, policy=Adw.ViewSwitcherPolicy.WIDE)
        self._switcher_bar = Adw.ViewSwitcherBar(stack=self._views)
        toolbar.add_bottom_bar(self._switcher_bar)
        self._transfer_bar = Gtk.ActionBar(revealed=False)
        self._transfer_label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self._transfer_bar.pack_start(self._transfer_label)
        activity_button = Gtk.Button(label="View activity")
        activity_button.connect("clicked", lambda *_: self._show_photo_transfers())
        self._transfer_bar.pack_end(activity_button)
        toolbar.add_bottom_bar(self._transfer_bar)
        self._stack.add_named(self._views, "pairs")

        self._stack.set_visible_child_name("disconnected")
        toolbar.set_content(self._stack)
        adaptive = Adw.BreakpointBin(child=toolbar)
        adaptive.set_size_request(360, 320)
        self._narrow = False
        breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 650sp"))
        breakpoint.connect("apply", lambda *_: self._set_narrow(True))
        breakpoint.connect("unapply", lambda *_: self._set_narrow(False))
        adaptive.add_breakpoint(breakpoint)
        self._header = header
        page.set_child(adaptive)
        return page

    def _build_loading(self) -> Gtk.Widget:
        """Shown while the account state is still unknown.

        Without this the window would briefly show the sign-in screen on every
        start, before GetAccount has had a chance to answer.
        """
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
            spacing=18,
        )
        spinner = Adw.Spinner()
        spinner.set_size_request(48, 48)
        box.append(spinner)
        label = Gtk.Label(label="Connecting to the sync service…")
        label.add_css_class("dim-label")
        box.append(label)
        return box

    def _build_disconnected(self) -> Gtk.Widget:
        self._disconnected_status = Adw.StatusPage(
            icon_name="network-offline-symbolic",
            title="Sync service not running",
        )
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
        )

        self._start_button = Gtk.Button(halign=Gtk.Align.CENTER)
        self._start_button.add_css_class("pill")
        self._start_button.add_css_class("suggested-action")
        self._start_button.connect("clicked", self._on_start_daemon)
        box.append(self._start_button)

        retry = Gtk.Button(label="Try again", halign=Gtk.Align.CENTER)
        retry.add_css_class("pill")
        retry.add_css_class("flat")
        retry.connect("clicked", lambda *_: self._refresh_everything())
        box.append(retry)

        # Users are right to be wary of anything that wants a password. Say
        # up front that this one does not, rather than leaving them guessing.
        note = Gtk.Label(
            label="No administrator access is required. The service runs as you.",
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        box.append(note)

        self._disconnected_status.set_child(box)
        self._update_disconnected_page()
        return self._disconnected_status

    def _update_disconnected_page(self) -> None:
        """Offers whichever action actually applies to this machine."""
        if daemon_control.service_files_installed() or daemon_control.unit_installed():
            self._start_button.set_label("Start sync service")
            self._disconnected_status.set_description(
                "Halyard’s background service does the syncing. It is not "
                "running at the moment."
            )
        elif daemon_control.find_bundle() is not None:
            self._start_button.set_label("Set up background service")
            self._disconnected_status.set_description(
                "The background service has not been set up yet. Halyard can "
                "do that now. It only writes to your own configuration and "
                "will start automatically whenever you need it."
            )
        else:
            self._start_button.set_label("Start sync service")
            self._start_button.set_sensitive(False)
            self._disconnected_status.set_description(
                "The background service has not been built yet. Build it with:\n"
                "cd daemon && bun install && node scripts/build.mjs"
            )

    def _on_start_daemon(self, button: Gtk.Button) -> None:
        button.set_sensitive(False)
        spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True)
        button.set_child(spinner)

        needs_setup = not (
            daemon_control.service_files_installed() or daemon_control.unit_installed()
        )

        def finished(ok: bool, message: str) -> None:
            button.set_child(None)
            button.set_sensitive(True)
            self._update_disconnected_page()
            if ok:
                self.toast("Sync service started")
                # The bus-name watcher will notice, but do not make the user
                # wait for it.
                GLib.timeout_add(700, lambda: (self._refresh_everything(), False)[1])
            else:
                self.toast(message or "Could not start the sync service")

        def after_setup(ok: bool, message: str) -> None:
            if not ok:
                finished(False, message)
                return
            daemon_control.start(finished)

        if needs_setup:
            daemon_control.install_service_files(after_setup)
        else:
            daemon_control.start(finished)

    def _drive_actions(self, *_):
        self._drive_menu.remove_all()
        if self._mount.open.get_visible():
            self._sidebar.connect_drive(self)
            self._sidebar.update(self._status, self._summary("pairs", self._status))
            self._drive_menu.append("Open in Files", "win.open-drive")
            self._drive_menu.append("Share File…", "win.share-file")
            self._drive_menu.append("Share Folder…", "win.share-folder")
            self._drive_menu.append("Choose Offline Files…", "win.offline-files")
            self._drive_menu.append("Disconnect Halyard Drive", "win.disconnect-drive")
        else:
            self._sidebar.disconnect_drive()
            self._close_sharing()

    def _show_offline_files(self, *_):
        from .availability import OfflineFiles

        if self._mount.open.get_visible():
            OfflineFiles(self._mount).present(self)

    def _install_actions(self) -> None:
        for name, handler, accel in (
            ("open-drive", self._mount.open_files, None),
            ("share-file", lambda *_: self._choose_share(folder=False), None),
            ("share-folder", lambda *_: self._choose_share(folder=True), None),
            ("offline-files", self._show_offline_files, None),
            ("disconnect-drive", lambda *_: self._mount.disconnect_drive(), None),
            ("sync-all", self._on_sync_all, None),
            ("activity", lambda *_: self._show_history(), "<Primary>h"),
            ("conflicts", lambda *_: self._show_conflicts(), None),
            ("trash", lambda *_: self._show_trash(), None),
            ("preferences", lambda *_: self._show_preferences(),
             "<Primary>comma"),
            ("check-updates", self._updates.check, None),
            ("about", lambda *_: self._show_about(), None),
            ("add-pair", lambda *_: self._open_pair_dialog(), "<Primary>n"),
            ("refresh", self._manual_refresh, "F5"),
        ):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", handler)
            self.add_action(action)
            if accel:
                app = self.get_application()
                if app is not None:
                    app.set_accels_for_action(f"win.{name}", [accel])

    # -- toast helper ----------------------------------------------------

    def toast(self, message: str) -> None:
        self._toasts.add_toast(Adw.Toast(title=message, timeout=5))

    # -- daemon plumbing -------------------------------------------------

    def _on_availability(self, _client, available: bool) -> None:
        if available:
            self._refresh_everything()
        else:
            self._account_logged_in = None
            self._status = Status()
        self._render()

    def _refresh_storage(self, *_):
        if not self._account_logged_in or not self._client.available:
            return
        self._storage_request += 1
        request = self._storage_request
        self._pairs_view.show_storage(message="Checking storage…", loading=True)

        def finished(storage=None):
            if request == self._storage_request:
                self._pairs_view.show_storage(storage, "Storage usage unavailable")

        self._client.get_storage(finished, lambda _: finished())

    def _manual_refresh(self, *_):
        self._refresh_everything()
        self._refresh_storage()

    def _refresh_everything(self) -> None:
        if not self._client.available:
            self._render()
            return

        def on_status(status: Status) -> None:
            self._status = status
            # Status already says whether we are signed in; asking GetAccount
            # as well doubled the round-trips and renders for the same answer.
            self._account_logged_in = status.logged_in
            self._render()

        def on_status_err(message: str) -> None:
            self.toast(message)

        self._client.get_status(on_status, on_status_err)

    def _on_status_changed(self, _client, status: Status) -> None:
        self._status = status
        self._account_logged_in = status.logged_in
        self._render()

    def _on_login_state(self, _client, state) -> None:
        self._login_view.on_login_state(state)
        if state.state == "success":
            self.toast("Signed in to Proton Drive")
            self._refresh_everything()
        # A failure is already shown persistently in the login view's banner,
        # so raising a toast here would duplicate the error.

    # -- rendering -------------------------------------------------------

    def _render(self) -> None:
        available = self._client.available

        if not available:
            view = "disconnected"
            self._update_disconnected_page()
        elif self._account_logged_in is None:
            # Account state is not known yet.
            view = "loading"
        elif not self._account_logged_in:
            view = "login"
        else:
            view = "pairs"

        if self._stack.get_visible_child_name() != view:
            self._stack.set_visible_child_name(view)
            if view == "login":
                self._login_view.reset()

        show_controls = view == "pairs"
        self._pause_button.set_visible(show_controls)
        self._update_navigation(show_controls)
        if self._last_account_state != self._account_logged_in:
            self._last_account_state = self._account_logged_in
            if not self._account_logged_in:
                self._storage_request += 1
                self._pairs_view.show_storage()
                self._close_sharing()
                self._mount.stop()
                if self._trash_page: self._trash_page.reset()
                self._photos_view.reset()
                self._transfers_view.reset()
                self.present_home()
            else:
                if not self._updates.installing:
                    self._mount.signed_in()
                self._refresh_storage()
                self._transfers_view.activate()

        status = self._status
        conflicts = status.total_conflicts
        self._conflicts_button.set_visible(show_controls and not self._narrow and conflicts > 0)
        if conflicts:
            noun = "file needs" if conflicts == 1 else "files need"
            self._conflicts_button.set_tooltip_text(
                f"{conflicts} {noun} your attention"
            )

        self._pause_button.handler_block(self._pause_handler)
        self._pause_button.set_active(status.paused)
        self._pause_button.handler_unblock(self._pause_handler)
        self._pause_button.set_icon_name(
            "media-playback-start-symbolic" if status.paused
            else "media-playback-pause-symbolic"
        )
        self._pause_button.set_tooltip_text(
            "Resume syncing" if status.paused else "Pause syncing"
        )

        summary = self._summary(view, status)
        self._window_title.set_subtitle(summary)
        self._sidebar.update(status, summary)

        if view == "pairs":
            self._pairs_view.render(status)
            self._pairs_view.storage.set_revealed(bool(status.storage_error))
            self._pairs_view.storage.set_title(status.storage_error or "")

        if conflicts != self._last_conflict_count:
            self._last_conflict_count = conflicts
            # Only refresh the list the user is actually looking at; opening
            # the page reloads it anyway, so a hidden one can stay stale
            # rather than costing a round-trip per status change mid-sync.
            if (
                self._conflicts_page is not None
                and self._nav.get_visible_page() is self._conflicts_page
            ):
                self._conflicts_page.set_pairs(list(status.pairs))
                self._conflicts_page.reload()

    def _summary(self, view: str, status: Status) -> str:
        if view == "disconnected":
            return "Sync service unavailable"
        if view == "loading":
            return "Connecting…"
        if view == "login":
            return "Not signed in"
        if status.paused:
            return "Syncing paused"
        if not status.online:
            return "Waiting for Proton Drive"

        activity = status.activity
        if activity is not None and activity.bytes_total:
            verb = "Uploading" if activity.is_upload else "Downloading"
            name = os.path.basename(activity.path) or activity.path
            return (f"{verb} {name} · {int(activity.fraction * 100)}% of "
                    f"{format_size(activity.bytes_total)}")

        if status.storage_error:
            return "Offline files need attention"
        if status.storage_status == STATUS_SETUP:
            return "Preparing offline files"
        errored = [p for p in status.pairs if p.status == STATUS_ERROR]
        if errored:
            phrase = ("1 folder needs" if len(errored) == 1
                      else f"{len(errored)} folders need")
            return f"{phrase} attention"

        pending = status.total_pending
        if pending:
            noun = "file" if pending == 1 else "files"
            return f"{pending} {noun} left to sync"

        if not status.pairs:
            return "Offline files up to date" if status.storage_status else "No folders synced"
        return "All folders up to date"

    # -- pair actions ----------------------------------------------------

    def _find_pair(self, pair_id: str) -> Pair | None:
        return next((p for p in self._status.pairs if p.id == pair_id), None)

    def _open_pair_dialog(self, pair: Pair | None = None) -> None:
        if not self._client.available:
            self.toast("The sync service is not running.")
            return
        dialog = PairDialog(self._client, self, list(self._status.pairs), pair)
        dialog.connect(
            "saved",
            lambda *_: (
                self.toast("Sync settings saved" if pair
                           else "Folder added"),
                self._refresh_everything(),
            ),
        )
        dialog.present(self)

    def _on_edit_pair(self, _view, pair_id: str) -> None:
        pair = self._find_pair(pair_id)
        if pair is not None:
            self._open_pair_dialog(pair)

    def _on_sync_pair(self, _view, pair_id: str) -> None:
        pair = self._find_pair(pair_id)
        name = os.path.basename(pair.local_path) if pair else "folder"
        self._client.sync_now(
            pair_id,
            lambda _r: self.toast(f"Syncing {name}"),
            lambda message: self.toast(message),
        )

    def _on_sync_all(self, *_args) -> None:
        self._client.sync_now(
            "",
            lambda _r: self.toast("Syncing all folders"),
            lambda message: self.toast(message),
        )

    def _on_toggle_pair(self, _view, pair_id: str, enabled: bool) -> None:
        self._client.set_pair_enabled(
            pair_id, enabled,
            lambda _p: self._render(),
            lambda message: (self.toast(message), self._render()),
        )

    def _on_remove_pair(self, _view, pair_id: str) -> None:
        pair = self._find_pair(pair_id)
        if pair is None:
            return
        name = os.path.basename(pair.local_path) or pair.local_path

        dialog = Adw.AlertDialog(
            heading=f"Stop syncing “{name}”",
            body=(f"{tilde_path(pair.local_path)} and {pair.remote_path} will "
                  "stop syncing with each other.\n\nYour files are not "
                  "deleted. Both folders are left exactly as they are now."),
        )
        check = Gtk.CheckButton(
            label="Also delete saved sync state and activity",
        )
        check.set_tooltip_text(
            "Adding these folders again will start a fresh sync. "
            "Your files stay in place."
        )
        dialog.set_extra_child(check)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Stop syncing")
        dialog.set_response_appearance(
            "remove", Adw.ResponseAppearance.DESTRUCTIVE
        )
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response: str) -> None:
            if response != "remove":
                return
            self._client.remove_pair(
                pair_id, check.get_active(),
                lambda _r: (self.toast(f"Stopped syncing {name}"),
                            self._refresh_everything()),
                lambda message: self.toast(message),
            )

        dialog.connect("response", on_response)
        dialog.present(self)

    def _on_pause_toggled(self, button) -> None:
        paused = button.get_active()

        def on_err(message: str) -> None:
            self.toast(message)
            self._render()

        self._client.set_paused(
            paused,
            lambda _r: self.toast(
                "Syncing paused" if paused else "Syncing resumed"
            ),
            on_err,
        )

    # -- navigation ------------------------------------------------------

    def _show_trash(self) -> None:
        if not self.account_logged_in:
            self.toast("Sign in to open Trash.")
            return
        if self._trash_page is None:
            self._trash_page = TrashPage(self._client, self)
            self._nav.add(self._trash_page)
        if self._nav.get_visible_page() is not self._trash_page:
            self._nav.push(self._trash_page)
        self._trash_page.activate()

    def _show_conflicts(self) -> None:
        if not self._client.available:
            self.toast("The sync service is not running.")
            return
        if self._conflicts_page is None:
            self._conflicts_page = ConflictsPage(self._client, self)
            self._nav.add(self._conflicts_page)
        self._conflicts_page.set_pairs(list(self._status.pairs))
        if self._nav.get_visible_page() is not self._conflicts_page:
            self._nav.push(self._conflicts_page)
        self._conflicts_page.reload()

    def _show_history(self, pair_id: str = "") -> None:
        """Open the activity log, optionally narrowed to one folder."""
        if not self._client.available:
            self.toast("The sync service is not running.")
            return
        self._nav.pop_to_tag("main")
        self._views.set_visible_child_name("activity")
        self._activity_stack.set_visible_child_name("sync")
        self._history_page.set_pairs(list(self._status.pairs))
        self._history_page.select_pair(pair_id)
        self._history_page.reload()

    @property
    def account_logged_in(self):
        return bool(self._account_logged_in and self._client.available)

    @property
    def folder_pairs(self):
        return self._status.pairs

    def present_home(self):
        self._nav.pop_to_tag("main")
        self._views.set_visible_child_name("folders")

    def _set_narrow(self, narrow):
        self._narrow = narrow
        self._pairs_view.set_narrow(narrow)
        self._update_navigation(self.account_logged_in)

    def _update_navigation(self, signed_in):
        self._header.set_title_widget(self._switcher if signed_in and not self._narrow else self._window_title)
        self._switcher_bar.set_reveal(signed_in and self._narrow)
        folders = signed_in and self._views.get_visible_child_name() == "folders"
        self._pause_button.set_visible(folders)
        self._conflicts_button.set_visible(signed_in and not self._narrow and self._status.total_conflicts > 0)

    def _on_main_tab(self, *_):
        self._update_navigation(self.account_logged_in)
        name = self._views.get_visible_child_name()
        if name == "photos": self._photos_view.activate()
        else:
            self._photos_view.deactivate()
            if name == "activity": self._on_activity_tab()

    def _on_activity_tab(self, *_):
        if not self.account_logged_in or self._views.get_visible_child_name() != "activity": return
        if self._activity_stack.get_visible_child_name() == "photos": self._transfers_view.activate()
        else:
            self._history_page.set_pairs(list(self._status.pairs))
            self._history_page.reload()

    def _show_photo_transfers(self):
        self._nav.pop_to_tag("main")
        self._activity_stack.set_visible_child_name("photos")
        self._views.set_visible_child_name("activity")

    def update_photo_transfer_status(self, jobs):
        active = [j for j in jobs if j.active]
        self._transfer_bar.set_revealed(bool(active) and self.account_logged_in)
        paused = all(j.status == "paused" for j in active)
        self._transfer_label.set_text(f"{len(active)} photo transfers {'paused' if paused else 'in progress'}")

    def open_photo(self, photo, photos):
        self.close_photo()
        self._preview_page = PhotoPreviewPage(self._client, self, photo, photos, self._photos_view)
        self._nav.push(self._preview_page)

    def close_photo(self):
        if self._preview_page and self._nav.get_visible_page() is self._preview_page:
            self._nav.pop()

    def _on_page_popped(self, _nav, page):
        if page is self._trash_page:
            page.deactivate()
        if page is self._preview_page:
            page.reset()
            self._preview_page = None

    def trash_photos(self, photos):
        self._photos_view.trash_items(photos)

    def favourite_photos(self, photos, favourite):
        self._photos_view.set_favourites(photos, favourite)

    def add_photos_to_album(self, photos):
        self._photos_view.add_to_album(photos)

    def download_photos(self, photos):
        self._photos_view.download_items(photos)

    def _show_preferences(self) -> None:
        PreferencesDialog(self._client, self, self._settings).present(self)

    def _show_about(self) -> None:
        about = Adw.AboutDialog(
            application_name="Halyard",
            application_icon="io.github.votton.Halyard",
            developer_name="The Halyard contributors",
            version=self._status.version or __version__,
            website="https://github.com/VottonDev/halyard",
            issue_url="https://github.com/VottonDev/halyard/issues",
            license_type=Gtk.License.GPL_3_0,
            comments=(
                "Two-way folder sync for Proton Drive.\n\n"
                "Halyard is an unofficial, independent open-source client. "
                "It is not made, endorsed, or supported by Proton AG. "
                "“Proton” and “Proton Drive” are trademarks of Proton AG, "
                "used here only to describe what this application connects to."
            ),
        )
        about.set_copyright("© 2026 The Halyard contributors")
        about.add_legal_section(
            "Third-Party Notice",
            None,
            Gtk.License.CUSTOM,
            "This is a third-party application not officially supported by "
            "Proton.",
        )
        about.present(self)

    # -- closing ---------------------------------------------------------

    def set_tray_available(self, available: bool) -> None:
        """A tray changes what closing the window means, so it is shown."""
        self._tray_available = available

    def _choose_share(self, *, folder):
        if not self.account_logged_in:
            self.toast("Sign in to share files and folders.")
            return
        if not self._mount.open.get_visible():
            self.toast("Connect Halyard Drive first.")
            return
        self._close_sharing()
        picker = Gtk.FileDialog(title="Share Folder" if folder else "Share File", modal=True,
                                accept_label="Select")
        picker.set_initial_folder(Gio.File.new_for_path(str(self._mount.path)))
        cancel = self._share_request = Gio.Cancellable()

        def selected(source, result):
            if cancel.is_cancelled() or self._share_request is not cancel:
                return
            self._share_request = None
            try:
                item = source.select_folder_finish(result) if folder else source.open_finish(result)
            except GLib.Error as error:
                if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.toast(error.message)
                return
            path = item.get_path() if item else None
            if not path or not Path(path).is_relative_to(self._mount.path):
                self.toast("Choose a file or folder inside Halyard Drive.")
                return
            self.show_availability(Path(path), "share")

        choose = picker.select_folder if folder else picker.open
        choose(self, cancel, selected)

    def _close_sharing(self):
        if self._share_request:
            self._share_request.cancel()
            self._share_request = None
        if self._sharing:
            self._sharing.force_close()
            self._sharing = None

    def _share_item(self, target):
        from .sharing import SharingDialog

        if not self.account_logged_in or not self._mount.open.get_visible():
            return
        self._sharing = SharingDialog(self._client, target)

        def closed(dialog):
            if self._sharing is dialog:
                self._sharing = None
        self._sharing.connect("closed", closed)
        self._sharing.present(self)

    def show_availability(self, path, rule=None):
        from .availability import Availability

        if self._mount.open.get_visible():
            access = Availability(self._mount)
            if rule == "share":
                self._close_sharing()
                request = self._share_request = Gio.Cancellable()

                def ready(target):
                    if self._share_request is request:
                        self._share_request = None
                        self._share_item(target)

                access.share(path, ready)
            else:
                access.inspect(path, rule)
        else:
            self.toast("Connect Halyard Drive first.")

    def mount_blocks_quit(self) -> bool:
        if self._updates.busy:
            self.toast("Wait for the update to finish.")
            return True
        if not self._mount.process:
            return False
        self.present_home()
        self.present()
        self.toast("Disconnect Halyard Drive before you quit Halyard.")
        return True

    def _on_close_request(self, _window) -> bool:
        if self._updates.busy:
            self.toast("Wait for the update to finish.")
            return True
        self._save_window_state()

        if self._closing:
            return False

        already_told = self._settings.get_boolean("close-notice-shown")
        if not already_told and self._client.available \
                and self._account_logged_in:
            self._settings.set_boolean("close-notice-shown", True)
            self._show_close_notice()
            return True  # hold the window open until the user answers

        if self._tray_available or self._mount.process:
            # Keep the mount helper alive. The app launcher reopens the window.
            self.set_visible(False)
            return True
        return False

    def _show_close_notice(self) -> None:
        if self._tray_available:
            body = ("Closing this window leaves Halyard running in the "
                    "background, so your folders stay in sync.\n\nIts icon "
                    "stays in the top bar. Select it to open this window "
                    "again or quit the window. Syncing continues.")
        else:
            body = ("Closing this window leaves the background service "
                    "running, so your folders stay in sync.\n\nHalyard will "
                    "let you know about anything that needs you through "
                    "notifications. Open Halyard again any time to see "
                    "progress.")

        if self._mount.process:
            body += "\n\nHalyard Drive stays available in Files."
        dialog = Adw.AlertDialog(heading="Halyard keeps syncing", body=body)
        if not self._mount.process:
            dialog.add_response("stop", "Stop syncing too")
        dialog.add_response("close", "Close window")
        dialog.set_response_appearance(
            "close", Adw.ResponseAppearance.SUGGESTED
        )
        dialog.set_default_response("close")
        dialog.set_close_response("close")

        def on_response(_dialog, response: str) -> None:
            if response == "stop":
                if self.mount_blocks_quit():
                    return
                self._client.quit_daemon()
            if (self._tray_available or self._mount.process) and response != "stop":
                self.set_visible(False)
                return
            self._closing = True
            self.close()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _save_window_state(self) -> None:
        if self.is_maximized():
            self._settings.set_boolean("window-maximized", True)
            return
        self._settings.set_boolean("window-maximized", False)
        width, height = self.get_default_size()
        if width > 0 and height > 0:
            self._settings.set_int("window-width", width)
            self._settings.set_int("window-height", height)
