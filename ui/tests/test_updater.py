"""Offline release verification and rollback tests in disposable directories."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from halyard import updater


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.root = self.folder / "halyard"
        (self.root / "ui").mkdir(parents=True)
        (self.root / "ui/dependency").write_text("keep")
        root = patch.object(updater, "ROOT", self.root)
        root.start()
        self.addCleanup(root.stop)

    def test_checksum_and_release_match(self):
        version = "99.2.3"
        asset = dict(name="halyard-99.2.3.tar.gz", size=4, digest="sha256:" + sha256(b"test").hexdigest())
        with patch.object(updater, "latest_release", return_value=(version, [asset])), \
                patch.object(updater, "urlopen") as opened:
            with self.assertRaises(ValueError):
                updater.download("99.2.2", "user", self.folder)
            opened.assert_not_called()
            for content in (b"bad!", b"tes", b"test!", b"test"):
                response = BytesIO(content)
                response.geturl = lambda: "https://example.org/release"
                opened.return_value = response
                if content == b"test":
                    path = updater.download(version, "user", self.folder)
                    self.assertEqual(path.read_bytes(), content)
                else:
                    with self.assertRaises(ValueError):
                        updater.download(version, "user", self.folder)
                    (self.folder / asset["name"]).unlink(missing_ok=True)

    def test_rejects_archive_escape_and_links(self):
        for index, name in enumerate(("ui/halyard/../../../escape", "ui/halyard/shortcut")):
            archive = self.folder / "release.tar.gz"
            with tarfile.open(archive, "w:gz") as out:
                member = tarfile.TarInfo("halyard-2.0.0/" + name)
                if index:
                    member.type = tarfile.SYMTYPE
                    member.linkname = "/"
                out.addfile(member)
            with self.assertRaises(ValueError):
                updater.stage(archive, "2.0.0", self.folder / str(index))
            self.assertFalse((self.folder / "escape").exists())

    def test_failed_restart_restores_ui_and_integration(self):
        target = self.folder / "next"
        target.mkdir()
        desktop = self.folder / "launcher.desktop"
        desktop.write_text("before")
        with patch.object(updater, "check_service"), patch.object(
                updater, "integrations", return_value=[(desktop, b"after", 0o644)]), patch.object(
                updater.subprocess, "run", side_effect=[None, OSError(), None, None]) as run:
            with self.assertRaises(OSError):
                updater.activate(target)
        self.assertEqual(desktop.read_text(), "before")
        self.assertEqual((self.root / "ui/dependency").read_text(), "keep")
        self.assertEqual(run.call_args_list[1].args, run.call_args_list[3].args)
        self.assertIn("restart", run.call_args_list[3].args[0])

    def test_inactive_service_does_not_replace_application(self):
        with patch.object(updater.subprocess, "check_output", return_value="0"):
            with self.assertRaises(RuntimeError):
                updater.activate(self.folder / "next")
        self.assertTrue((self.root / "ui/dependency").exists())
