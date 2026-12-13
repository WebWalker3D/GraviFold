# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""End-to-end subprocess tests of the public CLI using disposable stores."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class CLIRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="gravifold-cli-test-")
        self.base = Path(self.temporary.name)
        self.store = self.base / "store"

    def tearDown(self):
        self.temporary.cleanup()

    def command(self, *arguments, status=0):
        completed = subprocess.run(
            [sys.executable, "-m", "gravifold", *map(str, arguments)],
            cwd=PROJECT, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(completed.returncode, status,
                         (arguments, completed.stdout, completed.stderr))
        self.assertNotIn("Traceback", completed.stderr)
        return completed

    def initialize(self):
        self.command("init", self.store)

    def test_help_version_and_missing_command(self):
        help_text = self.command("--help").stdout
        self.assertIn("import-image", help_text)
        self.assertIn("mount", help_text)
        self.assertIn("0.1.0", self.command("--version").stdout)
        self.assertIn("required", self.command(status=2).stderr)

    def test_exact_import_export_listing_and_fsck(self):
        self.initialize()
        source = self.base / "input.bin"
        data = random.Random(19).randbytes(300003) + b"compressible data\n" * 20000
        source.write_bytes(data)
        self.command("mkdir", self.store, "/data")
        self.command("put", self.store, source, "/data/input.bin")
        entries = json.loads(self.command("ls", self.store, "/data").stdout)["entries"]
        self.assertEqual([entry["name"] for entry in entries], ["input.bin"])
        info = json.loads(self.command("stat", self.store, "/data/input.bin").stdout)
        self.assertEqual(info["size"], len(data))
        output = self.base / "output.bin"
        self.command("get", self.store, "/data/input.bin", output)
        self.assertEqual(output.read_bytes(), data)
        self.assertTrue(json.loads(self.command("fsck", self.store).stdout)["ok"])

    def test_existing_destinations_never_overwritten(self):
        self.initialize()
        first = self.base / "first"
        first.write_bytes(b"first version")
        second = self.base / "second"
        second.write_bytes(b"must not replace original")
        self.command("put", self.store, first, "/file")
        self.command("put", self.store, second, "/file", status=1)
        output = self.base / "output"
        self.command("get", self.store, "/file", output)
        self.assertEqual(output.read_bytes(), b"first version")
        self.command("get", self.store, "/file", second, status=1)
        self.assertEqual(second.read_bytes(), b"must not replace original")

    def test_invalid_arguments_and_existing_regular_directory_target(self):
        self.command("init", self.store, "--level", 20, status=1)
        self.assertFalse(self.store.exists())
        self.command("init", self.store, "--chunk-size", 8193, status=1)
        self.assertFalse(self.store.exists())
        self.initialize()
        source = self.base / "source"
        source.write_bytes(b"exact")
        self.command("put", self.store, source, "/file")
        self.command("mkdir", self.store, "/file", "-p", status=1)
        self.command("ls", self.store, "/missing", status=1)
        self.command("import-image", self.store, source, "/photo.webp",
                     "--lossy", "--quality", 101, status=2)

    def test_lossy_image_import_requires_explicit_flag_before_reading_source(self):
        self.initialize()
        result = self.command("import-image", self.store, self.base / "missing.png",
                              "/photo.webp", status=2)
        self.assertIn("--lossy", result.stderr)
        self.assertEqual(json.loads(self.command("ls", self.store).stdout)["entries"], [])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow media extra is unavailable")
    def test_explicit_image_import_creates_valid_webp_and_keeps_source(self):
        from PIL import Image, features
        if not features.check("webp"):
            self.skipTest("Pillow was built without WebP support")
        self.initialize()
        source = self.base / "source.png"
        Image.new("RGB", (112, 80), (20, 40, 180)).save(source)
        original = hashlib.sha256(source.read_bytes()).digest()
        result = json.loads(self.command("import-image", self.store, source,
                            "/photo.webp", "--lossy", "--quality", 0).stdout)
        output = self.base / "exported.webp"
        self.command("get", self.store, "/photo.webp", output)
        with Image.open(output) as decoded:
            self.assertEqual(decoded.format, "WEBP")
            self.assertEqual(decoded.size, (112, 80))
        self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), original)
        self.assertEqual(result["output_bytes"], output.stat().st_size)

    def test_fsck_reports_corruption_with_nonzero_status(self):
        self.initialize()
        source = self.base / "random.bin"
        source.write_bytes(random.Random(744).randbytes(262144))
        self.command("put", self.store, source, "/random.bin")
        # A full incompressible chunk remains an external object even when the
        # store packs small compressed chunks into its metadata database.
        objects = [path for path in (self.store / "objects").glob("*/*") if path.is_file()]
        self.assertTrue(objects, "Expected an external incompressible chunk")
        obj = objects[0]
        damaged = bytearray(obj.read_bytes())
        damaged[-1] ^= 0x80
        obj.write_bytes(damaged)
        report = json.loads(self.command("fsck", self.store, status=1).stdout)
        self.assertFalse(report["ok"])
        self.assertTrue(report["errors"])

    @unittest.skipIf(Path("/dev/fuse").exists(), "Host has /dev/fuse; real mount test is separate")
    def test_missing_fuse_device_is_clear_and_preserves_mountpoint(self):
        self.initialize()
        mountpoint = self.base / "mount"
        mountpoint.mkdir()
        result = self.command("mount", self.store, mountpoint, status=1)
        self.assertIn("/dev/fuse", result.stderr)
        self.assertEqual(list(mountpoint.iterdir()), [])
        self.assertFalse(os.path.ismount(mountpoint))
        self.assertTrue(json.loads(self.command("fsck", self.store).stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
