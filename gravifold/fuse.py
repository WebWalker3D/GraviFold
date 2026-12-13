# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Linux FUSE3 adapter. Importing the package does not require mount extras.

Callbacks deliberately perform synchronous Store work on the event-loop thread.
They contain no scheduling points: SQLite operations and append writes remain
serialized, and one Store owns the backing directory for the mount's lifetime.
"""

from __future__ import annotations

import errno
import functools
import logging
import os
from pathlib import Path
import stat
import sys
from collections import Counter

from .store import Store

try:
    import pyfuse3
except ImportError:
    pyfuse3 = None


LOG = logging.getLogger(__name__)
_OperationsBase = pyfuse3.Operations if pyfuse3 is not None else object


def request(method):
    """Do not leak Python exceptions through the FUSE request boundary."""
    @functools.wraps(method)
    async def wrapped(self, *args, **kwargs):
        try:
            return await method(self, *args, **kwargs)
        except pyfuse3.FUSEError:
            raise
        except OSError as exc:
            raise pyfuse3.FUSEError(exc.errno or errno.EIO) from exc
        except Exception as exc:
            LOG.exception("FUSE request %s failed", method.__name__)
            raise pyfuse3.FUSEError(errno.EIO) from exc
    return wrapped


class CondenseOperations(_OperationsBase):
    """Single-user, direct-I/O filesystem operations backed by Store."""

    enable_writeback_cache = False
    enable_acl = False
    supports_dot_lookup = True

    def __init__(self, store: Store):
        if pyfuse3 is None:
            raise RuntimeError("Mount support requires: pip install '.[mount]'")
        super().__init__()
        self.store = store
        self._lookups = Counter()
        self._dirhandles = {}
        self._files = set()
        self._next_dirhandle = 1

    def _attributes(self, inode):
        data = self.store.getattr(inode)
        attr = pyfuse3.EntryAttributes()
        for name in ("ino", "mode", "uid", "gid", "nlink", "size",
                     "atime_ns", "mtime_ns", "ctime_ns", "blocks"):
            setattr(attr, "st_" + name, data[name])
        attr.st_rdev = 0
        attr.st_blksize = self.store.chunk_size
        attr.generation = 0  # Store inode numbers are never reused.
        attr.entry_timeout = 0.0
        attr.attr_timeout = 0.0
        return attr

    def _remember(self, inode):
        self.store.pin(inode)
        self._lookups[inode] += 1

    def _entry(self, inode):
        attr = self._attributes(inode)
        self._remember(inode)
        return attr

    def _fileinfo(self, fh):
        fi = pyfuse3.FileInfo(fh=fh)
        fi.direct_io = True
        fi.keep_cache = False
        self._files.add(fh)
        return fi

    def _directory(self, fh):
        try:
            return self._dirhandles[fh]
        except KeyError as exc:
            raise OSError(errno.EBADF, "Invalid directory handle") from exc

    @request
    async def lookup(self, parent_inode, name, ctx=None):
        return self._entry(self.store.lookup(parent_inode, name))

    @request
    async def getattr(self, inode, ctx=None):
        return self._attributes(inode)

    async def forget(self, inode_list):
        # Kernel teardown may omit forget calls; close() releases the remainder.
        # This callback must never raise, including when the backing store fails.
        for inode, count in inode_list:
            known = self._lookups.get(inode, 0)
            released = min(count, known)
            if released <= 0:
                continue
            try:
                self.store.unpin(inode, released)
                remaining = known - released
                if remaining:
                    self._lookups[inode] = remaining
                else:
                    self._lookups.pop(inode, None)
            except Exception:
                LOG.exception("Could not forget inode %s", inode)

    @request
    async def create(self, parent_inode, name, mode, flags, ctx=None):
        inode = self.store.create(parent_inode, name, mode & ~getattr(ctx, "umask", 0))
        fh = self.store.open(inode, flags)
        return self._fileinfo(fh), self._entry(inode)

    @request
    async def open(self, inode, flags, ctx=None):
        return self._fileinfo(self.store.open(inode, flags))

    @request
    async def read(self, fh, off, size):
        return self.store.read(fh, off, size)

    @request
    async def write(self, fh, off, buf):
        return self.store.write(fh, off, bytes(buf))

    @request
    async def flush(self, fh):
        self.store.fsync(fh)

    @request
    async def fsync(self, fh, datasync):
        self.store.fsync(fh)

    @request
    async def release(self, fh):
        self.store.release(fh)
        self._files.discard(fh)

    @request
    async def mkdir(self, parent_inode, name, mode, ctx=None):
        inode = self.store.mkdir(parent_inode, name, mode & ~getattr(ctx, "umask", 0))
        return self._entry(inode)

    @request
    async def mknod(self, parent_inode, name, mode, rdev, ctx=None):
        if not stat.S_ISREG(mode):
            raise OSError(errno.EOPNOTSUPP, "Only regular files are supported")
        inode = self.store.create(parent_inode, name, mode & ~getattr(ctx, "umask", 0))
        return self._entry(inode)

    @request
    async def opendir(self, inode, ctx=None):
        if not stat.S_ISDIR(self.store.getattr(inode)["mode"]):
            raise OSError(errno.ENOTDIR, "Not a directory")
        fh = self._next_dirhandle
        self._next_dirhandle += 1
        self.store.pin(inode)
        self._dirhandles[fh] = inode
        return fh

    @request
    async def readdir(self, fh, start_id, token):
        for cookie, name, inode in self.store.readdir(self._directory(fh)):
            if cookie <= start_id:
                continue
            attr = self._attributes(inode)
            if not pyfuse3.readdir_reply(token, name, attr, cookie):
                break
            if name not in (b".", b".."):
                self._remember(inode)

    @request
    async def releasedir(self, fh):
        inode = self._directory(fh)
        self.store.unpin(inode)
        del self._dirhandles[fh]

    @request
    async def fsyncdir(self, fh, datasync):
        self._directory(fh)
        self.store.fsync()

    @request
    async def unlink(self, parent_inode, name, ctx=None):
        self.store.unlink(parent_inode, name)

    @request
    async def rmdir(self, parent_inode, name, ctx=None):
        self.store.rmdir(parent_inode, name)

    @request
    async def rename(self, parent_inode_old, name_old,
                     parent_inode_new, name_new, flags, ctx=None):
        if flags & ~pyfuse3.RENAME_NOREPLACE:
            raise OSError(errno.EOPNOTSUPP, "Only RENAME_NOREPLACE is supported")
        self.store.rename(parent_inode_old, name_old, parent_inode_new, name_new,
                          noreplace=bool(flags & pyfuse3.RENAME_NOREPLACE))

    @request
    async def link(self, inode, new_parent_inode, new_name, ctx=None):
        self.store.link(inode, new_parent_inode, new_name)
        return self._entry(inode)

    @request
    async def symlink(self, parent_inode, name, target, ctx=None):
        return self._entry(self.store.symlink(parent_inode, name, target))

    @request
    async def readlink(self, inode, ctx=None):
        return self.store.readlink(inode)

    @request
    async def setattr(self, inode, attr, fields, fh, ctx=None):
        changes = {}
        for field, attr_name, store_name in (
            ("update_mode", "st_mode", "mode"),
            ("update_uid", "st_uid", "uid"),
            ("update_gid", "st_gid", "gid"),
            ("update_size", "st_size", "size"),
            ("update_atime", "st_atime_ns", "atime_ns"),
            ("update_mtime", "st_mtime_ns", "mtime_ns"),
        ):
            if getattr(fields, field, False):
                changes[store_name] = getattr(attr, attr_name)
        self.store.setattr(inode, **changes)
        return self._attributes(inode)

    @request
    async def getxattr(self, inode, name, ctx=None):
        return self.store.getxattr(inode, name)

    @request
    async def listxattr(self, inode, ctx=None):
        return self.store.listxattr(inode)

    @request
    async def setxattr(self, inode, name, value, ctx=None):
        self.store.setxattr(inode, name, value)

    @request
    async def removexattr(self, inode, name, ctx=None):
        self.store.removexattr(inode, name)

    @request
    async def statfs(self, ctx=None):
        host = os.statvfs(self.store.path)
        result = pyfuse3.StatvfsData()
        # Free capacity is host capacity; compression is data-dependent, so do
        # not multiply free bytes by an assumed compression ratio.
        for field in ("f_bsize", "f_frsize", "f_blocks", "f_bfree", "f_bavail",
                      "f_files", "f_ffree", "f_favail"):
            setattr(result, field, getattr(host, field))
        result.f_namemax = 255
        return result

    def close(self):
        """Drop remaining kernel references after the mount loop has stopped."""
        for fh in tuple(self._files):
            try:
                self.store.release(fh)
            except OSError:
                LOG.exception("Could not release file handle %s", fh)
            self._files.discard(fh)
        for fh, inode in tuple(self._dirhandles.items()):
            try:
                self.store.unpin(inode)
            except OSError:
                LOG.exception("Could not release directory handle %s", fh)
            del self._dirhandles[fh]
        for inode, count in tuple(self._lookups.items()):
            try:
                self.store.unpin(inode, count)
            except OSError:
                LOG.exception("Could not release lookup references for %s", inode)
            del self._lookups[inode]


def validate_mountpoint(backing, mountpoint):
    backing = Path(backing).expanduser().resolve(strict=True)
    mountpoint = Path(mountpoint).expanduser().resolve(strict=True)
    if not backing.is_dir() or not mountpoint.is_dir():
        raise OSError(errno.ENOTDIR, "Store and mount point must be directories")
    if mountpoint.is_relative_to(backing) or backing.is_relative_to(mountpoint):
        raise OSError(errno.EINVAL, "Store and mount point must be separate directory trees")
    if os.path.ismount(mountpoint):
        raise OSError(errno.EBUSY, "Mount point is already mounted")
    if next(mountpoint.iterdir(), None) is not None:
        raise OSError(errno.ENOTEMPTY, "Mount point must be empty")
    return backing, mountpoint


def mount(backing, mountpoint):
    """Run a foreground, unprivileged Linux mount until interrupted/unmounted."""
    if sys.platform != "linux":
        raise OSError(errno.ENOSYS, "GraviFold mounting requires Linux")
    backing, mountpoint = validate_mountpoint(backing, mountpoint)
    if not Path("/dev/fuse").exists():
        raise OSError(errno.ENODEV, "FUSE unavailable: /dev/fuse is missing on this host")
    if pyfuse3 is None:
        raise RuntimeError("Install FUSE3 development files and pip install '.[mount]'")
    try:
        import trio
    except ImportError as exc:
        raise RuntimeError("Mount support requires: pip install '.[mount]'") from exc
    with Store(backing) as store:
        operations = CondenseOperations(store)
        options = set(pyfuse3.default_options)
        options.update({"fsname=gravifold", "default_permissions", "nosuid", "nodev"})
        initialized = False
        try:
            pyfuse3.init(operations, str(mountpoint), options)
            initialized = True
            trio.run(pyfuse3.main)
        finally:
            if initialized:
                pyfuse3.close(unmount=True)
            operations.close()
