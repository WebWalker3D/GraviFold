#!/usr/bin/env python3
# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Exercise a real Linux mount using only a fresh temporary store.

Run from the source checkout after installing .[mount,media]. Exit 77 means the
host lacks a mount prerequisite. Engine/callback tests are not substitutes for
this script: this one goes through Linux VFS and /dev/fuse.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gravifold.store import Store


def main():
    if sys.platform != "linux" or not Path("/dev/fuse").exists():
        print("SKIP: real mount test requires Linux with /dev/fuse")
        return 77
    if importlib.util.find_spec("pyfuse3") is None:
        print("SKIP: install the mount extra: pip install '.[mount]'")
        return 77
    unmount = shutil.which("fusermount3")
    if unmount is None:
        print("SKIP: fusermount3 is not installed")
        return 77
    checks = []
    with tempfile.TemporaryDirectory(prefix="gravifold-mount-test-") as temporary:
        base = Path(temporary)
        backing = base / "store"
        mountpoint = base / "mnt"
        mountpoint.mkdir()
        Store.initialize(backing)
        with (base / "daemon.log").open("wb+") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", "gravifold", "mount", str(backing), str(mountpoint)],
                cwd=Path(__file__).resolve().parents[1], stdout=log, stderr=log,
            )
            try:
                deadline = time.monotonic() + 20
                while not os.path.ismount(mountpoint):
                    if proc.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        raise RuntimeError("Mount did not start:\n" + log.read().decode(errors="replace"))
                    time.sleep(0.05)
                source = mountpoint / "data.bin"
                expected = bytearray(os.urandom(1048576 + 31))
                with source.open("wb") as output:
                    output.write(expected)
                    output.flush()
                    os.fsync(output.fileno())
                assert source.read_bytes() == expected
                checks.append("byte-exact write/read/fsync across chunks")
                with source.open("r+b", buffering=0) as handle:
                    patch = b"cross-boundary" * 79
                    at = 262144 - 41
                    assert os.pwrite(handle.fileno(), patch, at) == len(patch)
                    expected[at:at + len(patch)] = patch
                    assert os.pread(handle.fileno(), len(expected), 0) == expected
                    handle.truncate(300000)
                    expected = expected[:300000]
                    handle.truncate(350000)
                    expected.extend(b"\0" * 50000)
                    os.fsync(handle.fileno())
                assert source.read_bytes() == expected
                checks.append("random overwrite and truncate-grow zero fill")
                with source.open("ab", buffering=0) as a, source.open("ab", buffering=0) as b:
                    a.write(b"A" * 100)
                    b.write(b"B" * 100)
                expected.extend(b"A" * 100 + b"B" * 100)
                assert source.read_bytes() == expected
                checks.append("append from multiple open handles")

                target = mountpoint / "replaced.bin"
                target.write_bytes(b"old destination")
                with target.open("rb") as old_destination:
                    source.rename(target)
                    assert old_destination.read() == b"old destination"
                    assert target.read_bytes() == expected
                with target.open("rb") as open_then_unlinked:
                    target.unlink()
                    assert open_then_unlinked.read() == expected
                checks.append("open handles survive rename replacement and unlink")

                directory = mountpoint / "folder"
                directory.mkdir()
                for index in range(160):
                    (directory / f"item-{index:04d}").write_bytes(str(index).encode())
                names = {entry.name for entry in directory.iterdir()}
                assert names == {f"item-{index:04d}" for index in range(160)}
                renamed = mountpoint / "renamed"
                directory.rename(renamed)
                link = mountpoint / "linked"
                os.link(renamed / "item-0000", link)
                assert link.stat().st_nlink == 2 and link.read_bytes() == b"0"
                symbolic = mountpoint / "symbolic"
                symbolic.symlink_to("renamed/item-0001")
                assert symbolic.read_bytes() == b"1"
                checks.append("directory listing, rename, hard links, and symlinks")

                link.chmod(0o600)
                os.setxattr(link, b"user.note", b"mounted-test")
                assert os.getxattr(link, b"user.note") == b"mounted-test"
                assert link.stat().st_mode & 0o777 == 0o600
                os.utime(link, ns=(1_700_000_000_000_000_000, 1_700_000_001_000_000_000))
                assert link.stat().st_mtime_ns == 1_700_000_001_000_000_000
                checks.append("chmod, timestamps, and user extended attributes")

                locked = subprocess.run(
                    [sys.executable, "-m", "gravifold", "stats", str(backing)],
                    cwd=Path(__file__).resolve().parents[1], capture_output=True,
                )
                assert locked.returncode != 0, "Offline access must not race a mount"
                checks.append("exclusive mount ownership")
                subprocess.run([unmount, "-u", str(mountpoint)], check=True)
                assert proc.wait(timeout=10) == 0
            finally:
                if os.path.ismount(mountpoint):
                    subprocess.run([unmount, "-u", str(mountpoint)], check=False)
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
            with Store(backing) as store:
                report = store.fsck()
                assert report["ok"], report
                inode = store.resolve("/linked")
                fh = store.open(inode, os.O_RDONLY)
                try:
                    assert store.read(fh, 0, 100) == b"0"
                finally:
                    store.release(fh)
            checks.append("persisted data and fsck after real unmount")
    print(json.dumps({"real_mount": True, "passed": checks}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
