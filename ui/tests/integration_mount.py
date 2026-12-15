"""Exercise the GTK controls and a real FUSE mount against an isolated mock.

Run under dbus-run-session with a display, pyfuse3 and /dev/fuse available.
"""

import errno
import json
import runpy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import Mock, patch

UI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(UI))
os.environ.update(PYTHONPATH=str(UI), HALYARD_BUS_NAME="io.github.votton.Halyard.MockDaemon",
                  GSETTINGS_BACKEND="memory")

from halyard.mount_row import MountBanner
from halyard.availability import Availability, OfflineFiles, _access
from halyard.sharing import SharingDialog
from halyard.main import _FallbackSettings
from halyard.models import SharePerson, Sharing
from halyard.window import HalyardWindow
from halyard.pairs_view import PairsView
from halyard.dbus_client import DaemonClient, BUS_NAME, INTERFACE, OBJECT_PATH
from gi.repository import Adw, Gio, GLib, Gtk


def wait(condition):
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timeout. Messages received: {messages}")
        GLib.MainContext.default().iteration(False)
        time.sleep(.01)


def descendants(widget):
    yield widget
    child = widget.get_first_child()
    while child:
        yield from descendants(child)
        child = child.get_next_sibling()


def respond(dialog, response):
    label = dialog.get_response_label(response)
    next(child for child in descendants(dialog)
         if isinstance(child, Gtk.Button) and child.get_label() == label).emit("clicked")
    wait(lambda: window.get_visible_dialog() is not dialog)


def check_sidebar(sidebar, root, cloud):
    # Nautilus and the account can appear in either order. Repeated status
    # signals must not add another shadow reference to the same volume.
    account, mount, other = Mock(), Mock(), Mock()
    account.get_path.return_value = str(root)
    account.get_name.return_value = "Halyard"
    account.get_status.return_value = cloud.AccountStatus.INVALID
    mount.get_name.return_value = "Halyard Drive"
    mount.get_root.return_value = Gio.File.new_for_path(str(root))
    other.get_root.return_value = Gio.File.new_for_path(str(root.parent))
    with patch.object(sidebar, "collector") as collector, patch.object(sidebar, "volumes") as volumes:
        provider = Mock()
        provider.get_accounts.return_value = [account]
        collector.get_providers.return_value = [provider]
        volumes.get_mounts.return_value = [other, mount]
        sidebar._sync()
        mount.shadow.assert_not_called()
        account.get_status.return_value = cloud.AccountStatus.IDLE
        sidebar._sync()
        sidebar._sync()
        mount.shadow.assert_called_once()
        other.shadow.assert_not_called()
        collector.get_providers.return_value = []
        sidebar._sync()
        mount.unshadow.assert_called_once()
        assert sidebar.hidden is None


def check_files_extension(path, expected):
    import gi
    versions = gi.Repository.get_default().enumerate_versions("Nautilus")
    if not versions:
        return
    gi.require_version("Nautilus", versions[-1])
    global extension
    if extension is None:
        namespace = runpy.run_path(
            str(UI.parent / "packaging/halyard-availability.py"), run_name="halyard_availability")
        extension = namespace["HalyardAvailability"]()
        if extension._sidebar:
            check_sidebar(extension._sidebar, path.parent, namespace["Cloud"])

    class Item:
        emblem = None

        def get_location(self):
            return Gio.File.new_for_path(str(path))

        def add_emblem(self, emblem):
            self.emblem = emblem

    item = Item()
    extension.update_file_info_full(None, None, None, item)
    wait(lambda: item.emblem)
    assert item.emblem == "emblem-halyard-" + expected
    labels = [action.props.label for action in extension.get_file_items([item])]
    assert "Share with Halyard…" in labels
    assert "Offline Settings…" in labels
    assert ("Free Up Space" in labels) == (expected == "offline")
    assert extension.get_file_items([item, item]) == []

    # Finish a download before the main loop applies the first pending badge.
    if expected == "offline":
        from unittest.mock import patch
        extension._states.clear()
        item.emblem = None
        with patch("os.getxattr", side_effect=[b'{"availability":"pending"}',
                                             b'{"availability":"offline"}']) as read:
            extension.update_file_info_full(None, None, None, item)
            extension._refresh(None, None, None, None, None, GLib.Variant("(b)", (True,)))
            wait(lambda: item.emblem)
            assert item.emblem == "emblem-halyard-offline"
            assert [call.args[1] for call in read.call_args_list] == [
                "user.halyard.badge", "user.halyard.status"]


def check_share_pickers(folder, file):
    app = Adw.Application(application_id="io.github.votton.Halyard.ShareTest",
                          flags=Gio.ApplicationFlags.NON_UNIQUE)
    app.register(None)
    client = DaemonClient()
    client.start()
    wait(lambda: client.available)
    # Use the existing mock FUSE mount instead of starting a second helper.
    with patch.object(MountBanner, "signed_in"), patch("halyard.window.Gtk.FileDialog") as chooser:
        main = HalyardWindow(app, client, _FallbackSettings())
        main.set_default_size(360, 560)
        main.present()
        wait(lambda: main.account_logged_in)
        try:
            def activate(action):
                main.lookup_action(action).activate(None)

            with patch.object(main, "toast") as toast:
                activate("share-file")
                toast.assert_called_once_with("Connect Halyard Drive first.")
                main._account_logged_in = False
                activate("share-folder")
                toast.assert_called_with("Sign in to share files and folders.")
                chooser.assert_not_called()
                main._account_logged_in = True

            main._mount.open.set_visible(True)
            menu = main._drive_menu
            actions = [menu.get_item_attribute_value(i, "action", None).unpack()
                       for i in range(menu.get_n_items())]
            assert {"win.share-file", "win.share-folder"} <= set(actions)
            picker = chooser.return_value
            for action, method, path in (("share-file", "open", file),
                                         ("share-folder", "select_folder", folder)):
                activate(action)
                assert picker.set_initial_folder.call_args.args[0].get_path() == str(root)
                parent, cancel, callback = getattr(picker, method).call_args.args
                assert parent is main and not cancel.is_cancelled()
                getattr(picker, method + "_finish").return_value = Gio.File.new_for_path(str(path))
                callback(picker, object())
                wait(lambda: main._sharing and not main._sharing.busy)
                dialog = main._sharing
                assert dialog.target == _access(root, path, share=True)
                assert any(isinstance(w, Adw.ActionRow) and w.get_title() == "No members or invitations"
                           for w in descendants(dialog))
                dialog.render(Sharing(None, tuple(SharePerson(email, "admin", "member")
                                                  for email in ("a@example.org", "b@example.org"))))
                titles = [w.get_title() for w in descendants(dialog) if isinstance(w, Adw.ActionRow)]
                assert "You" not in titles and titles.count("a@example.org") == titles.count("b@example.org") == 1
                wait(lambda: dialog.get_width() > 0)
                assert dialog.get_width() <= main.get_width()
                dialog.close()
                wait(lambda: main._sharing is None)

            with patch.object(Availability, "share") as lookup:
                main.show_availability(file, "share")
                _, ready = lookup.call_args.args
                activate("share-file")
                ready(_access(root, file, share=True))
                assert main._sharing is None
            _, cancel, callback = picker.open.call_args.args
            main._mount.open.set_visible(False)
            assert cancel.is_cancelled() and not menu.get_n_items()
            main._mount.open.set_visible(True)
            picker.open_finish.reset_mock()
            callback(picker, object())
            picker.open_finish.assert_not_called()
            assert main._sharing is None
        finally:
            main.destroy()
            client.stop()


def check_sharing(path):
    client = DaemonClient()
    client.start()
    wait(lambda: client.available)
    quota = PairsView()
    client.get_storage(quota.show_storage, messages.append)
    wait(quota.usage.get_visible)
    assert quota.usage.get_fraction() == 38 / 500
    target = _access(root, path, share=True)
    assert target["relative"] == str(path.relative_to(root))
    dialog = SharingDialog(client, target)
    dialog.present(window)

    def widget(kind, title=None):
        wait(lambda: not dialog.busy)
        return next(w for w in descendants(dialog) if isinstance(w, kind)
                    and (not title or w.get_title() == title))

    def click(tip):
        wait(lambda: not dialog.busy)
        next(w for w in descendants(dialog) if isinstance(w, Gtk.Button)
             and w.get_tooltip_text() == tip).emit("clicked")

    widget(Adw.SwitchRow).set_active(True)
    widget(Adw.PasswordEntryRow).set_text("test password")
    click("Save password")
    widget(Adw.EntryRow, "Expires at end of day (YYYY-MM-DD)").set_text("2099-12-31")
    click("Save expiry")
    assert widget(Adw.PasswordEntryRow).get_text() == "test password"
    widget(Adw.EntryRow, "Email address").set_text("test@example.org")
    click("Invite")
    person = widget(Adw.ActionRow, "test@example.org")
    next(w for w in descendants(person) if isinstance(w, Gtk.DropDown)).set_selected(1)
    click("Remove password")
    click("Remove expiry")
    widget(Adw.SwitchRow).set_active(False)
    assert widget(Adw.ActionRow, "test@example.org")
    click("Remove access")
    assert not widget(Adw.SwitchRow).get_active()
    dialog.close()
    wait(lambda: not window.get_visible_dialog())
    client.stop()


extension = None
Adw.init()
messages = []
with tempfile.TemporaryDirectory() as home:
    os.environ["HOME"] = home
    daemon = subprocess.Popen([sys.executable, str(UI / "tests/mock_daemon.py"),
                               "--logged-in", "--no-activity", "--quiet"])
    row = MountBanner(messages.append)
    window = Adw.Window(default_width=600, default_height=480)
    rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    rows.append(row.banner)
    rows.append(row.open)
    window.set_content(rows)
    window.present()
    root = Path(home) / "Halyard Drive"
    try:
        subprocess.run(["gdbus", "wait", "--session", "--timeout", "5",
                        os.environ["HALYARD_BUS_NAME"]], check=True)
        assert daemon.poll() is None
        root.mkdir()
        occupied = root / "local"
        occupied.write_text("keep")
        row.signed_in()
        wait(lambda: row.process is None and row.banner.get_revealed())
        assert row.banner.get_button_label() == "Try Again"
        assert not root.is_mount() and occupied.read_text() == "keep"
        occupied.unlink()
        messages.clear()
        row.banner.emit("button-clicked")
        wait(row.open.get_visible)
        assert row.banner.get_button_label() == "Open in Files"
        row.window_hidden()
        assert not row.banner.get_revealed() and root.is_mount()
        row.window_shown()
        assert not row.banner.get_revealed()
        browser = OfflineFiles(row)
        browser.present(window)
        wait(lambda: any(isinstance(w, Adw.ActionRow) and w.get_title() == "Work"
                         for w in descendants(browser)))
        work = next(w for w in descendants(browser) if isinstance(w, Adw.ActionRow) and w.get_title() == "Work")
        assert "Available offline" in work.get_subtitle()
        work.emit("activated")
        wait(lambda: browser.path == root / "Work" and browser.back.get_visible())
        browser.back.emit("clicked")
        wait(lambda: browser.path == root)
        browser.close()
        wait(lambda: not window.get_visible_dialog())
        original = set(root.iterdir())

        # A linked folder must require an explicit confirmation before a
        # change that could remove a local copy. Cancel must keep the rule.
        linked = root / "Work"
        assert os.getxattr(linked, "user.halyard.availability") == b"linked"
        check_files_extension(linked, "offline")
        check_sharing(linked)
        for response in ("cancel", "confirm"):
            Availability(row).inspect(linked)
            wait(window.get_visible_dialog)
            dialog = window.get_visible_dialog()
            respond(dialog, "online")
            wait(window.get_visible_dialog)
            warning = window.get_visible_dialog()
            assert "remove local copies" in warning.get_body()
            assert os.getxattr(linked, "user.halyard.rule") == b"automatic"
            respond(warning, response)
        wait(lambda: messages)
        assert "free up space" in messages.pop()
        assert os.getxattr(linked, "user.halyard.rule") == b"online"
        check_files_extension(linked, "online")
        os.setxattr(linked, "user.halyard.rule", b"confirmed-automatic")
        folder = root / "Ünicode"
        folder.mkdir()
        source = root / "draft"
        source.write_bytes(b"initial")
        target = source.rename(folder / "renamed")
        # A single explicit pin under an online-only folder overrides it.
        os.setxattr(root, "user.halyard.rule", b"offline")
        assert os.getxattr(target, "user.halyard.availability") == b"offline"
        os.setxattr(folder, "user.halyard.rule", b"online")
        check_sharing(target)
        long_file = folder / ("a" * 200 + ".txt")
        long_file.write_bytes(b"sample")
        check_share_pickers(linked, long_file)
        long_file.unlink()
        identity, status = _access(root, target)
        assert status == dict(rule="automatic", availability="online", linked=False)
        _access(root, target, identity, "offline")
        assert os.getxattr(target, "user.halyard.rule") == b"offline"
        assert os.getxattr(folder, "user.halyard.availability") == b"online"
        assert os.getxattr(target, "user.halyard.availability") == b"offline"
        assert os.listxattr(target) == []
        os.setxattr(target, "user.halyard.rule", b"automatic")
        assert os.getxattr(target, "user.halyard.availability") == b"online"
        with target.open("r+b") as stream:
            results = []
            row.disconnect_drive(results.append)
            wait(lambda: messages)
            assert results == [False]
            assert "Close all files" in messages.pop() and root.is_mount()
            stream.seek(2)
            stream.write(b"123")
            stream.flush()
            os.fsync(stream.fileno())
        assert target.read_bytes() == b"in123al"
        source.write_bytes(b"replacement")
        source.replace(target)
        assert target.read_bytes() == b"replacement"
        assert json.loads(os.getxattr(target, "user.halyard.badge"))["availability"] == "online"
        row.disconnect_drive(results.append)
        wait(lambda: row.process is None)
        assert results == [False, True]
        assert not root.is_mount() and not list(root.iterdir())
        assert row.banner.get_revealed()
        row.window_hidden()
        assert not row.banner.get_revealed()
        row.window_shown()
        wait(row.open.get_visible)
        assert not row.banner.get_revealed()
        assert target.read_bytes() == b"replacement"
        assert os.getxattr(folder, "user.halyard.rule") == b"online"
        assert os.getxattr(root, "user.halyard.rule") == b"offline"
        target.unlink()
        folder.rmdir()
        assert set(root.iterdir()) == original
        assert not messages, messages

        # Expire the mock session with an unsaved file still open.
        fd = os.open(root / "unsaved", os.O_CREAT | os.O_WRONLY, 0o600)
        os.write(fd, b"keep these edits")
        # Forking gdbus here would close an inherited descriptor and trigger
        # a FUSE flush before the mock receives Logout.
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        bus.call_sync(BUS_NAME, OBJECT_PATH, INTERFACE, "Logout", None, None,
                      Gio.DBusCallFlags.NONE, 5000, None)
        try:
            os.fsync(fd)
        except OSError as error:
            assert error.errno == errno.EIO
        else:
            raise AssertionError("Failed upload was reported as successful")
        finally:
            try:
                os.close(fd)
            except OSError as error:
                assert error.errno == errno.EIO
        wait(lambda: any("Local copy kept at " in message for message in messages))
        notice = next(message for message in messages if "Local copy kept at " in message)
        assert "Sign in first." in messages, messages
        assert all("GDBus.Error" not in message for message in messages)
        recovery = Path(notice.split("Local copy kept at ")[1])
        assert recovery.name == "unsaved" and recovery.read_bytes() == b"keep these edits"
    finally:
        row.stop()
        wait(lambda: row.process is None)
        window.destroy()
        daemon.terminate()
        daemon.wait()
