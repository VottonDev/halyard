"""Offline FUSE tests. No kernel mount, session bus or Drive account required."""

import errno
import json
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

if importlib.util.find_spec("pyfuse3"):
    from halyard.mount import Drive, MountItem, WorkingFile, fuse, trio


@unittest.skipUnless(importlib.util.find_spec("pyfuse3"), "requires pyfuse3")
class MountTests(unittest.TestCase):
    def test_share_selection_never_opens_content_or_exposes_the_file_token(self):
        async def run():
            service = AsyncMock(sharing_token="sharing", token="private")
            drive = Drive(service, "root")
            inode = drive.remember(MountItem("remote", "root", "doc", False, revision="v1"))
            key = b"user.halyard.share"
            self.assertEqual(json.loads(await drive.getxattr(inode, key, None)), dict(
                token="sharing", uid="remote", parent="root", name="doc", revision="v1"))
            local = drive.remember(MountItem("local:new", "root", "draft", False))
            drive.files[inode] = WorkingFile("stage", "work", -1, dirty=True)
            for pending in (local, inode, fuse.ROOT_INODE):
                with self.assertRaises(fuse.FUSEError):
                    await drive.getxattr(pending, key, None)
            service.request.assert_not_called()

        trio.run(run)

    def test_availability_changes_only_send_confirmed_intent(self):
        async def run():
            service = AsyncMock()
            drive = Drive(service, "root")
            folder = drive.remember(MountItem("A", "root", "Work", True))
            inode = drive.remember(MountItem("B", "A", "doc", False, revision="original"))
            key = b"user.halyard.rule"
            for value in (b"offline", b"online", b"confirmed-online", b"confirmed-automatic"):
                await drive.setxattr(inode, key, value, None)
                service.request.assert_awaited_once_with(
                    "availability", uid="B", parent="A", name="doc", revision="original",
                    rule=value.removeprefix(b"confirmed-").decode(),
                    confirmed=value.startswith(b"confirmed-"))
                service.request.reset_mock()

            with self.assertRaises(fuse.FUSEError) as error:
                await drive.setxattr(inode, key, b"confirmed-offline", None)
            self.assertEqual(error.exception.errno, errno.EINVAL)
            drive.files[inode] = WorkingFile("stage", "work", -1, dirty=True)
            for parent in (inode, folder, fuse.ROOT_INODE):
                with self.assertRaises(fuse.FUSEError) as error:
                    await drive.setxattr(parent, key, b"confirmed-online", None)
                self.assertEqual(error.exception.errno, errno.EBUSY)
            service.request.assert_not_called()

        trio.run(run)

    def test_partial_write_never_reaches_drive(self):
        async def run(directory):
            service = AsyncMock()
            drive = Drive(service, "root")
            inode = drive.remember(MountItem("doc", "root", "notes", False))
            path = directory / "stage"
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            drive.files[inode] = WorkingFile("stage", str(path), fd, references=1)
            original = os.pwrite

            def partial_write(handle, buf, offset):
                if offset:
                    raise OSError(errno.ENOSPC, "Full")
                return original(handle, buf[:2], offset)

            with patch("os.pwrite", partial_write):
                with self.assertRaises(fuse.FUSEError) as error:
                    await drive.write(inode, 0, b"new content")
                self.assertEqual(error.exception.errno, errno.ENOSPC)
            with self.assertRaises(fuse.FUSEError):
                await drive.flush(inode)
            with self.assertRaises(fuse.FUSEError):
                await drive.fsync(inode, False)
            service.request.assert_not_called()
            with patch("halyard.mount.report"):
                await drive.release(inode)
            service.request.assert_awaited_once_with("release", stage="stage")
            self.assertEqual((directory / "stage.recovered/notes").read_bytes(), b"ne")

        with tempfile.TemporaryDirectory() as directory:
            trio.run(run, Path(directory))

    def test_reopen_checks_version_and_reuses_badges_without_status_requests(self):
        async def run():
            service = AsyncMock()
            drive = Drive(service, "root")
            item = dict(uid="one", parent="root", name="one", folder=False,
                        availability="online", rule="automatic", linked=False)
            service.request.side_effect = [
                {"entries": [item], "version": "initial"},
                {"unchanged": True, "version": "initial"},
                {"entries": [], "version": "changed"},
            ]
            await drive.opendir(fuse.ROOT_INODE, None)
            await drive.opendir(fuse.ROOT_INODE, None)
            self.assertEqual(service.request.await_args.kwargs["version"], "initial")
            inode = drive.inodes["one"]
            badge = await drive.getxattr(inode, b"user.halyard.badge", None)
            self.assertIn(b"online", badge)
            self.assertEqual(service.request.await_count, 2)
            await drive.opendir(fuse.ROOT_INODE, None)
            self.assertFalse(drive.children[fuse.ROOT_INODE])

        trio.run(run)

    def test_pending_badges_use_listing_until_refresh(self):
        async def run():
            service = AsyncMock()
            drive = Drive(service, "root")
            service.request.side_effect = [
                {"entries": [dict(uid=str(n), parent="root", name=str(n), folder=False,
                                  availability="pending", revision="original") for n in range(256)]},
                dict(availability="offline", rule="offline", linked=False),
            ]
            await drive.listing(fuse.ROOT_INODE)
            for n in range(256):
                badge = await drive.getxattr(drive.inodes[str(n)], b"user.halyard.badge", None)
                self.assertIn(b"pending", badge)
            self.assertEqual(service.request.await_count, 1)
            inode = drive.inodes["0"]
            await drive.getxattr(inode, b"user.halyard.status", None)
            self.assertIn(b"offline", await drive.getxattr(inode, b"user.halyard.badge", None))
            self.assertEqual(drive.nodes[inode].revision, "original")
            self.assertEqual(service.request.await_count, 2)

        trio.run(run)

    def test_remote_move_invalidates_old_directory_entry(self):
        async def run():
            service = AsyncMock()
            drive = Drive(service, "root")
            first = drive.remember(MountItem("a", "root", "A", True))
            second = drive.remember(MountItem("b", "root", "B", True))
            service.request.side_effect = [
                {"entries": [dict(uid="doc", parent="a", name="old", folder=False)]},
                {"entries": [dict(uid="doc", parent="b", name="new", folder=False)]},
                {"entries": []},
            ]
            await drive.lookup(first, b"old", None)
            await drive.lookup(second, b"new", None)
            with self.assertRaises(fuse.FUSEError) as error:
                await drive.unlink(first, b"old", None)
            self.assertEqual(error.exception.errno, errno.ENOENT)
            self.assertEqual((await drive.lookup(first, b"..", None)).st_ino, fuse.ROOT_INODE)
            self.assertTrue(all(call.args == ("list",) for call in service.request.await_args_list))

        trio.run(run)
