# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Behavioral tests for the storage engine; these do not mount FUSE."""

from __future__ import annotations

import errno
import io
import os
from pathlib import Path
import random
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from gravifold.store import Store


ROOT = 1
CHUNK = 4096
PROJECT = Path(__file__).resolve().parents[1]


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gravifold-test-")
        self.path = Path(self.temp.name) / "store"
        Store.initialize(self.path, chunk_size=CHUNK)
        self.store = Store(self.path).__enter__()

    def tearDown(self):
        if self.store is not None:
            self.store.__exit__(None, None, None)
        self.temp.cleanup()

    def close_store(self):
        self.store.__exit__(None, None, None)
        self.store = None

    def reopen(self):
        if self.store is not None:
            self.close_store()
        self.store = Store(self.path).__enter__()

    def create(self, name=b"data", data=b""):
        ino = self.store.create(ROOT, name)
        fh = self.store.open(ino, os.O_RDWR)
        if data:
            self.assertEqual(self.store.write(fh, 0, data), len(data))
        return ino, fh

    def read_all(self, ino):
        fh = self.store.open(ino, os.O_RDONLY)
        try:
            return self.store.read(fh, 0, self.store.getattr(ino)["size"] + 1)
        finally:
            self.store.release(fh)

    def objects(self):
        return sorted(p for p in (self.path / "objects").rglob("*") if p.is_file())

    def inline_objects(self):
        return list(self.store.db.execute("SELECT digest,payload FROM small_objects ORDER BY digest"))

    def run_child(self, code, timeout=20):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(PROJECT) + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [sys.executable, "-c", code, str(self.path)],
            cwd=PROJECT, env=env, capture_output=True, text=True, timeout=timeout,
        )

    def test_empty_file_and_root(self):
        ino, fh = self.create()
        self.assertTrue(stat.S_ISDIR(self.store.getattr(ROOT)["mode"]))
        self.assertEqual(self.store.lookup(ROOT, b"data"), ino)
        self.assertEqual(self.store.getattr(ino)["size"], 0)
        self.assertEqual(self.store.read(fh, 0, 100), b"")
        self.assertEqual(self.objects(), [])
        self.assertEqual(self.inline_objects(), [])

    def test_binary_filename_roundtrip(self):
        name = b"non-utf8-\xff"
        ino, _ = self.create(name, b"valid file contents")
        self.assertEqual(self.store.lookup(ROOT, name), ino)
        self.assertIn(name, [entry[1] for entry in self.store.readdir(ROOT)])

    def test_repeated_data_exact_after_reopen(self):
        data = (b"byte-exact text\n" * 3000) + b"\x00\x00"
        ino, fh = self.create(data=data)
        self.store.fsync(fh)
        self.reopen()
        self.assertEqual(self.read_all(ino), data)

    def test_seeded_random_data_exact(self):
        data = random.Random(90210).randbytes(CHUNK * 3 + 119)
        ino, _ = self.create(data=data)
        self.assertEqual(self.read_all(ino), data)

    def test_chunk_crossing_overwrite_preserves_neighbors(self):
        original = random.Random(5).randbytes(CHUNK * 3)
        ino, fh = self.create(data=original)
        replacement = b"cross-boundary" * 37
        start = CHUNK - 93
        self.store.write(fh, start, replacement)
        self.assertEqual(self.read_all(ino), original[:start] + replacement + original[start + len(replacement):])

    def test_sparse_write_reads_gap_as_zero(self):
        ino, fh = self.create(data=b"head")
        offset = CHUNK * 5 + 53
        self.store.write(fh, offset, b"tail")
        self.assertEqual(self.read_all(ino), b"head" + bytes(offset - 4) + b"tail")
        self.assertLessEqual(len(self.objects()), 2)

    def test_zero_chunks_have_no_objects(self):
        ino, fh = self.create()
        self.store.write(fh, 0, bytes(CHUNK * 4 + 12))
        self.assertEqual(self.read_all(ino), bytes(CHUNK * 4 + 12))
        self.assertEqual(self.objects(), [])
        self.assertEqual(self.inline_objects(), [])

    def test_shrink_then_grow_does_not_resurrect_data(self):
        ino, _ = self.create(data=b"private" * CHUNK)
        keep = CHUNK + 7
        self.store.setattr(ino, size=keep)
        expected_prefix = (b"private" * CHUNK)[:keep]
        self.store.setattr(ino, size=CHUNK * 4 + 1)
        self.assertEqual(self.read_all(ino), expected_prefix + bytes(CHUNK * 4 + 1 - keep))

    def test_truncate_to_zero_and_rewrite(self):
        ino, fh = self.create(data=b"old" * CHUNK)
        self.store.setattr(ino, size=0)
        self.assertEqual(self.read_all(ino), b"")
        self.store.write(fh, 0, b"new")
        self.assertEqual(self.read_all(ino), b"new")

    def test_append_handle_ignores_supplied_offset(self):
        ino, _ = self.create(data=b"first")
        fh = self.store.open(ino, os.O_WRONLY | os.O_APPEND)
        self.store.write(fh, 0, b" second")
        self.store.write(fh, 2, b" third")
        self.assertEqual(self.read_all(ino), b"first second third")

    def test_readonly_handle_rejects_write(self):
        ino, _ = self.create(data=b"kept")
        fh = self.store.open(ino, os.O_RDONLY)
        with self.assertRaises(OSError) as raised:
            self.store.write(fh, 0, b"bad")
        self.assertEqual(raised.exception.errno, errno.EBADF)
        self.assertEqual(self.read_all(ino), b"kept")

    def test_open_truncates_only_writable_file(self):
        ino, _ = self.create(data=b"replace me")
        fh = self.store.open(ino, os.O_WRONLY | os.O_TRUNC)
        self.assertEqual(self.store.getattr(ino)["size"], 0)
        self.store.write(fh, 0, b"replacement")
        self.assertEqual(self.read_all(ino), b"replacement")

    def test_directory_nonempty_rejected_and_then_removed(self):
        directory = self.store.mkdir(ROOT, b"directory")
        self.store.create(directory, b"child")
        with self.assertRaises(OSError) as raised:
            self.store.rmdir(ROOT, b"directory")
        self.assertEqual(raised.exception.errno, errno.ENOTEMPTY)
        self.store.unlink(directory, b"child")
        self.store.rmdir(ROOT, b"directory")
        with self.assertRaises(FileNotFoundError):
            self.store.lookup(ROOT, b"directory")

    def test_directory_rename_cycle_rejected(self):
        parent = self.store.mkdir(ROOT, b"parent")
        child = self.store.mkdir(parent, b"child")
        with self.assertRaises(OSError) as raised:
            self.store.rename(ROOT, b"parent", child, b"loop")
        self.assertEqual(raised.exception.errno, errno.EINVAL)
        self.assertEqual(self.store.lookup(ROOT, b"parent"), parent)

    def test_symlink_target_is_exact_and_cli_does_not_follow(self):
        target = b"../../elsewhere/non-utf8-\xff"
        link = self.store.symlink(ROOT, b"link", target)
        self.assertEqual(self.store.readlink(link), target)
        with self.assertRaises(OSError):
            self.store.resolve("/link/child")

    def test_open_handle_survives_rename(self):
        ino, fh = self.create(b"before", b"old bytes")
        self.store.rename(ROOT, b"before", ROOT, b"after")
        self.store.write(fh, 0, b"new")
        self.assertEqual(self.store.lookup(ROOT, b"after"), ino)
        self.assertEqual(self.store.read(fh, 0, 100), b"new bytes")
        with self.assertRaises(FileNotFoundError):
            self.store.lookup(ROOT, b"before")

    def test_open_handle_survives_unlink(self):
        ino, fh = self.create(data=b"still open")
        self.store.unlink(ROOT, b"data")
        self.assertEqual(self.store.read(fh, 0, 100), b"still open")
        self.store.write(fh, 6, b"here")
        self.assertEqual(self.store.read(fh, 0, 100), b"still here")
        self.store.release(fh)
        with self.assertRaises(FileNotFoundError):
            self.store.getattr(ino)

    def test_rename_replacement_preserves_old_open_destination(self):
        source, source_fh = self.create(b"source", b"source bytes")
        destination, destination_fh = self.create(b"destination", b"destination bytes")
        self.store.rename(ROOT, b"source", ROOT, b"destination")
        self.assertEqual(self.store.lookup(ROOT, b"destination"), source)
        self.assertEqual(self.store.read(destination_fh, 0, 100), b"destination bytes")
        self.assertEqual(self.store.read(source_fh, 0, 100), b"source bytes")
        self.store.release(destination_fh)
        with self.assertRaises(FileNotFoundError):
            self.store.getattr(destination)

    def test_rename_noreplace_is_nondestructive(self):
        source, _ = self.create(b"source", b"source bytes")
        destination, _ = self.create(b"destination", b"destination bytes")
        with self.assertRaises(FileExistsError):
            self.store.rename(ROOT, b"source", ROOT, b"destination", noreplace=True)
        self.assertEqual(self.read_all(source), b"source bytes")
        self.assertEqual(self.read_all(destination), b"destination bytes")

    def test_hard_links_share_updates_and_survive_unlink(self):
        ino, fh = self.create(data=b"shared bytes")
        self.store.link(ino, ROOT, b"alias")
        self.assertEqual(self.store.getattr(ino)["nlink"], 2)
        self.store.write(fh, 0, b"edited")
        self.store.unlink(ROOT, b"data")
        self.assertEqual(self.store.lookup(ROOT, b"alias"), ino)
        self.assertEqual(self.store.getattr(ino)["nlink"], 1)
        self.assertEqual(self.read_all(ino), b"edited bytes")

    def test_duplicate_files_share_physical_objects(self):
        data = random.Random(11).randbytes(CHUNK * 2 + 17)
        self.create(b"first", data)
        initial = self.objects()
        initial_inline = [tuple(row) for row in self.inline_objects()]
        self.create(b"second", data)
        self.assertEqual(self.objects(), initial)
        self.assertEqual([tuple(row) for row in self.inline_objects()], initial_inline)
        self.assertEqual(len(initial), 2)
        self.assertEqual(len(initial_inline), 1)

    def test_gc_preserves_live_deduplicated_file(self):
        data = random.Random(21).randbytes(CHUNK * 2 + 31)
        _, first_fh = self.create(b"first", data)
        second, second_fh = self.create(b"second", data)
        self.store.release(first_fh)
        self.store.unlink(ROOT, b"first")
        self.store.gc()
        self.assertEqual(self.read_all(second), data)
        self.store.release(second_fh)
        self.store.unlink(ROOT, b"second")
        self.store.gc()
        self.assertEqual(self.objects(), [])
        self.assertEqual(self.inline_objects(), [])

    def test_pin_retains_unlinked_inode_until_forget(self):
        ino, fh = self.create(data=b"looked up")
        self.store.pin(ino)
        self.store.release(fh)
        self.store.unlink(ROOT, b"data")
        self.assertEqual(self.store.getattr(ino)["nlink"], 0)
        self.assertEqual(self.read_all(ino), b"looked up")
        self.store.unpin(ino)
        with self.assertRaises(FileNotFoundError):
            self.store.getattr(ino)

    def test_readdir_cookies_remain_stable_after_mutations(self):
        for name in (b"alpha", b"beta", b"gamma"):
            self.create(name)
        before = {name: cookie for cookie, name, _ in self.store.readdir(ROOT)}
        self.store.unlink(ROOT, b"beta")
        self.create(b"delta")
        after = {name: cookie for cookie, name, _ in self.store.readdir(ROOT)}
        self.assertEqual(before[b"alpha"], after[b"alpha"])
        self.assertEqual(before[b"gamma"], after[b"gamma"])
        self.assertGreater(after[b"delta"], max(before.values()))

    def test_user_xattrs_roundtrip_and_reserved_namespace(self):
        ino, _ = self.create()
        self.store.setxattr(ino, b"user.note", b"\x00raw\xff")
        self.assertEqual(self.store.getxattr(ino, b"user.note"), b"\x00raw\xff")
        self.assertIn(b"user.note", self.store.listxattr(ino))
        with self.assertRaises(OSError):
            self.store.setxattr(ino, b"user.condensefs.fake", b"fake")
        self.store.removexattr(ino, b"user.note")
        with self.assertRaises(OSError):
            self.store.getxattr(ino, b"user.note")

    def test_corrupt_object_fails_read_instead_of_returning_wrong_bytes(self):
        ino, fh = self.create(data=random.Random(91).randbytes(CHUNK))
        self.store.release(fh)
        objects = self.objects()
        self.assertEqual(len(objects), 1)
        blob = bytearray(objects[0].read_bytes())
        blob[-1] ^= 0x80
        objects[0].write_bytes(blob)
        self.reopen()
        with self.assertRaises(OSError) as raised:
            self.read_all(ino)
        self.assertEqual(raised.exception.errno, errno.EIO)

    def test_missing_referenced_object_fails_read(self):
        ino, fh = self.create(data=random.Random(92).randbytes(CHUNK))
        self.store.release(fh)
        self.objects()[0].unlink()
        self.reopen()
        with self.assertRaises(OSError) as raised:
            self.read_all(ino)
        self.assertEqual(raised.exception.errno, errno.EIO)

    def test_second_process_cannot_open_active_store(self):
        result = self.run_child("""
import sys
from gravifold.store import Store
try:
    with Store(sys.argv[1]):
        pass
except OSError as exc:
    print(exc.errno)
    sys.exit(0)
sys.exit(99)
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(int(result.stdout.strip()), (errno.EAGAIN, errno.EACCES, errno.EBUSY))

    def test_fsck_reports_corruption_and_gc_refuses_to_delete(self):
        self.create(b"broken", random.Random(93).randbytes(CHUNK))
        self.create(b"good", b"must be retained")
        objects = self.objects()
        objects[0].write_bytes(b"invalid object")
        result = self.store.fsck()
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"])
        with self.assertRaises(OSError) as raised:
            self.store.gc()
        self.assertEqual(raised.exception.errno, errno.EIO)
        self.assertEqual(self.objects(), objects)

    def test_injected_failure_keeps_entire_old_version(self):
        original = random.Random(37).randbytes(CHUNK * 3)
        replacement = random.Random(38).randbytes(CHUNK * 3)
        ino, fh = self.create(data=original)
        actual_put = self.store._put_object
        calls = 0

        def fail_after_first(data):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.ENOSPC, "injected full device")
            return actual_put(data)

        with mock.patch.object(self.store, "_put_object", side_effect=fail_after_first):
            with self.assertRaises(OSError) as raised:
                self.store.write(fh, 0, replacement)
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertEqual(self.read_all(ino), original)
        self.reopen()
        self.assertEqual(self.read_all(ino), original)
        self.store.gc()
        self.assertEqual(self.read_all(ino), original)

    def test_process_exit_during_object_publish_retains_old_file(self):
        original = random.Random(71).randbytes(CHUNK * 2)
        ino, fh = self.create(data=original)
        self.store.release(fh)
        self.close_store()
        result = self.run_child("""
import os, random, sys
from gravifold.store import Store
with Store(sys.argv[1]) as store:
    fh = store.open(store.resolve('/data'), os.O_RDWR)
    actual_put = store._put_object
    def interrupted(data):
        actual_put(data)
        os._exit(23)
    store._put_object = interrupted
    store.write(fh, 0, random.Random(72).randbytes(8192))
sys.exit(99)
""")
        self.assertEqual(result.returncode, 23, result.stderr)
        self.reopen()
        self.assertEqual(self.read_all(ino), original)
        self.store.gc()
        self.assertEqual(self.read_all(ino), original)

    def test_random_operations_match_bytearray_model(self):
        rng = random.Random(4481)
        ino, fh = self.create()
        expected = bytearray()
        for step in range(75):
            if rng.randrange(4) == 0:
                size = rng.randrange(CHUNK * 5)
                self.store.setattr(ino, size=size)
                if size < len(expected):
                    del expected[size:]
                else:
                    expected.extend(bytes(size - len(expected)))
            else:
                start = rng.randrange(CHUNK * 5)
                data = rng.randbytes(rng.randrange(1, CHUNK + 113))
                end = start + len(data)
                if end > len(expected):
                    expected.extend(bytes(end - len(expected)))
                expected[start:end] = data
                self.store.write(fh, start, data)
            self.assertEqual(self.store.getattr(ino)["size"], len(expected), f"step {step}")
            self.assertEqual(self.store.read(fh, 0, len(expected) + 5), bytes(expected), f"step {step}")

    def test_import_export_and_existing_destination_protection(self):
        data = random.Random(108).randbytes(CHUNK * 3 + 5)
        self.store.import_stream(io.BytesIO(data), "/nested/file", parents=True)
        output = Path(self.temp.name) / "exported.bin"
        self.store.export_file("/nested/file", output)
        self.assertEqual(output.read_bytes(), data)
        with self.assertRaises(FileExistsError):
            self.store.export_file("/nested/file", output)
        with self.assertRaises(FileExistsError):
            self.store.import_stream(io.BytesIO(b"replacement"), "/nested/file")
        self.assertEqual(self.read_all(self.store.resolve("/nested/file")), data)

    def test_import_handles_short_reads_before_eof(self):
        data = random.Random(109).randbytes(CHUNK * 2 + 71)

        class ShortReader(io.BytesIO):
            def read(self, size=-1):
                return super().read(min(size, 31))

        self.store.import_stream(ShortReader(data), "/short-reader")
        self.assertEqual(self.read_all(self.store.resolve("/short-reader")), data)

    def test_fifo_import_is_rejected_without_waiting_for_writer(self):
        source = Path(self.temp.name) / "source.fifo"
        os.mkfifo(source)
        self.close_store()
        result = self.run_child("""
import errno, sys
from pathlib import Path
from gravifold.store import Store
with Store(sys.argv[1]) as store:
    try:
        store.import_file(Path(sys.argv[1]).parent / 'source.fifo', '/must-not-exist')
    except OSError as exc:
        sys.exit(0 if exc.errno == errno.EINVAL else 98)
sys.exit(99)
""", timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.reopen()
        with self.assertRaises(FileNotFoundError):
            self.store.resolve("/must-not-exist")

    def test_failed_import_rolls_back_new_file_and_created_parents(self):
        class BrokenReader(io.BytesIO):
            reads = 0

            def read(self, size=-1):
                self.reads += 1
                if self.reads == 2:
                    raise OSError(errno.EIO, "injected source read failure")
                return super().read(size)

        source = BrokenReader(random.Random(110).randbytes(CHUNK * 3))
        with self.assertRaises(OSError):
            self.store.import_stream(source, "/new-parent/partial-file", parents=True)
        with self.assertRaises(FileNotFoundError):
            self.store.lookup(ROOT, b"new-parent")
        self.assertTrue(self.store.fsck()["ok"])
        self.store.gc()
        self.assertEqual(self.objects(), [])

    def test_metadata_change_and_ownership_rejection(self):
        ino, _ = self.create()
        old = self.store.getattr(ino)
        self.store.setattr(ino, mode=0o600, mtime_ns=1234567890000000000)
        info = self.store.getattr(ino)
        self.assertEqual(stat.S_IMODE(info["mode"]), 0o600)
        self.assertEqual(info["mtime_ns"], 1234567890000000000)
        with self.assertRaises(OSError):
            self.store.setattr(ino, uid=old["uid"] + 1)

    def test_initialize_refuses_nonempty_directory(self):
        path = Path(self.temp.name) / "existing"
        path.mkdir()
        valuable = path / "keep.txt"
        valuable.write_bytes(b"must remain")
        with self.assertRaises(OSError):
            Store.initialize(path)
        self.assertEqual(valuable.read_bytes(), b"must remain")

    def test_stats_account_for_logical_objects_and_overhead(self):
        data = b"compressible payload\n" * 3000
        self.create(b"first", data)
        self.create(b"second", data)
        info = self.store.stats()
        self.assertEqual(info["logical_bytes"], len(data) * 2)
        self.assertLess(info["referenced_object_bytes"], len(data))
        self.assertGreaterEqual(info["all_object_bytes"], info["referenced_object_bytes"])
        self.assertGreaterEqual(info["store_apparent_bytes"], info["all_object_bytes"])
        self.assertGreater(info["metadata_bytes"], 0)
        self.assertGreater(info["store_allocated_bytes"], 0)

    def test_small_objects_packed_deduplicated_and_collected(self):
        data = b"one small shared value"
        ino, first = self.create(b"small-first", data)
        _, second = self.create(b"small-second", data)
        self.assertEqual(self.objects(), [])
        self.assertEqual(len(self.inline_objects()), 1)
        info = self.store.stats()
        self.assertEqual(info["inline_objects"], 1)
        self.assertEqual(info["external_objects"], 0)
        self.assertEqual(info["inline_object_bytes"], info["referenced_object_bytes"])
        self.assertGreater(info["metadata_bytes"], info["inline_object_bytes"])
        self.assertEqual(self.store.getattr(ino)["blocks"], 1)
        self.store.release(first)
        self.store.release(second)
        self.store.unlink(ROOT, b"small-first")
        self.assertEqual(self.store.gc()["removed_objects"], 0)
        self.assertEqual(self.read_all(self.store.resolve("/small-second")), data)
        self.store.unlink(ROOT, b"small-second")
        result = self.store.gc()
        self.assertEqual(result["removed_inline_objects"], 1)
        self.assertEqual(result["removed_external_objects"], 0)
        self.assertGreater(result["freed_inline_payload_bytes"], 0)
        self.assertEqual(self.inline_objects(), [])

    def test_packed_object_size_boundary(self):
        rng = random.Random(901)
        # The object header is 9 bytes: 2039 raw bytes fit exactly in 2048.
        small = rng.randbytes(2038) + b"\x01"
        large = rng.randbytes(2039) + b"\x01"
        small_ino, _ = self.create(b"inline-boundary", small)
        large_ino, _ = self.create(b"external-boundary", large)
        self.assertEqual(len(self.inline_objects()), 1)
        self.assertEqual(len(self.inline_objects()[0][1]), 2048)
        self.assertEqual(len(self.objects()), 1)
        self.assertEqual(self.read_all(small_ino), small)
        self.assertEqual(self.read_all(large_ino), large)

    def test_corrupt_and_missing_inline_objects_fail_read(self):
        ino, _ = self.create(data=b"inline contents")
        digest, payload = self.inline_objects()[0]
        broken = bytearray(payload)
        broken[-1] ^= 0x80
        self.store.db.execute("UPDATE small_objects SET payload=? WHERE digest=?", (bytes(broken), digest))
        with self.assertRaises(OSError) as corrupt:
            self.read_all(ino)
        self.assertEqual(corrupt.exception.errno, errno.EIO)
        self.assertFalse(self.store.fsck()["ok"])
        with self.assertRaises(OSError):
            self.store.gc()
        self.store.db.execute("DELETE FROM small_objects WHERE digest=?", (digest,))
        with self.assertRaises(OSError) as missing:
            self.read_all(ino)
        self.assertEqual(missing.exception.errno, errno.EIO)
        self.assertFalse(self.store.fsck()["ok"])

    def test_packed_objects_roll_back_with_failed_write(self):
        original = b"a" * CHUNK + b"b" * CHUNK
        ino, fh = self.create(data=original)
        before = [tuple(row) for row in self.inline_objects()]
        actual_put = self.store._put_object
        calls = 0

        def fail_after_first(data):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.ENOSPC, "injected full SQLite device")
            return actual_put(data)

        with mock.patch.object(self.store, "_put_object", side_effect=fail_after_first):
            with self.assertRaises(OSError):
                self.store.write(fh, 0, b"c" * CHUNK + b"d" * CHUNK)
        self.assertEqual(self.read_all(ino), original)
        self.assertEqual([tuple(row) for row in self.inline_objects()], before)
        self.assertEqual(self.store.stats()["orphan_objects"], 0)
        with self.assertRaises(RuntimeError):
            self.store._put_object(b"untransactional write")

    def test_fsck_rejects_nonzero_chunk_tail_beyond_logical_eof(self):
        for name, data in ((b"inline", b"private tail"),
                           (b"external", random.Random(903).randbytes(CHUNK))):
            with self.subTest(storage=name):
                ino, _ = self.create(name, data)
                self.assertTrue(self.store.fsck()["ok"])
                self.store.db.execute("UPDATE nodes SET size=1 WHERE ino=?", (ino,))
                result = self.store.fsck()
                self.assertFalse(result["ok"])
                self.assertTrue(any("beyond logical EOF" in error for error in result["errors"]))
                self.store.db.execute("UPDATE nodes SET size=? WHERE ino=?", (len(data), ino))

    def test_fsck_rejects_kind_mode_and_directory_parent_mismatch(self):
        directory = self.store.mkdir(ROOT, b"directory")
        self.store.db.execute("UPDATE nodes SET mode=? WHERE ino=?", (stat.S_IFREG | 0o755, directory))
        self.assertTrue(any("kind/mode" in e for e in self.store.fsck()["errors"]))
        self.store.db.execute("UPDATE nodes SET mode=?,parent=? WHERE ino=?", (stat.S_IFDIR | 0o755, 99999, directory))
        self.assertTrue(any("parent" in e for e in self.store.fsck()["errors"]))


if __name__ == "__main__":
    unittest.main()
