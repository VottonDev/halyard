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

from halyard.mount_row import MountRow
from halyard.dbus_client import BUS_NAME, INTERFACE, OBJECT_PATH
from gi.repository import Adw, Gio, GLib


def wait(condition):
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"Timeout. Messages received: {messages}")
        GLib.MainContext.default().iteration(False)
        time.sleep(.01)


Adw.init()
messages = []
with tempfile.TemporaryDirectory() as home:
    os.environ["HOME"] = home
    daemon = subprocess.Popen([sys.executable, str(UI / "tests/mock_daemon.py"),
                               "--logged-in", "--no-activity", "--quiet"])
    row = MountRow(messages.append)
    root = Path(home) / "Halyard Drive"
    try:
        subprocess.run(["gdbus", "wait", "--session", "--timeout", "5",
                        os.environ["HALYARD_BUS_NAME"]], check=True)
        assert daemon.poll() is None
        root.mkdir()
        occupied = root / "local"
        occupied.write_text("keep")
        row.toggle.emit("clicked")
        wait(lambda: row.process is None and messages)
        assert not root.is_mount() and occupied.read_text() == "keep"
        occupied.unlink()
        messages.clear()
        row.toggle.emit("clicked")
        wait(row.open.get_visible)
        assert root.is_mount()
        folder = root / "Ünicode"
        folder.mkdir()
        source = root / "draft"
        source.write_bytes(b"initial")
        target = source.rename(folder / "renamed")
        with target.open("r+b") as stream:
            row.toggle.emit("clicked")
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
        row.toggle.emit("clicked")
        wait(lambda: row.process is None)
        assert not root.is_mount() and not list(root.iterdir())
        row.toggle.emit("clicked")
        wait(row.open.get_visible)
        assert target.read_bytes() == b"replacement"
        target.unlink()
        folder.rmdir()
        assert not list(root.iterdir())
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
        daemon.terminate()
        daemon.wait()
