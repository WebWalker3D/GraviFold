# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Adapter contract tests using a fake pyfuse3 transport and the real Store.

These never mount or exercise a kernel. Run tools/mount_smoke.py separately on
a Linux host exposing /dev/fuse to test the actual mounted filesystem.
"""

import errno
import importlib.util
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from gravifold.store import Store


class FuseError(Exception):
    def __init__(self, error):
        self.errno = error


class Attributes:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class Token:
    def __init__(self, capacity=1000):
        self.capacity = capacity
        self.rows = []


def reply(token, name, attr, cookie):
    if len(token.rows) >= token.capacity:
        return False
    token.rows.append((name, attr, cookie))
    return True


def load_adapter():
    fake = types.ModuleType("pyfuse3")
    fake.Operations = object
    fake.FUSEError = FuseError
    fake.EntryAttributes = Attributes
    fake.FileInfo = Attributes
    fake.StatvfsData = Attributes
    fake.RENAME_NOREPLACE = 1
    fake.RENAME_EXCHANGE = 2
    fake.readdir_reply = reply
    path = Path(__file__).resolve().parents[1] / "gravifold" / "fuse.py"
    spec = importlib.util.spec_from_file_location("gravifold._contract_fuse", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict("sys.modules", {"pyfuse3": fake}):
        spec.loader.exec_module(module)
    return module


ADAPTER = load_adapter()


class AdapterContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "store"
        Store.initialize(self.path, chunk_size=4096)
        self.store = Store(self.path)
        self.operations = ADAPTER.CondenseOperations(self.store)
        self.context = Attributes(umask=0o022, uid=os.getuid(), gid=os.getgid())

    def tearDown(self):
        self.operations.close()
        self.store.close()
        self.temporary.cleanup()

    async def test_callback_write_read_and_unlink_open_lifetime(self):
        info, attr = await self.operations.create(1, b"file", 0o666, os.O_RDWR, self.context)
        self.assertTrue(info.direct_io)
        self.assertFalse(self.operations.enable_writeback_cache)
        self.assertEqual(attr.st_mode & 0o777, 0o644)
        expected = os.urandom(9000)
        self.assertEqual(await self.operations.write(info.fh, 0, expected), len(expected))
        await self.operations.fsync(info.fh, False)
        await self.operations.unlink(1, b"file")
        self.assertEqual(await self.operations.read(info.fh, 0, 20000), expected)
        await self.operations.release(info.fh)
        self.assertEqual((await self.operations.getattr(attr.st_ino)).st_nlink, 0)
        await self.operations.forget([(attr.st_ino, 1)])
        with self.assertRaises(FuseError) as caught:
            await self.operations.getattr(attr.st_ino)
        self.assertEqual(caught.exception.errno, errno.ENOENT)

    async def test_readdir_continuation_and_lookup_pinning(self):
        first = self.store.create(1, b"a")
        second = self.store.create(1, b"b")
        third = self.store.create(1, b"c")
        directory = await self.operations.opendir(1)
        token = Token(capacity=1)
        await self.operations.readdir(directory, 0, token)
        self.assertEqual([row[0] for row in token.rows], [b"a"])
        cookie = token.rows[0][2]
        self.store.unlink(1, b"a")
        self.assertEqual(self.store.getattr(first)["nlink"], 0)
        next_token = Token()
        await self.operations.readdir(directory, cookie, next_token)
        self.assertEqual([row[0] for row in next_token.rows], [b"b", b"c"])
        self.assertEqual(set(self.operations._lookups), {first, second, third})
        await self.operations.forget([(first, 1), (second, 1), (third, 1)])
        await self.operations.releasedir(directory)

    async def test_rename_noreplace_and_unsupported_exchange(self):
        self.store.create(1, b"a")
        self.store.create(1, b"b")
        with self.assertRaises(FuseError) as caught:
            await self.operations.rename(1, b"a", 1, b"b", 1)
        self.assertEqual(caught.exception.errno, errno.EEXIST)
        with self.assertRaises(FuseError) as caught:
            await self.operations.rename(1, b"a", 1, b"b", 2)
        self.assertEqual(caught.exception.errno, errno.EOPNOTSUPP)

    async def test_setattr_links_and_xattrs(self):
        info, attr = await self.operations.create(1, b"file", 0o600, os.O_RDWR)
        await self.operations.write(info.fh, 0, b"hello")
        fields = Attributes(update_size=True, update_mtime=True)
        result = await self.operations.setattr(attr.st_ino,
                    Attributes(st_size=50, st_mtime_ns=123456789), fields, info.fh)
        self.assertEqual(result.st_size, 50)
        self.assertEqual(result.st_mtime_ns, 123456789)
        self.assertEqual(await self.operations.read(info.fh, 0, 100), b"hello" + b"\0" * 45)
        linked = await self.operations.link(attr.st_ino, 1, b"second")
        self.assertEqual(linked.st_nlink, 2)
        await self.operations.setxattr(attr.st_ino, b"user.test", b"value")
        self.assertEqual(await self.operations.getxattr(attr.st_ino, b"user.test"), b"value")
        await self.operations.release(info.fh)

    async def test_errno_boundary_and_directory_handles(self):
        with self.assertRaises(FuseError) as caught:
            await self.operations.lookup(1, b"missing")
        self.assertEqual(caught.exception.errno, errno.ENOENT)
        with self.assertRaises(FuseError) as caught:
            await self.operations.readdir(9000, 0, Token())
        self.assertEqual(caught.exception.errno, errno.EBADF)
        directory = await self.operations.mkdir(1, b"empty", 0o700)
        handle = await self.operations.opendir(directory.st_ino)
        await self.operations.rmdir(1, b"empty")
        await self.operations.forget([(directory.st_ino, 1)])
        self.assertEqual((await self.operations.getattr(directory.st_ino)).st_nlink, 0)
        await self.operations.releasedir(handle)
        with self.assertRaises(FuseError):
            await self.operations.getattr(directory.st_ino)


class MountValidationTests(unittest.TestCase):
    def test_nested_mountpoint_and_nonempty_mountpoint_rejected(self):
        with tempfile.TemporaryDirectory() as base:
            base = Path(base)
            backing = base / "store"
            backing.mkdir()
            inside = backing / "mount"
            inside.mkdir()
            with self.assertRaises(OSError) as caught:
                ADAPTER.validate_mountpoint(backing, inside)
            self.assertEqual(caught.exception.errno, errno.EINVAL)
            outside = base / "mnt"
            outside.mkdir()
            self.assertEqual(ADAPTER.validate_mountpoint(backing, outside), (backing, outside))
            (outside / "must-stay").write_bytes(b"original")
            with self.assertRaises(OSError) as caught:
                ADAPTER.validate_mountpoint(backing, outside)
            self.assertEqual(caught.exception.errno, errno.ENOTEMPTY)
            self.assertEqual((outside / "must-stay").read_bytes(), b"original")


if __name__ == "__main__":
    unittest.main()
