"""Download a published release and stage a per-user installation."""

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen

from . import __version__, daemon_control as service
from .update_check import UPDATE_URL, latest_release, parse_version

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = Path.home() / ".local/bin/halyard"
FILENAMES = {
    "user": "halyard-{}.tar.gz",
    "deb": "halyard_{}-1_all.deb",
    "arch": "halyard-bin-{}-1-any.pkg.tar.zst",
}


def installation():
    if ROOT == Path.home() / ".local/lib/halyard" and os.access(LAUNCHER, os.X_OK):
        return "user"
    if ROOT == Path("/usr/lib/halyard"):
        if Path("/var/lib/dpkg/info/halyard.list").exists():
            return "deb"
        if Path("/var/lib/pacman/local").is_dir():
            return "arch"
    return "source"


def download(version, kind, directory):
    published, assets = latest_release(__version__)
    if published != version or parse_version(version) <= parse_version(__version__):
        raise ValueError("Check for updates again.")
    name = FILENAMES[kind].format(version)
    asset = next(a for a in assets if a["name"] == name)
    size, digest = asset["size"], asset["digest"]
    if not 0 < size <= 128 * 1024**2 or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Invalid release asset.")
    path = directory / name
    checksum = hashlib.sha256()
    with urlopen(f"{UPDATE_URL}/download/v{version}/{name}", timeout=30) as response, path.open("xb") as out:
        if not response.geturl().startswith("https://"):
            raise ValueError("Insecure redirect.")
        while chunk := response.read(256 * 1024):
            if out.tell() + len(chunk) > size:
                raise ValueError("Unexpected download size.")
            checksum.update(chunk)
            out.write(chunk)
        if out.tell() != size or "sha256:" + checksum.hexdigest() != digest:
            raise ValueError("The download did not match the published checksum.")
    return path


def stage(archive, version, target):
    # Keep optional Python dependencies that were installed alongside Halyard.
    shutil.copytree(ROOT / "ui", target / "ui", symlinks=True,
                    ignore=lambda folder, _: ["halyard"] if Path(folder) == ROOT / "ui" else [])
    ui = target / "ui/halyard"
    daemon = target / "halyard-daemon.cjs"
    files = {"daemon/dist/halyard-daemon.cjs": daemon,
             "daemon/dist/halyard-daemon.cjs.map": target / "halyard-daemon.cjs.map",
             "daemon/package.json": target / "package.json",
             "packaging/halyard-availability.py": target / "halyard-availability.py"}
    for name in (service.UNIT_NAME + ".in", service.BUS_NAME + ".service.in", "nautilus-offline"):
        files["packaging/" + name] = target / name
    for name in ("THIRD_PARTY_NOTICES.md", "LICENSE"):
        files[name] = target / name
    prefix = f"halyard-{version}/"
    total = 0
    with tarfile.open(archive, "r|gz") as source:
        for member in source:
            total += member.size
            if (not member.isfile() or not member.name.startswith(prefix)
                    or ".." in member.name.split("/") or total > 512 * 1024**2):
                raise ValueError("Invalid release archive.")
            name = member.name[len(prefix):]
            path = files.get(name)
            if name.startswith("ui/halyard/"):
                path = target / name
            if path:
                path.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as data, path.open("xb") as output:
                    shutil.copyfileobj(data, output)
    manifest = json.loads(files["daemon/package.json"].read_text())
    if (not all(path.is_file() for path in files.values())
            or manifest["name"] != "halyard-daemon" or manifest["version"] != version
            or not all((ui / filename).is_file() for filename in
                       ("__init__.py", "__main__.py", "main.py", "mount.py",
                        "data/io.github.votton.Halyard.gschema.xml"))):
        raise ValueError("Incomplete release.")
    (ui / "data/version.json").write_text(json.dumps({"version": version}))
    subprocess.run(["glib-compile-schemas", "--strict", ui / "data"], check=True)
    subprocess.run(["node", "--check", daemon], check=True)
    env = dict(os.environ, PYTHONPATH=str(target / "ui"), GSETTINGS_SCHEMA_DIR=str(ui / "data"))
    subprocess.run([sys.executable, "-m", "halyard", "--version"], env=env, cwd=target, check=True)


def exchange(first, second):
    # Linux RENAME_EXCHANGE swaps whole directories on the same filesystem.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(first), -100, os.fsencode(second), 2):
        raise OSError(ctypes.get_errno(), "Cannot replace the application.")


def check_service():
    pid = subprocess.check_output(
        ["systemctl", "--user", "show", service.UNIT_NAME, "-p", "MainPID", "--value"],
        text=True, timeout=10).strip()
    if not pid.isdecimal() or pid == "0":
        raise RuntimeError("Start the Halyard user service before you update.")
    args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    if os.fsencode(ROOT / "halyard-daemon.cjs") not in args:
        raise RuntimeError("The sync service uses a different installation.")


def integrations(target):
    data = service.DATA_HOME
    ui = target / "ui/halyard/data"
    for dest in (service.SYSTEMD_UNIT_FILE, service.DBUS_SERVICE_FILE):
        template = (target / (dest.name + ".in")).read_text()
        text = template.replace("@NODE@", service.find_node()).replace(
            "@DAEMON@", str(ROOT / "halyard-daemon.cjs"))
        yield dest, text.encode(), 0o644
    yield data / "nautilus-python/extensions/halyard-availability.py", (
        target / "halyard-availability.py").read_bytes(), 0o644
    for action in ("Always Keep on This Device", "Free Up Space", "Offline Settings", "Share with Halyard"):
        script = data / "nautilus/scripts/Halyard" / action
        if script.is_file() or (action == "Share with Halyard" and (script.parent / "Offline Settings").is_file()):
            yield script, (target / "nautilus-offline").read_bytes(), 0o755
    for name in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        yield data / "doc/halyard" / name, (target / name).read_bytes(), 0o644
    for icon in (ui / "icons").rglob("*.svg"):
        yield data / icon.relative_to(ui), icon.read_bytes(), 0o644
    desktop = ui / "io.github.votton.Halyard.desktop"
    yield data / "applications" / desktop.name, desktop.read_bytes(), 0o644


def replace_file(path, content, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        new = Path(folder) / "file"
        new.write_bytes(content)
        new.chmod(mode)
        new.replace(path)


def activate(target):
    check_service()
    restart = ["systemctl", "--user", "restart", service.UNIT_NAME]
    reload_unit = ["systemctl", "--user", "daemon-reload"]
    changes = []
    for path, content, mode in integrations(target):
        if path.is_symlink():
            raise ValueError("Unexpected link in the installation.")
        old = (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else None
        if old != (content, mode):
            changes.append((path, content, mode, old))
    # Keep the old application outside the download directory until the
    # service owns its D-Bus name again, even if rollback itself fails.
    backup = Path(tempfile.mkdtemp(dir=ROOT.parent, prefix="halyard-backup-"))
    previous = backup / "app"
    target.rename(previous)
    exchange(previous, ROOT)
    written = []
    try:
        for path, content, mode, old in changes:
            replace_file(path, content, mode)
            written.append((path, old))
        subprocess.run(reload_unit, check=True, timeout=30)
        subprocess.run(restart, check=True, timeout=60)
    except Exception:
        exchange(previous, ROOT)
        for path, old in reversed(written):
            if old is None:
                path.unlink(missing_ok=True)
            else:
                replace_file(path, *old)
        subprocess.run(reload_unit, timeout=30)
        subprocess.run(restart, timeout=60)
        shutil.rmtree(backup, ignore_errors=True)
        raise
    shutil.rmtree(backup, ignore_errors=True)


def prepare(version, kind, folder):
    # Package files stay in a unique Downloads subdirectory for the installer.
    if kind != "user":
        folder.mkdir(parents=True, exist_ok=True)
    temp = tempfile.TemporaryDirectory(dir=ROOT.parent if kind == "user" else folder,
                                       prefix="halyard-update-")
    try:
        directory = Path(temp.name)
        archive = download(version, kind, directory)
        if kind == "user":
            stage(archive, version, directory / "app")
            return temp, directory / "app"
        destination = Path(tempfile.mkdtemp(dir=folder, prefix="Halyard-")) / archive.name
        archive.rename(destination)
        temp.cleanup()
        return None, destination
    except Exception:
        temp.cleanup()
        raise
