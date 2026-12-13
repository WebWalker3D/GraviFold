# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Transactional namespace and immutable, compressed chunk storage.

The local backing directory is private and trusted. One process owns it at a
time. A durable metadata transaction only references already durable objects.
All public operations are serialized, including callers using multiple threads.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from functools import wraps
import errno
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import tempfile
import threading
import time
from typing import BinaryIO

import zstandard as zstd


FORMAT_VERSION = 1
DEFAULT_CHUNK_SIZE = 256 * 1024
MAX_FILE_SIZE = (1 << 63) - 1
OBJECT_HEADER = struct.Struct(">4sBI")
OBJECT_MAGIC = b"CFS1"
INLINE_OBJECT_MAX = 2048
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
PROVENANCE = b"user.condensefs.provenance"


class CorruptionError(OSError):
    def __init__(self, message: str):
        super().__init__(errno.EIO, message)


def _locked(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._mutex:
            if self._closed:
                raise OSError(errno.EBADF, "Store is closed")
            return method(self, *args, **kwargs)
    return wrapper


def _fsync_dir(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_parameters(chunk_size, level):
    if (not isinstance(chunk_size, int) or chunk_size < 4096
            or chunk_size > 4 * 1024 * 1024 or chunk_size & (chunk_size - 1)):
        raise ValueError("chunk_size must be a power of two from 4096 to 4194304")
    if not isinstance(level, int) or not 1 <= level <= 19:
        raise ValueError("Zstandard level must be between 1 and 19")


SCHEMA = """
CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE nodes (
    ino INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('file','dir','symlink')),
    mode INTEGER NOT NULL, uid INTEGER NOT NULL, gid INTEGER NOT NULL,
    nlink INTEGER NOT NULL CHECK(nlink >= 0),
    size INTEGER NOT NULL CHECK(size >= 0),
    atime_ns INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
    parent INTEGER, target BLOB
);
CREATE TABLE entries (
    cookie INTEGER PRIMARY KEY AUTOINCREMENT,
    parent INTEGER NOT NULL REFERENCES nodes(ino),
    name BLOB NOT NULL,
    ino INTEGER NOT NULL REFERENCES nodes(ino),
    UNIQUE(parent,name)
);
CREATE INDEX entries_ino ON entries(ino);
CREATE TABLE chunks (
    ino INTEGER NOT NULL REFERENCES nodes(ino) ON DELETE CASCADE,
    idx INTEGER NOT NULL CHECK(idx >= 0),
    digest TEXT NOT NULL,
    PRIMARY KEY(ino,idx)
);
CREATE INDEX chunks_digest ON chunks(digest);
CREATE TABLE small_objects (
    digest TEXT PRIMARY KEY,
    payload BLOB NOT NULL
) WITHOUT ROWID;
CREATE TABLE xattrs (
    ino INTEGER NOT NULL REFERENCES nodes(ino) ON DELETE CASCADE,
    name BLOB NOT NULL, value BLOB NOT NULL,
    PRIMARY KEY(ino,name)
);
"""


class Store:
    """A private compressed store. Open with a context manager; close explicitly."""

    @classmethod
    def initialize(cls, path, chunk_size=DEFAULT_CHUNK_SIZE, level=9):
        _check_parameters(chunk_size, level)
        root = Path(path).absolute()
        if root.is_symlink():
            raise OSError(errno.ELOOP, "Store root must not be a symlink")
        root.mkdir(mode=0o700, parents=False, exist_ok=True)
        if any(root.iterdir()):
            raise OSError(errno.EEXIST, "Initialize requires an empty directory", str(root))
        os.chmod(root, 0o700)
        # O_EXCL makes simultaneous initializers fail before touching metadata.
        fd = os.open(root / "store.lock", os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (root / "objects").mkdir(mode=0o700)
            (root / "tmp").mkdir(mode=0o700)
            dbfd = os.open(root / "metadata.sqlite3", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(dbfd)
            db = sqlite3.connect(root / "metadata.sqlite3", isolation_level=None)
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(SCHEMA)
                db.execute("BEGIN IMMEDIATE")
                db.executemany("INSERT INTO config VALUES (?,?)", [
                    ("format", str(FORMAT_VERSION)), ("chunk_size", str(chunk_size)),
                    ("level", str(level)), ("owner_uid", str(os.getuid())),
                ])
                now = time.time_ns()
                db.execute("""INSERT INTO nodes
                    (ino,kind,mode,uid,gid,nlink,size,atime_ns,mtime_ns,ctime_ns,parent)
                    VALUES (1,'dir',?,?,?,1,0,?,?,?,1)""",
                    (stat.S_IFDIR | 0o755, os.getuid(), os.getgid(), now, now, now))
                db.commit()
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                db.close()
            _fsync_dir(root / "objects")
            _fsync_dir(root / "tmp")
            _fsync_dir(root)
            _fsync_dir(root.parent)
        finally:
            os.close(fd)

    def __init__(self, path):
        self.path = Path(path).absolute()
        self._mutex = threading.RLock()
        self._closed = False
        self._pins = Counter()
        self._handles = {}
        self._next_handle = 1
        self.db = None
        self._lockfd = None
        rootstat = self.path.lstat()
        if not stat.S_ISDIR(rootstat.st_mode):
            raise OSError(errno.ENOTDIR, "Store root must be a real directory")
        if rootstat.st_uid != os.getuid() or rootstat.st_mode & 0o077:
            raise OSError(errno.EACCES, "Store must be owned by the caller and private (mode 0700)")
        for name in ("objects", "tmp"):
            if not stat.S_ISDIR((self.path / name).lstat().st_mode):
                raise CorruptionError(f"Invalid {name} directory")
        for name in ("store.lock", "metadata.sqlite3"):
            if not stat.S_ISREG((self.path / name).lstat().st_mode):
                raise CorruptionError(f"Invalid {name}")
        try:
            self._lockfd = os.open(self.path / "store.lock", os.O_RDWR | os.O_NOFOLLOW)
            try:
                fcntl.flock(self._lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OSError(errno.EBUSY, "Store is already open; unmount before CLI operations") from exc
            self.db = sqlite3.connect(self.path / "metadata.sqlite3", isolation_level=None,
                                      check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("PRAGMA foreign_keys=ON")
            config = dict(self.db.execute("SELECT key,value FROM config"))
            if int(config.get("format", -1)) != FORMAT_VERSION:
                raise OSError(errno.EINVAL, "Unsupported store format")
            if int(config["owner_uid"]) != os.getuid():
                raise OSError(errno.EACCES, "This store belongs to a different user")
            self.chunk_size = int(config["chunk_size"])
            self.level = int(config["level"])
            _check_parameters(self.chunk_size, self.level)
            self._compressor = zstd.ZstdCompressor(level=self.level, write_checksum=True)
            self._decompressor = zstd.ZstdDecompressor(max_window_size=max(1024, self.chunk_size // 1024))
            # Kernel and process handles cannot survive a daemon restart.
            with self._transaction():
                self.db.execute("DELETE FROM nodes WHERE nlink=0")
            for entry in (self.path / "tmp").iterdir():
                if entry.is_file() and not entry.is_symlink():
                    entry.unlink()
            _fsync_dir(self.path / "tmp")
        except BaseException:
            if self.db is not None:
                self.db.close()
            if self._lockfd is not None:
                os.close(self._lockfd)
            self._closed = True
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        with self._mutex:
            if self._closed:
                return
            try:
                self._handles.clear()
                self._pins.clear()
                with self._transaction():
                    self.db.execute("DELETE FROM nodes WHERE nlink=0")
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                self.db.close()
                os.close(self._lockfd)
                self._closed = True

    @contextmanager
    def _transaction(self):
        # Nested helpers share one outer atomic operation.
        if self.db.in_transaction:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _node(self, ino):
        node = self.db.execute("SELECT * FROM nodes WHERE ino=?", (ino,)).fetchone()
        if node is None:
            raise OSError(errno.ENOENT, "Inode does not exist")
        return node

    def _dir(self, ino, *, modifying=False):
        node = self._node(ino)
        if node["kind"] != "dir":
            raise OSError(errno.ENOTDIR, "Expected a directory")
        if modifying and node["nlink"] == 0:
            raise OSError(errno.ENOENT, "Directory has been removed")
        return node

    def _file(self, ino):
        node = self._node(ino)
        if node["kind"] != "file":
            raise OSError(errno.EISDIR if node["kind"] == "dir" else errno.ELOOP,
                          "Expected a regular file")
        return node

    @staticmethod
    def _name(name):
        if not isinstance(name, bytes):
            raise TypeError("Directory entry names must be bytes")
        if not name or name in (b".", b"..") or b"/" in name or b"\0" in name:
            raise OSError(errno.EINVAL, "Invalid directory entry name")
        if len(name) > 255:
            raise OSError(errno.ENAMETOOLONG, "Name exceeds 255 bytes")

    def _touch(self, ino, *, modified=True):
        now = time.time_ns()
        if modified:
            self.db.execute("UPDATE nodes SET mtime_ns=?,ctime_ns=? WHERE ino=?", (now, now, ino))
        else:
            self.db.execute("UPDATE nodes SET ctime_ns=? WHERE ino=?", (now, ino))

    def _invalidate_provenance(self, ino):
        # A later exact write is not represented as an unchanged transcoded image.
        self.db.execute("DELETE FROM xattrs WHERE ino=? AND name=?", (ino, PROVENANCE))

    def _object_path(self, digest):
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise CorruptionError("Invalid object digest in metadata")
        return self.path / "objects" / digest[:2] / digest[2:]

    def _decode_object(self, digest, serialized):
        """Validate the same framing and content regardless of storage tier."""
        if (not isinstance(serialized, bytes)
                or not OBJECT_HEADER.size < len(serialized) <= self.chunk_size + OBJECT_HEADER.size):
            raise CorruptionError(f"Invalid object size: {digest}")
        magic, codec, length = OBJECT_HEADER.unpack(serialized[:OBJECT_HEADER.size])
        if magic != OBJECT_MAGIC or codec not in (0, 1) or not 1 <= length <= self.chunk_size:
            raise CorruptionError(f"Invalid object header: {digest}")
        payload = serialized[OBJECT_HEADER.size:]
        if codec == 0:
            raw = payload
        else:
            # max_output_size alone does not bound frames with advertised sizes.
            advertised = zstd.frame_content_size(payload)
            if advertised != length:
                raise CorruptionError(f"Invalid Zstd content size: {digest}")
            raw = self._decompressor.decompress(payload, max_output_size=self.chunk_size,
                                                allow_extra_data=False)
        if (len(raw) != length or not raw or raw[-1] == 0
                or hashlib.sha256(raw).hexdigest() != digest):
            raise CorruptionError(f"Object checksum or length mismatch: {digest}")
        return raw

    def _get_object(self, digest):
        path = self._object_path(digest)
        try:
            inline = self.db.execute("SELECT payload FROM small_objects WHERE digest=?", (digest,)).fetchone()
            if inline is not None:
                serialized = inline[0]
                if not isinstance(serialized, bytes) or len(serialized) > INLINE_OBJECT_MAX:
                    raise CorruptionError(f"Invalid inline object: {digest}")
            else:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(info.st_mode)
                            or not OBJECT_HEADER.size < info.st_size <= self.chunk_size + OBJECT_HEADER.size):
                        raise CorruptionError(f"Invalid object size: {digest}")
                    serialized = stream.read(self.chunk_size + OBJECT_HEADER.size + 1)
            return self._decode_object(digest, serialized)
        except CorruptionError:
            raise
        except (OSError, ValueError, zstd.ZstdError, struct.error) as exc:
            raise CorruptionError(f"Cannot read object {digest}: {exc}") from exc

    def _put_object(self, data: bytes):
        if not self.db.in_transaction:
            raise RuntimeError("Object writes require an enclosing metadata transaction")
        raw = bytes(data).rstrip(b"\0")
        if not raw:
            return None
        if len(raw) > self.chunk_size:
            raise ValueError("Object exceeds chunk size")
        digest = hashlib.sha256(raw).hexdigest()
        target = self._object_path(digest)
        inline = self.db.execute("SELECT 1 FROM small_objects WHERE digest=?", (digest,)).fetchone()
        if inline is not None or target.exists() or target.is_symlink():
            if self._get_object(digest) != raw:
                raise CorruptionError("Digest collision")
            return digest
        compressed = self._compressor.compress(raw)
        codec, payload = (1, compressed) if len(compressed) < len(raw) else (0, raw)
        serialized = OBJECT_HEADER.pack(OBJECT_MAGIC, codec, len(raw)) + payload
        if len(serialized) <= INLINE_OBJECT_MAX:
            # Packed objects and references become durable in the same SQLite
            # transaction, avoiding a backing allocation for every tiny object.
            self.db.execute("INSERT INTO small_objects VALUES (?,?)", (digest, serialized))
            return digest
        if not target.parent.exists():
            target.parent.mkdir(mode=0o700)
            _fsync_dir(self.path / "objects")
        elif target.parent.is_symlink():
            raise CorruptionError("Object shard is a symlink")
        fd, tempname = tempfile.mkstemp(prefix="object-", dir=self.path / "tmp")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(serialized)
                stream.flush()
                os.fsync(stream.fileno())
            # Hard-link publication never overwrites an existing object.
            os.link(tempname, target, follow_symlinks=False)
            _fsync_dir(target.parent)
        finally:
            os.unlink(tempname)
        return digest

    def _chunk(self, ino, index):
        row = self.db.execute("SELECT digest FROM chunks WHERE ino=? AND idx=?", (ino, index)).fetchone()
        raw = b"" if row is None else self._get_object(row[0])
        return raw.ljust(self.chunk_size, b"\0")

    def _set_chunk(self, ino, index, data):
        digest = self._put_object(data)
        if digest is None:
            self.db.execute("DELETE FROM chunks WHERE ino=? AND idx=?", (ino, index))
        else:
            self.db.execute("INSERT INTO chunks VALUES (?,?,?) ON CONFLICT(ino,idx) DO UPDATE SET digest=excluded.digest",
                            (ino, index, digest))

    @_locked
    def getattr(self, ino):
        node = self._node(ino)
        result = {key: node[key] for key in ("ino", "mode", "uid", "gid", "nlink", "size",
                                            "atime_ns", "mtime_ns", "ctime_ns")}
        if node["kind"] == "dir":
            subdirs = self.db.execute("""SELECT count(*) FROM entries e JOIN nodes n ON n.ino=e.ino
                WHERE e.parent=? AND n.kind='dir'""", (ino,)).fetchone()[0]
            result["nlink"] = 0 if node["nlink"] == 0 else 2 + subdirs
        # Shared objects count once per occurrence. Packed object bytes are
        # apportioned in 512-byte units; database page costs are not attributable
        # precisely per inode. Global physical allocation is reported by stats().
        allocated = 0
        for (digest,) in self.db.execute("SELECT digest FROM chunks WHERE ino=?", (ino,)):
            inline = self.db.execute("SELECT length(payload) FROM small_objects WHERE digest=?", (digest,)).fetchone()
            if inline is not None:
                allocated += (inline[0] + 511) // 512
                continue
            try:
                allocated += self._object_path(digest).lstat().st_blocks
            except FileNotFoundError as exc:
                raise CorruptionError(f"Missing object: {digest}") from exc
        result["blocks"] = allocated
        return result

    @_locked
    def lookup(self, parent, name):
        node = self._dir(parent)
        if name == b".":
            return parent
        if name == b"..":
            target = node["parent"] or 1
            self._node(target)
            return target
        self._name(name)
        row = self.db.execute("SELECT ino FROM entries WHERE parent=? AND name=?", (parent, name)).fetchone()
        if row is None:
            raise OSError(errno.ENOENT, "Entry does not exist", os.fsdecode(name))
        return row[0]

    @_locked
    def readdir(self, parent):
        self._dir(parent)
        return [tuple(row) for row in self.db.execute(
            "SELECT cookie,name,ino FROM entries WHERE parent=? ORDER BY cookie", (parent,))]

    def _new(self, parent, name, mode, kind, target=None):
        self._dir(parent, modifying=True)
        self._name(name)
        if self.db.execute("SELECT 1 FROM entries WHERE parent=? AND name=?", (parent, name)).fetchone():
            raise OSError(errno.EEXIST, "Destination exists", os.fsdecode(name))
        now = time.time_ns()
        kindbits = {"file": stat.S_IFREG, "dir": stat.S_IFDIR, "symlink": stat.S_IFLNK}[kind]
        mode = kindbits | (mode & 0o777)  # set-id/sticky semantics are outside v0.1.
        row = self.db.execute("""INSERT INTO nodes
            (kind,mode,uid,gid,nlink,size,atime_ns,mtime_ns,ctime_ns,parent,target)
            VALUES (?,?,?,?,1,?,?,?,?,?,?)""", (kind, mode, os.getuid(), os.getgid(),
                len(target) if target is not None else 0, now, now, now,
                parent if kind == "dir" else None, target))
        ino = row.lastrowid
        self.db.execute("INSERT INTO entries(parent,name,ino) VALUES (?,?,?)", (parent, name, ino))
        self._touch(parent)
        return ino

    @_locked
    def create(self, parent, name, mode=0o644):
        with self._transaction():
            return self._new(parent, name, mode, "file")

    @_locked
    def mkdir(self, parent, name, mode=0o755):
        with self._transaction():
            return self._new(parent, name, mode, "dir")

    @_locked
    def symlink(self, parent, name, target):
        if not isinstance(target, bytes) or not target or b"\0" in target:
            raise OSError(errno.EINVAL, "Invalid symlink target")
        if len(target) > 4095:
            raise OSError(errno.ENAMETOOLONG, "Symlink target is too long")
        with self._transaction():
            return self._new(parent, name, 0o777, "symlink", target)

    @_locked
    def readlink(self, ino):
        node = self._node(ino)
        if node["kind"] != "symlink":
            raise OSError(errno.EINVAL, "Not a symlink")
        return node["target"]

    @_locked
    def link(self, ino, parent, name):
        with self._transaction():
            node = self._node(ino)
            self._dir(parent, modifying=True)
            self._name(name)
            if node["kind"] == "dir":
                raise OSError(errno.EPERM, "Directory hard links are not supported")
            if node["nlink"] == 0:
                raise OSError(errno.ENOENT, "Cannot relink a removed inode")
            if self.db.execute("SELECT 1 FROM entries WHERE parent=? AND name=?", (parent, name)).fetchone():
                raise OSError(errno.EEXIST, "Destination exists")
            self.db.execute("INSERT INTO entries(parent,name,ino) VALUES (?,?,?)", (parent, name, ino))
            self.db.execute("UPDATE nodes SET nlink=nlink+1 WHERE ino=?", (ino,))
            self._touch(ino, modified=False)
            self._touch(parent)

    def _maybe_delete(self, ino):
        node = self.db.execute("SELECT nlink FROM nodes WHERE ino=?", (ino,)).fetchone()
        if node is not None and node[0] == 0 and self._pins[ino] == 0:
            self.db.execute("DELETE FROM nodes WHERE ino=?", (ino,))

    def _remove(self, parent, name, directory):
        self._dir(parent, modifying=True)
        self._name(name)
        ino = self.lookup(parent, name)
        node = self._node(ino)
        if directory and node["kind"] != "dir":
            raise OSError(errno.ENOTDIR, "Not a directory")
        if not directory and node["kind"] == "dir":
            raise OSError(errno.EISDIR, "Is a directory")
        if directory and self.db.execute("SELECT 1 FROM entries WHERE parent=?", (ino,)).fetchone():
            raise OSError(errno.ENOTEMPTY, "Directory is not empty")
        self.db.execute("DELETE FROM entries WHERE parent=? AND name=?", (parent, name))
        self.db.execute("UPDATE nodes SET nlink=nlink-1 WHERE ino=?", (ino,))
        self._touch(ino, modified=False)
        self._touch(parent)
        self._maybe_delete(ino)

    @_locked
    def unlink(self, parent, name):
        with self._transaction():
            self._remove(parent, name, False)

    @_locked
    def rmdir(self, parent, name):
        with self._transaction():
            self._remove(parent, name, True)

    @_locked
    def rename(self, old_parent, old_name, new_parent, new_name, noreplace=False):
        with self._transaction():
            self._dir(old_parent, modifying=True)
            self._dir(new_parent, modifying=True)
            self._name(old_name)
            self._name(new_name)
            ino = self.lookup(old_parent, old_name)
            node = self._node(ino)
            existing = self.db.execute("SELECT ino FROM entries WHERE parent=? AND name=?", (new_parent, new_name)).fetchone()
            if existing is not None and noreplace:
                raise OSError(errno.EEXIST, "Destination exists")
            if existing is not None and existing[0] == ino:
                return
            if node["kind"] == "dir":
                cursor, visited = new_parent, set()
                while cursor != 1:
                    if cursor == ino:
                        raise OSError(errno.EINVAL, "Cannot move directory inside itself")
                    if cursor in visited:
                        raise CorruptionError("Directory parent cycle")
                    visited.add(cursor)
                    cursor = self._dir(cursor)["parent"]
                if new_parent == ino:
                    raise OSError(errno.EINVAL, "Cannot move directory inside itself")
            if existing is not None:
                dest = self._node(existing[0])
                if node["kind"] == "dir" and dest["kind"] != "dir":
                    raise OSError(errno.ENOTDIR, "Directory cannot replace non-directory")
                if node["kind"] != "dir" and dest["kind"] == "dir":
                    raise OSError(errno.EISDIR, "Non-directory cannot replace directory")
                self._remove(new_parent, new_name, dest["kind"] == "dir")
            self.db.execute("UPDATE entries SET parent=?,name=? WHERE parent=? AND name=?",
                            (new_parent, new_name, old_parent, old_name))
            if node["kind"] == "dir":
                self.db.execute("UPDATE nodes SET parent=? WHERE ino=?", (new_parent, ino))
            self._touch(old_parent)
            self._touch(new_parent)
            self._touch(ino, modified=False)

    @_locked
    def pin(self, ino, count=1):
        if count < 1:
            raise ValueError("pin count must be positive")
        self._node(ino)
        self._pins[ino] += count

    @_locked
    def unpin(self, ino, count=1):
        if count < 1 or count > self._pins[ino]:
            raise ValueError("unbalanced inode reference")
        self._pins[ino] -= count
        if not self._pins[ino]:
            del self._pins[ino]
            with self._transaction():
                self._maybe_delete(ino)

    @_locked
    def open(self, ino, flags):
        self._file(ino)
        access = flags & os.O_ACCMODE
        if access not in (os.O_RDONLY, os.O_WRONLY, os.O_RDWR):
            raise OSError(errno.EINVAL, "Invalid open access mode")
        if flags & os.O_TRUNC:
            if access == os.O_RDONLY:
                raise OSError(errno.EACCES, "Truncation needs a writable handle")
            self.setattr(ino, size=0)
        handle = self._next_handle
        self._next_handle += 1
        self._handles[handle] = (ino, flags)
        self.pin(ino)
        return handle

    def _handle(self, fh):
        try:
            return self._handles[fh]
        except KeyError:
            raise OSError(errno.EBADF, "Unknown file handle") from None

    @_locked
    def release(self, fh):
        ino, _ = self._handle(fh)
        del self._handles[fh]
        self.unpin(ino)

    @_locked
    def read(self, fh, offset, size):
        ino, flags = self._handle(fh)
        if flags & os.O_ACCMODE == os.O_WRONLY:
            raise OSError(errno.EBADF, "Handle is write-only")
        if offset < 0 or size < 0:
            raise OSError(errno.EINVAL, "Negative read range")
        node = self._file(ino)
        end = min(node["size"], offset + size)
        if end <= offset:
            return b""
        parts = []
        position = offset
        while position < end:
            index, within = divmod(position, self.chunk_size)
            count = min(end - position, self.chunk_size - within)
            parts.append(self._chunk(ino, index)[within:within + count])
            position += count
        return b"".join(parts)

    @_locked
    def write(self, fh, offset, data):
        ino, flags = self._handle(fh)
        if flags & os.O_ACCMODE == os.O_RDONLY:
            raise OSError(errno.EBADF, "Handle is read-only")
        if offset < 0:
            raise OSError(errno.EINVAL, "Negative write offset")
        data = bytes(data)
        if not data:
            return 0
        with self._transaction():
            node = self._file(ino)
            if flags & os.O_APPEND:
                offset = node["size"]
            if offset + len(data) > MAX_FILE_SIZE:
                raise OSError(errno.EFBIG, "File exceeds maximum logical size")
            consumed = 0
            while consumed < len(data):
                index, within = divmod(offset + consumed, self.chunk_size)
                count = min(len(data) - consumed, self.chunk_size - within)
                block = bytearray(self._chunk(ino, index))
                block[within:within + count] = data[consumed:consumed + count]
                self._set_chunk(ino, index, block)
                consumed += count
            self.db.execute("UPDATE nodes SET size=max(size,?) WHERE ino=?", (offset + len(data), ino))
            self._invalidate_provenance(ino)
            self._touch(ino)
        return len(data)

    def _truncate(self, ino, size):
        if not isinstance(size, int) or size < 0:
            raise OSError(errno.EINVAL, "Invalid file size")
        if size > MAX_FILE_SIZE:
            raise OSError(errno.EFBIG, "File exceeds maximum logical size")
        node = self._file(ino)
        if size < node["size"]:
            index, within = divmod(size, self.chunk_size)
            if within:
                self._set_chunk(ino, index, self._chunk(ino, index)[:within])
                index += 1
            self.db.execute("DELETE FROM chunks WHERE ino=? AND idx>=?", (ino, index))
        self.db.execute("UPDATE nodes SET size=? WHERE ino=?", (size, ino))
        if size != node["size"]:
            self._invalidate_provenance(ino)
            self._touch(ino)

    @_locked
    def setattr(self, ino, *, mode=None, uid=None, gid=None, size=None,
                atime_ns=None, mtime_ns=None):
        with self._transaction():
            node = self._node(ino)
            if uid is not None and uid != node["uid"] or gid is not None and gid != node["gid"]:
                raise OSError(errno.EPERM, "Ownership changes are outside this single-user filesystem")
            if mode is not None:
                if mode & 0o7000:
                    raise OSError(errno.EOPNOTSUPP, "Set-id and sticky modes are unsupported")
                self.db.execute("UPDATE nodes SET mode=? WHERE ino=?",
                                (stat.S_IFMT(node["mode"]) | (mode & 0o777), ino))
            if size is not None:
                self._truncate(ino, size)
            for key, value in (("atime_ns", atime_ns), ("mtime_ns", mtime_ns)):
                if value is not None:
                    if not isinstance(value, int) or not -(1 << 63) <= value < (1 << 63):
                        raise OSError(errno.EINVAL, "Timestamp out of range")
                    self.db.execute(f"UPDATE nodes SET {key}=? WHERE ino=?", (value, ino))
            self._touch(ino, modified=False)
        return self.getattr(ino)

    @_locked
    def fsync(self, fh=None):
        if fh is not None:
            self._handle(fh)
        # Each transaction already commits synchronously. A full checkpoint also
        # transfers committed WAL pages to the main database for offline tooling.
        result = self.db.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
        if result[0]:
            raise OSError(errno.EBUSY, "SQLite checkpoint is busy")
        _fsync_dir(self.path)

    @staticmethod
    def _xattr_name(name, *, writing=False):
        if not isinstance(name, bytes) or not name or b"\0" in name or len(name) > 255:
            raise OSError(errno.EINVAL, "Invalid xattr name")
        if writing and (not name.startswith(b"user.") or name.startswith(b"user.condensefs.")):
            raise OSError(errno.EPERM, "Only nonreserved user.* attributes are writable")

    @_locked
    def getxattr(self, ino, name):
        self._node(ino)
        self._xattr_name(name)
        row = self.db.execute("SELECT value FROM xattrs WHERE ino=? AND name=?", (ino, name)).fetchone()
        if row is None:
            raise OSError(errno.ENODATA, "Attribute does not exist")
        return row[0]

    @_locked
    def listxattr(self, ino):
        self._node(ino)
        return [row[0] for row in self.db.execute("SELECT name FROM xattrs WHERE ino=? ORDER BY name", (ino,))]

    @_locked
    def setxattr(self, ino, name, value):
        self._xattr_name(name, writing=True)
        if not isinstance(value, bytes) or len(value) > 65536:
            raise OSError(errno.E2BIG, "Attribute value must be bytes, at most 64 KiB")
        with self._transaction():
            self._node(ino)
            self.db.execute("INSERT INTO xattrs VALUES (?,?,?) ON CONFLICT(ino,name) DO UPDATE SET value=excluded.value",
                            (ino, name, value))
            self._touch(ino, modified=False)

    @_locked
    def removexattr(self, ino, name):
        self._xattr_name(name, writing=True)
        with self._transaction():
            self.getxattr(ino, name)
            self.db.execute("DELETE FROM xattrs WHERE ino=? AND name=?", (ino, name))
            self._touch(ino, modified=False)

    @staticmethod
    def _parts(path):
        raw = os.fsencode(path)
        if b"\0" in raw:
            raise OSError(errno.EINVAL, "NUL in path")
        parts = [part for part in raw.split(b"/") if part not in (b"", b".")]
        if b".." in parts:
            raise OSError(errno.EINVAL, "CLI paths must not contain ..")
        return parts

    @_locked
    def resolve(self, path):
        ino = 1
        for name in self._parts(path):
            ino = self.lookup(ino, name)
        return ino

    @_locked
    def resolve_parent(self, path):
        parts = self._parts(path)
        if not parts:
            raise OSError(errno.EBUSY, "Operation cannot target the root")
        self._name(parts[-1])
        ino = 1
        for part in parts[:-1]:
            ino = self.lookup(ino, part)
        self._dir(ino, modifying=True)
        return ino, parts[-1]

    @_locked
    def makedirs(self, path):
        ino = 1
        with self._transaction():
            for part in self._parts(path):
                try:
                    child = self.lookup(ino, part)
                except OSError as exc:
                    if exc.errno != errno.ENOENT:
                        raise
                    child = self._new(ino, part, 0o755, "dir")
                self._dir(child, modifying=True)
                ino = child
        return ino

    @_locked
    def import_stream(self, stream: BinaryIO, destination, *, parents=False, metadata=None, mode=0o644):
        with self._transaction():
            parts = self._parts(destination)
            if parents and len(parts) > 1:
                self.makedirs(b"/".join(parts[:-1]))
            parent, name = self.resolve_parent(destination)
            ino = self._new(parent, name, mode, "file")
            hasher = hashlib.sha256()
            size, index = 0, 0
            while True:
                # read() can return short data before EOF (pipes/custom streams).
                block = bytearray()
                while len(block) < self.chunk_size:
                    part = stream.read(self.chunk_size - len(block))
                    if not part:
                        break
                    block.extend(part)
                if not block:
                    break
                size += len(block)
                if size > MAX_FILE_SIZE:
                    raise OSError(errno.EFBIG, "File exceeds maximum logical size")
                hasher.update(block)
                self._set_chunk(ino, index, block)
                index += 1
            self.db.execute("UPDATE nodes SET size=? WHERE ino=?", (size, ino))
            if metadata is not None:
                encoded = json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8")
                if len(encoded) > 65536:
                    raise OSError(errno.E2BIG, "Provenance exceeds 64 KiB")
                self.db.execute("INSERT INTO xattrs VALUES (?,?,?)", (ino, PROVENANCE, encoded))
            return {"inode": ino, "path": os.fsdecode(destination), "bytes": size,
                    "sha256": hasher.hexdigest()}

    @_locked
    def import_file(self, source, destination, *, parents=False, metadata=None):
        # Open nonblocking so a FIFO cannot stall before regular-file validation.
        fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError(errno.EINVAL, "Import source must be a regular file")
            return self.import_stream(stream, destination, parents=parents,
                                      metadata=metadata, mode=stat.S_IMODE(info.st_mode))

    @_locked
    def export_file(self, source, destination):
        ino = self.resolve(source)
        node = self._file(ino)
        outpath = Path(destination).absolute()
        # Export must not write into this store, which is a private implementation.
        if outpath.resolve().is_relative_to(self.path.resolve()):
            raise OSError(errno.EINVAL, "Export destination cannot be inside the store")
        fh = self.open(ino, os.O_RDONLY)
        tempname = None
        try:
            fd, tempname = tempfile.mkstemp(prefix=".gravifold-export-", dir=outpath.parent)
            hasher, offset = hashlib.sha256(), 0
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), node["mode"] & 0o777)
                while offset < node["size"]:
                    data = self.read(fh, offset, min(self.chunk_size, node["size"] - offset))
                    stream.write(data)
                    hasher.update(data)
                    offset += len(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(tempname, outpath, follow_symlinks=False)
            _fsync_dir(outpath.parent)
            return {"path": str(destination), "bytes": offset, "sha256": hasher.hexdigest()}
        finally:
            if tempname is not None:
                os.unlink(tempname)
            self.release(fh)

    def _disk_objects(self):
        objects = {}
        root = self.path / "objects"
        for shard in root.iterdir():
            if shard.is_symlink() or not shard.is_dir() or not re.fullmatch("[0-9a-f]{2}", shard.name):
                raise CorruptionError(f"Unexpected entry in objects: {shard.name}")
            for path in shard.iterdir():
                digest = shard.name + path.name
                info = path.lstat()
                if not _DIGEST.fullmatch(digest) or not stat.S_ISREG(info.st_mode):
                    raise CorruptionError(f"Unexpected object: {path.name}")
                objects[digest] = (path, info)
        return objects

    def _inline_objects(self):
        objects = {}
        for digest, size, kind in self.db.execute(
                "SELECT digest,length(payload),typeof(payload) FROM small_objects"):
            if (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                    or kind != "blob" or not OBJECT_HEADER.size < size <= INLINE_OBJECT_MAX):
                raise CorruptionError("Invalid inline object inventory")
            objects[digest] = size
        return objects

    @_locked
    def stats(self):
        refs = set(row[0] for row in self.db.execute("SELECT DISTINCT digest FROM chunks"))
        objects = self._disk_objects()
        inline = self._inline_objects()
        if objects.keys() & inline.keys():
            raise CorruptionError("Objects duplicated across inline and external storage")
        all_digests = objects.keys() | inline.keys()
        absent = refs - all_digests
        if absent:
            raise CorruptionError(f"Missing {len(absent)} referenced object(s)")
        metadata_bytes, apparent, allocated = 0, 0, 0
        for root, dirs, files in os.walk(self.path, followlinks=False):
            info = os.lstat(root)
            allocated += info.st_blocks * 512
            for name in files:
                path = Path(root) / name
                info = path.lstat()
                apparent += info.st_size
                allocated += info.st_blocks * 512
                if path.parent == self.path:
                    metadata_bytes += info.st_size
        return {
            "format_version": FORMAT_VERSION, "chunk_size": self.chunk_size, "zstd_level": self.level,
            "logical_bytes": self.db.execute("SELECT coalesce(sum(size),0) FROM nodes WHERE kind='file' AND nlink>0").fetchone()[0],
            "files": self.db.execute("SELECT count(*) FROM nodes WHERE kind='file' AND nlink>0").fetchone()[0],
            "directories": self.db.execute("SELECT count(*) FROM nodes WHERE kind='dir' AND nlink>0").fetchone()[0],
            "chunk_references": self.db.execute("SELECT count(*) FROM chunks").fetchone()[0],
            "unique_objects": len(refs), "orphan_objects": len(all_digests - refs),
            "inline_objects": len(inline), "external_objects": len(objects),
            "referenced_object_bytes": sum(inline[d] if d in inline else objects[d][1].st_size for d in refs),
            "all_object_bytes": sum(inline.values()) + sum(info.st_size for _, info in objects.values()),
            "inline_object_bytes": sum(inline.values()),
            "external_object_bytes": sum(info.st_size for _, info in objects.values()),
            "metadata_bytes": metadata_bytes, "store_apparent_bytes": apparent,
            "store_allocated_bytes": allocated,
            "accounting_note": "Inline object bytes are already contained in metadata_bytes; object and metadata bytes are not additive. store_allocated_bytes is full host allocation.",
        }

    @_locked
    def fsck(self):
        errors = []
        integrity = [row[0] for row in self.db.execute("PRAGMA integrity_check")]
        if integrity != ["ok"]:
            errors.extend(integrity)
        errors.extend(f"foreign key: {tuple(row)}" for row in self.db.execute("PRAGMA foreign_key_check"))
        nodes = {row["ino"]: row for row in self.db.execute("SELECT * FROM nodes")}
        entries = list(self.db.execute("SELECT * FROM entries"))
        counts = Counter(row["ino"] for row in entries)
        if 1 not in nodes or nodes[1]["kind"] != "dir":
            errors.append("Root inode missing or not a directory")
        kindbits = {"file": stat.S_IFREG, "dir": stat.S_IFDIR, "symlink": stat.S_IFLNK}
        for ino, node in nodes.items():
            expected = counts[ino] + (1 if ino == 1 else 0)
            if expected != node["nlink"]:
                errors.append(f"inode {ino}: link count mismatch")
            if (not isinstance(node["mode"], int)
                    or stat.S_IFMT(node["mode"]) != kindbits.get(node["kind"])):
                errors.append(f"inode {ino}: kind/mode mismatch")
            if node["kind"] == "dir":
                if node["size"] != 0 or node["target"] is not None:
                    errors.append(f"inode {ino}: invalid directory metadata")
                if ino == 1:
                    if node["parent"] != 1 or counts[ino] != 0:
                        errors.append("Root inode has an invalid parent or directory entry")
                elif node["nlink"] > 0:
                    parent = nodes.get(node["parent"])
                    if parent is None or parent["kind"] != "dir" or counts[ino] != 1:
                        errors.append(f"inode {ino}: invalid directory parent/link count")
            elif node["parent"] is not None:
                errors.append(f"inode {ino}: non-directory has parent metadata")
            if node["kind"] == "symlink":
                target = node["target"]
                if (not isinstance(target, bytes) or not target or b"\0" in target
                        or len(target) > 4095 or node["size"] != len(target)):
                    errors.append(f"inode {ino}: invalid symlink metadata")
            elif node["target"] is not None:
                errors.append(f"inode {ino}: unexpected symlink target")
        for entry in entries:
            try:
                self._name(entry["name"])
            except (OSError, TypeError) as exc:
                errors.append(f"entry {entry['cookie']}: {exc}")
            parent = nodes.get(entry["parent"])
            child = nodes.get(entry["ino"])
            if parent is None or parent["kind"] != "dir":
                errors.append(f"entry {entry['cookie']}: invalid parent")
            if child and child["kind"] == "dir" and child["parent"] != entry["parent"]:
                errors.append(f"entry {entry['cookie']}: directory parent mismatch")
        reached, pending = {1}, [1]
        children = {}
        for entry in entries:
            children.setdefault(entry["parent"], []).append(entry["ino"])
        while pending:
            for child in children.get(pending.pop(), []):
                if child not in reached:
                    reached.add(child)
                    pending.append(child)
        for ino, node in nodes.items():
            if node["nlink"] > 0 and ino not in reached:
                errors.append(f"inode {ino}: unreachable linked inode")
        digests, chunk_rows = set(), list(self.db.execute("SELECT * FROM chunks"))
        for row in chunk_rows:
            digests.add(row["digest"])
            node = nodes.get(row["ino"])
            if (node is None or node["kind"] != "file"
                    or row["idx"] * self.chunk_size >= node["size"]):
                errors.append(f"inode {row['ino']}: invalid chunk index/type")
        checked, object_lengths = 0, {}
        for digest in sorted(digests):
            try:
                object_lengths[digest] = len(self._get_object(digest))
                checked += 1
            except OSError as exc:
                errors.append(str(exc))
        for row in chunk_rows:
            node = nodes.get(row["ino"])
            if node is not None and row["digest"] in object_lengths:
                remaining = node["size"] - row["idx"] * self.chunk_size
                if object_lengths[row["digest"]] > remaining:
                    # Canonical objects end in a nonzero byte, so a longer raw
                    # object necessarily holds nonzero data past logical EOF.
                    errors.append(f"inode {row['ino']}: nonzero chunk data beyond logical EOF")
        try:
            objects = self._disk_objects()
            inline = self._inline_objects()
            if objects.keys() & inline.keys():
                errors.append("Objects duplicated across inline and external storage")
            orphans = len((objects.keys() | inline.keys()) - digests)
        except OSError as exc:
            errors.append(str(exc))
            orphans = None
        return {"ok": not errors, "errors": errors, "checked_objects": checked,
                "inodes": len(nodes), "orphan_objects": orphans}

    @_locked
    def gc(self):
        check = self.fsck()
        if not check["ok"]:
            raise CorruptionError("Refusing garbage collection because fsck failed")
        refs = set(row[0] for row in self.db.execute("SELECT DISTINCT digest FROM chunks"))
        objects = self._disk_objects()
        inline = self._inline_objects()
        removed_inline = inline.keys() - refs
        freed_inline = sum(inline[digest] for digest in removed_inline)
        with self._transaction():
            self.db.executemany("DELETE FROM small_objects WHERE digest=?", ((digest,) for digest in removed_inline))
        removed_external, freed_external, touched = 0, 0, set()
        for digest, (path, info) in objects.items():
            if digest not in refs:
                path.unlink()
                removed_external += 1
                freed_external += info.st_size
                touched.add(path.parent)
        for parent in touched:
            _fsync_dir(parent)
        return {
            "removed_objects": len(removed_inline) + removed_external,
            "freed_object_bytes": freed_inline + freed_external,
            "removed_inline_objects": len(removed_inline),
            "removed_external_objects": removed_external,
            "freed_inline_payload_bytes": freed_inline,
            "freed_external_object_bytes": freed_external,
            "space_note": "Freed inline payload makes SQLite pages reusable; no automatic VACUUM or immediate database shrink is performed.",
        }
