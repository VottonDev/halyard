"""User-session FUSE helper. Drive access stays in the daemon."""

import errno
import fcntl
import json
import os
import stat
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path

from gi.repository import Gio, GLib

from .dbus_client import BUS_NAME, INTERFACE, OBJECT_PATH, _friendly_error
from .models import MountItem

try:
    import pyfuse3 as fuse
    import trio
except ImportError:
    if __name__ == "__main__":
        print("Install FUSE 3, pyfuse3 and Trio to connect Halyard Drive.", flush=True)
        sys.exit(1)
    raise


class Service:
    def __init__(self):
        self.proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES |
            Gio.DBusProxyFlags.DO_NOT_AUTO_START,
            None, BUS_NAME, OBJECT_PATH, INTERFACE, None)
        self.owner = self.proxy.get_name_owner()
        if not self.owner:
            raise RuntimeError("The sync service is not running.")
        self.token = ""

    def call(self, op, **values):
        request = json.dumps(dict(op=op, token=self.token, **values))
        # Do not reactivate a stopped service or send cleanup to a new owner.
        result = self.proxy.get_connection().call_sync(
            self.owner, OBJECT_PATH, INTERFACE, "MountOperation",
            GLib.Variant("(s)", (request,)), GLib.VariantType.new("(s)"),
            Gio.DBusCallFlags.NO_AUTO_START, 3600000, None)
        return json.loads(result.unpack()[0])

    async def request(self, op, **values):
        return await trio.to_thread.run_sync(lambda: self.call(op, **values))


@dataclass
class WorkingFile:
    stage: str
    file: str
    fd: int
    references: int = 0
    dirty: bool = False
    removed: bool = False
    write_error: int = 0


def report(message):
    # The desktop can exit while the helper is preserving working copies.
    with suppress(BrokenPipeError):
        print(message.replace("\n", " "), flush=True)


def operation(method):
    # Keep inode changes and uploads ordered, including simultaneous editor
    # flushes. Never let an exception unwind through the FUSE event loop.
    @wraps(method)
    async def run(self, *args, **kwargs):
        async with self.lock:
            try:
                return await method(self, *args, **kwargs)
            except fuse.FUSEError:
                raise
            except OSError as error:
                raise fuse.FUSEError(error.errno or errno.EIO) from error
            except Exception as error:
                self.expires.clear()
                if isinstance(error, GLib.Error):
                    report(_friendly_error(error))
                raise fuse.FUSEError(errno.EIO) from error
    return run


class Drive(fuse.Operations):
    def __init__(self, service, root):
        super().__init__()
        self.service = service
        self.lock = trio.Lock()
        self.nodes = {fuse.ROOT_INODE: MountItem(root, "", "", True)}
        self.inodes = {root: fuse.ROOT_INODE}
        self.children = {}
        self.expires = {}
        self.versions = {}
        self.files = {}
        self.directories = {}
        self.next_handle = 1

    def remember(self, item):
        inode = self.inodes.get(item.uid) if item.uid else None
        if inode is not None:
            old = self.nodes[inode]
            if (item.parent, item.name) != (old.parent, old.name):
                self.expires.pop(self.inodes.get(old.parent), None)
                # Keep open descriptors bound to the path they observed.
                inode = None
        if inode is None:
            inode = len(self.nodes) + 1
        if item.uid:
            self.inodes[item.uid] = inode
        if inode not in self.files:
            self.nodes[inode] = item
        return inode

    async def listing(self, parent, reopen=False):
        if not self.nodes[parent].folder:
            raise fuse.FUSEError(errno.ENOTDIR)
        fresh = self.expires.get(parent, 0) > time.monotonic()
        if not fresh or reopen:
            uid = self.nodes[parent].uid
            # A conditional open checks the daemon's local event state only.
            # Never extend the lifetime of a cached status on a cache hit.
            version = self.versions.get(parent) if fresh else None
            result = await self.service.request("list", parent=uid, version=version)
            if version and result.get("unchanged") and result.get("version") == version:
                return self.children[parent]
            self.versions[parent] = result.get("version")
            children = {}
            for entry in result["entries"]:
                item = MountItem.from_dict(entry)
                children[item.name.encode()] = self.remember(item)
            # New files may not yet have been flushed to Drive.
            for inode, work in self.files.items():
                item = self.nodes[inode]
                if item.parent == uid and not work.removed and (work.dirty or not item.uid):
                    children[item.name.encode()] = inode
            self.children[parent] = children
            self.expires[parent] = time.monotonic() + 30
        return self.children[parent]

    async def find(self, parent, name):
        inode = (await self.listing(parent)).get(name)
        if inode is None:
            raise fuse.FUSEError(errno.ENOENT)
        item = self.nodes[inode]
        if item.parent != self.nodes[parent].uid or item.name.encode() != name:
            self.expires.pop(parent, None)
            raise fuse.FUSEError(errno.ESTALE)
        return inode

    def attributes(self, inode):
        item = self.nodes[inode]
        attr = fuse.EntryAttributes()
        attr.st_ino = inode
        attr.st_mode = stat.S_IFDIR | 0o700 if item.folder else stat.S_IFREG | 0o600
        attr.st_nlink = 2 if item.folder else 1
        attr.st_uid, attr.st_gid = os.getuid(), os.getgid()
        attr.st_size = item.size
        attr.st_blocks = (item.size + 511) // 512
        attr.st_mtime_ns = attr.st_atime_ns = attr.st_ctime_ns = int(item.mtime * 1_000_000)
        attr.entry_timeout = attr.attr_timeout = 1
        return attr

    @operation
    async def getattr(self, inode, ctx):
        return self.attributes(inode)

    # These attributes are controls for this mount. Do not list them as file
    # metadata. Copy tools that preserve xattrs must not copy offline rules.
    async def listxattr(self, inode, ctx):
        return ()

    @operation
    async def getxattr(self, inode, name, ctx):
        if name == b"user.halyard.share":
            item = self.nodes[inode]
            work = self.files.get(inode)
            if (inode == fuse.ROOT_INODE or not item.uid or item.uid.startswith("local:")
                    or (work and (work.dirty or work.removed or work.write_error))):
                raise fuse.FUSEError(errno.EBUSY)
            # Only the item identity and sharing-specific session identifier.
            # Never expose the working-file token, link or password via FUSE.
            return json.dumps(dict(token=self.service.sharing_token, uid=item.uid,
                                   parent=item.parent, name=item.name, revision=item.revision)).encode()
        if name == b"user.halyard.badge":
            # Reuse the status supplied with the directory listing. Avoid one
            # daemon call per icon when Files opens a large directory.
            item = self.nodes[inode]
            if (item.uid and item.availability
                    and self.expires.get(self.inodes.get(item.parent), 0) > time.monotonic()):
                return json.dumps({"availability": item.availability, "rule": item.rule,
                                   "linked": item.linked}).encode()
            name = b"user.halyard.status"
        if name not in (b"user.halyard.rule", b"user.halyard.availability", b"user.halyard.status"):
            raise fuse.FUSEError(errno.ENODATA)
        item = self.nodes[inode]
        if not item.uid:
            raise fuse.FUSEError(errno.EBUSY)
        status = await self.service.request("status", uid=item.uid)
        if name == b"user.halyard.status":
            # A refresh after sync must also replace the pending badge. Keep
            # the original listing expiry and the observed file revision.
            self.nodes[inode] = replace(item, availability=status["availability"],
                                        rule=status["rule"], linked=status["linked"])
            return json.dumps(status).encode()
        return status["rule" if name == b"user.halyard.rule" else "availability"].encode()

    def _in_use(self, inode):
        # A parent rule can evict a working file in any descendant folder.
        for opened in self.files:
            current = opened
            seen = set()
            while current is not None and current not in seen:
                if current == inode:
                    return True
                seen.add(current)
                current = self.inodes.get(self.nodes[current].parent)
        return False

    @operation
    async def setxattr(self, inode, name, value, ctx):
        if name != b"user.halyard.rule":
            raise fuse.FUSEError(errno.EOPNOTSUPP)
        confirmed = value in (b"confirmed-online", b"confirmed-automatic")
        if confirmed:
            value = value.removeprefix(b"confirmed-")
        if value not in (b"offline", b"automatic", b"online"):
            raise fuse.FUSEError(errno.EINVAL)
        item = self.nodes[inode]
        if not item.uid or self._in_use(inode):
            raise fuse.FUSEError(errno.EBUSY)
        await self.service.request(
            "availability", uid=item.uid, parent=item.parent, name=item.name,
            revision=item.revision, rule=value.decode(), confirmed=confirmed)
        # A new parent preference can change any number of descendants.
        self.expires.clear()

    @operation
    async def lookup(self, parent, name, ctx):
        if name == b".":
            return self.attributes(parent)
        if name == b"..":
            return self.attributes(self.inodes.get(self.nodes[parent].parent, fuse.ROOT_INODE))
        return self.attributes(await self.find(parent, name))

    @operation
    async def opendir(self, inode, ctx):
        handle = self.next_handle
        self.next_handle += 1
        self.directories[handle] = tuple((await self.listing(inode, reopen=True)).items())
        return handle

    @operation
    async def readdir(self, fh, start_id, token):
        entries = self.directories[fh]
        for index in range(start_id, len(entries)):
            name, inode = entries[index]
            if not fuse.readdir_reply(token, name, self.attributes(inode), index + 1):
                break

    async def releasedir(self, fh):
        self.directories.pop(fh, None)

    async def statfs(self, ctx):
        info = os.statvfs(Path.home())
        result = fuse.StatvfsData()
        for key in ("f_bsize", "f_frsize", "f_blocks", "f_bfree", "f_bavail",
                    "f_files", "f_ffree", "f_favail", "f_namemax"):
            setattr(result, key, getattr(info, key))
        return result

    async def prepare(self, inode, truncate=False):
        item = self.nodes[inode]
        if item.folder:
            raise fuse.FUSEError(errno.EISDIR)
        if inode not in self.files:
            result = await self.service.request("stage", uid=item.uid,
                                                parent=item.parent, name=item.name,
                                                revision=item.revision, truncate=truncate)
            fd = os.open(result["file"], os.O_RDWR | os.O_NOFOLLOW)
            self.files[inode] = WorkingFile(result["stage"], result["file"], fd)
        work = self.files[inode]
        return work

    def modified(self, inode):
        work = self.files[inode]
        work.dirty = True
        stats = os.fstat(work.fd)
        self.nodes[inode] = replace(self.nodes[inode], size=stats.st_size,
                                    mtime=stats.st_mtime * 1000)

    def truncate(self, inode, size):
        work = self.files[inode]
        try:
            os.ftruncate(work.fd, size)
            self.modified(inode)
        except OSError as error:
            work.dirty = True
            work.write_error = error.errno or errno.EIO
            raise

    @operation
    async def open(self, inode, flags, ctx):
        work = await self.prepare(inode, bool(flags & os.O_TRUNC))
        if flags & os.O_TRUNC:
            try:
                self.truncate(inode, 0)
            except OSError:
                if not work.references:
                    await self.close_file(inode)
                raise
        work.references += 1
        return fuse.FileInfo(fh=inode)

    @operation
    async def create(self, parent, name, mode, flags, ctx):
        children = await self.listing(parent)
        if name in children:
            raise fuse.FUSEError(errno.EEXIST)
        inode = self.remember(MountItem("", self.nodes[parent].uid, name.decode(), False))
        work = await self.prepare(inode, True)
        self.modified(inode)
        work.references = 1
        children[name] = inode
        return fuse.FileInfo(fh=inode), self.attributes(inode)

    @operation
    async def read(self, fh, off, size):
        return os.pread(self.files[fh].fd, size, off)

    @operation
    async def write(self, fh, off, buf):
        work = self.files[fh]
        if work.write_error:
            raise fuse.FUSEError(work.write_error)
        count = 0
        try:
            while count < len(buf):
                written = os.pwrite(work.fd, buf[count:], off + count)
                if not written:
                    raise OSError(errno.EIO, "Incomplete write")
                count += written
            self.modified(fh)
            return count
        except OSError as error:
            # A later close must never publish a partial file.
            work.dirty = True
            work.write_error = error.errno or errno.EIO
            raise

    async def save(self, inode):
        work = self.files[inode]
        if work.write_error:
            raise fuse.FUSEError(work.write_error)
        if work.removed or not work.dirty:
            return
        item = self.nodes[inode]
        try:
            os.fsync(work.fd)
        except OSError as error:
            work.write_error = error.errno or errno.EIO
            raise
        result = await self.service.request("save", uid=item.uid, revision=item.revision,
                                            name=item.name, parent=item.parent, stage=work.stage)
        self.nodes[inode] = MountItem.from_dict(result)
        self.inodes[result["uid"]] = inode
        work.dirty = False

    @operation
    async def flush(self, fh):
        await self.save(fh)

    @operation
    async def fsync(self, fh, datasync):
        await self.save(fh)

    async def close_file(self, inode):
        work = self.files.pop(inode)
        os.close(work.fd)
        if work.dirty and not work.removed:
            self.expires.clear()
            name = self.nodes[inode].name
            recovery = Path(work.file + ".recovered")
            with suppress(OSError):
                recovery.mkdir(mode=0o700)
                os.rename(work.file, recovery / name)
                work.file = str(recovery / name)
            report(f"Could not save {name}. Local copy kept at {work.file}")
        else:
            os.unlink(work.file)
        await self.service.request("release", stage=work.stage)

    @operation
    async def release(self, fh):
        work = self.files[fh]
        work.references -= 1
        if not work.references:
            await self.close_file(fh)

    @operation
    async def setattr(self, inode, attr, fields, fh, ctx):
        if fields.update_size:
            work = await self.prepare(inode, attr.st_size == 0)
            try:
                self.truncate(inode, attr.st_size)
                if not work.references:
                    await self.save(inode)
            finally:
                if not work.references:
                    await self.close_file(inode)
        return self.attributes(inode)

    @operation
    async def mkdir(self, parent, name, mode, ctx):
        # File managers otherwise move deleted files into an ordinary,
        # hidden Drive folder instead of using Proton Drive Trash.
        if parent == fuse.ROOT_INODE and name in (b".Trash", f".Trash-{os.getuid()}".encode()):
            raise fuse.FUSEError(errno.EACCES)
        children = await self.listing(parent)
        if name in children:
            raise fuse.FUSEError(errno.EEXIST)
        item = await self.service.request("mkdir", parent=self.nodes[parent].uid, name=name.decode())
        children[name] = self.remember(MountItem.from_dict(item))
        return self.attributes(children[name])

    async def remove(self, parent, name, folder):
        inode = await self.find(parent, name)
        item = self.nodes[inode]
        if item.folder != folder:
            raise fuse.FUSEError(errno.ENOTDIR if folder else errno.EISDIR)
        if folder and await self.listing(inode):
            raise fuse.FUSEError(errno.ENOTEMPTY)
        if item.uid:
            await self.service.request("trash", uid=item.uid, revision=item.revision,
                                       parent=self.nodes[parent].uid, name=name.decode())
        if inode in self.files:
            self.files[inode].removed = True
        del self.children[parent][name]

    @operation
    async def unlink(self, parent, name, ctx):
        await self.remove(parent, name, False)

    @operation
    async def rmdir(self, parent, name, ctx):
        await self.remove(parent, name, True)

    @operation
    async def rename(self, parent, name, dest, new_name, flags, ctx):
        if flags & ~fuse.RENAME_NOREPLACE:
            raise fuse.FUSEError(errno.EINVAL)
        inode = await self.find(parent, name)
        children = await self.listing(dest)
        target = children.get(new_name)
        if target == inode:
            return
        if target and flags & fuse.RENAME_NOREPLACE:
            raise fuse.FUSEError(errno.EEXIST)
        if target in self.files and self.files[target].dirty:
            raise fuse.FUSEError(errno.EBUSY)
        if inode in self.files:
            await self.save(inode)
        item = self.nodes[inode]
        other = self.nodes.get(target)
        result = await self.service.request(
            "rename", uid=item.uid, revision=item.revision, parent=self.nodes[dest].uid,
            sourceParent=self.nodes[parent].uid, sourceName=name.decode(),
            name=new_name.decode(), target=other.uid if other else "",
            targetRevision=other.revision if other else "")
        if target in self.files:
            self.files[target].removed = True
        self.nodes[inode] = MountItem.from_dict(result)
        del self.children[parent][name]
        children[new_name] = inode
        if result.get("warning"):
            self.expires.pop(dest, None)
            report(result["warning"])


async def serve():
    directory = Path.home() / "Halyard Drive"
    if directory.is_symlink() or os.path.ismount(directory):
        raise ValueError("Check that ~/Halyard Drive is a regular folder and is not already connected.")
    # Check pair overlap in the daemon before creating a missing directory.
    # A missing pair root must stay missing until its owner restores it.
    lock = None
    service = Service()
    start = await service.request("start")
    service.token = start["token"]
    service.sharing_token = start.get("sharingToken", "")
    drive = Drive(service, start["root"])

    async def watch_parent():
        while True:
            await trio.lowlevel.wait_readable(0)
            command = os.read(0, 1)
            if not command:
                # The UI exited, signed out or lost the daemon.
                fuse.terminate()
                with suppress(GLib.Error):
                    await service.request("stop")
                return
            async with drive.lock:
                if drive.files:
                    report("BUSY")
                else:
                    fuse.terminate()
                    return

    try:
        if directory != Path(start["path"]):
            raise ValueError("The desktop and sync service use different home folders.")
        directory.mkdir(mode=0o700, exist_ok=True)
        lock = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.fstat(lock).st_uid != os.getuid() or os.path.ismount(directory):
            raise ValueError("Check that you own ~/Halyard Drive and that it is not already connected.")
        if os.listdir(lock):
            raise ValueError("Move the files in ~/Halyard Drive to a safe location, then try again.")
        fuse.init(drive, str(directory), set(fuse.default_options) |
                  {"fsname=Halyard Drive", "nodev", "nosuid", "noexec", "auto_unmount"})
        try:
            print("READY", flush=True)
            async with trio.open_nursery() as nursery:
                nursery.start_soon(watch_parent)
                await fuse.main()
                nursery.cancel_scope.cancel()
        finally:
            fuse.close()
            for inode in list(drive.files):
                with suppress(GLib.Error, OSError):
                    await drive.close_file(inode)
    finally:
        if lock is not None:
            os.close(lock)
        with suppress(GLib.Error):
            await service.request("stop")


if __name__ == "__main__":
    try:
        trio.run(serve)
    except Exception as exc:
        print(_friendly_error(exc) if isinstance(exc, GLib.Error) else str(exc), flush=True)
        sys.exit(1)
