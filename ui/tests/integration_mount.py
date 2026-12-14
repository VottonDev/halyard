"""Exercise the GTK controls and a real FUSE mount against an isolated mock.

Run under dbus-run-session with a display, pyfuse3 and /dev/fuse available.
"""

import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

UI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(UI))
os.environ.update(PYTHONPATH=str(UI), HALYARD_BUS_NAME="io.github.votton.Halyard.MockDaemon",
                  GSETTINGS_BACKEND="memory")

from halyard.mount_row import MountBanner
from halyard.availability import Availability, OfflineFiles, _access
from halyard.dbus_client import BUS_NAME, INTERFACE, OBJECT_PATH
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
            row.disconnect_drive()
            wait(lambda: messages)
            assert "Close all files" in messages.pop() and root.is_mount()
            stream.seek(2)
            stream.write(b"123")
            stream.flush()
            os.fsync(stream.fileno())
        assert target.read_bytes() == b"in123al"
        source.write_bytes(b"replacement")
        source.replace(target)
        assert target.read_bytes() == b"replacement"
        row.disconnect_drive()
        wait(lambda: row.process is None)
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
