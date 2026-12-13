# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Observable image import behavior, with one real-store integration case."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock
import zlib

try:
    from PIL import Image, ImageCms, PngImagePlugin, features
except ImportError:
    Image = None

from gravifold import media


class RecordingStore:
    """Capture an import boundary without assuming storage implementation."""

    def __init__(self):
        self.files = {}
        self.metadata = {}

    def resolve(self, path):
        if path not in self.files:
            raise FileNotFoundError(errno.ENOENT, "missing", path)
        return 2

    def import_stream(self, stream, destination, *, parents=False, metadata=None, mode=0o644):
        if destination in self.files:
            raise FileExistsError(errno.EEXIST, "exists", destination)
        self.files[destination] = stream.read()
        self.metadata[destination] = metadata
        return {"ino": 2, "destination": destination}


@unittest.skipUnless(Image is not None and features.check("webp"), "Pillow with WebP is optional")
class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gravifold-media-")
        self.directory = Path(self.temp.name)
        self.store = RecordingStore()

    def tearDown(self):
        self.temp.cleanup()

    def source(self, image=None, name="source.png", **options):
        path = self.directory / name
        if image is None:
            image = Image.new("RGB", (96, 48))
            image.putdata([(x * 2 % 256, y * 5 % 256, (x + y) * 3 % 256)
                           for y in range(48) for x in range(96)])
        image.save(path, **options)
        return path

    def result_image(self, destination="/out.webp"):
        return Image.open(io.BytesIO(self.store.files[destination]))

    def assert_rejected(self, source, code, **kwargs):
        with self.assertRaises(OSError) as caught:
            media.import_image(self.store, source, "/out.webp", **kwargs)
        self.assertEqual(caught.exception.errno, code)
        self.assertNotIn("/out.webp", self.store.files)

    def test_rgb_output_is_valid_and_source_unchanged(self):
        source = self.source()
        original = source.read_bytes()
        result = media.import_image(self.store, source, "/out.webp", quality=80)
        self.assertEqual(source.read_bytes(), original)
        self.assertTrue(result["source_retained"])
        self.assertEqual(result["source_sha256"], hashlib.sha256(original).hexdigest())
        with self.result_image() as output:
            self.assertEqual(output.format, "WEBP")
            self.assertEqual(output.size, (96, 48))
            output.load()
        self.assertEqual(result["output_bytes"], len(self.store.files["/out.webp"]))
        self.assertEqual(result["output_sha256"], hashlib.sha256(self.store.files["/out.webp"]).hexdigest())
        self.assertTrue(self.store.metadata["/out.webp"]["lossy"])

    def test_rgba_alpha_is_exact(self):
        source_image = Image.new("RGBA", (48, 24))
        source_image.putdata([(x * 5 % 256, y * 9 % 256, 80, (x + y * 3) * 7 % 256)
                              for y in range(24) for x in range(48)])
        source = self.source(source_image)
        result = media.import_image(self.store, source, "/out.webp", quality=20)
        with self.result_image() as output:
            self.assertEqual(output.convert("RGBA").getchannel("A").tobytes(),
                             source_image.getchannel("A").tobytes())
        self.assertTrue(result["provenance"]["alpha_verified"])

    def test_transparent_png_color_key_retains_alpha(self):
        source_image = Image.new("RGB", (32, 32), (255, 0, 0))
        source_image.putpixel((1, 1), (0, 0, 255))
        source = self.source(source_image, transparency=(255, 0, 0))
        media.import_image(self.store, source, "/out.webp")
        with self.result_image() as output:
            alpha = output.convert("RGBA").getchannel("A")
            self.assertEqual(alpha.getpixel((0, 0)), 0)
            self.assertEqual(alpha.getpixel((1, 1)), 255)

    def test_grayscale_and_gray_alpha_supported(self):
        for mode in ("L", "LA"):
            with self.subTest(mode=mode):
                source = self.source(Image.new(mode, (24, 17), 80 if mode == "L" else (80, 43)),
                                     name=f"gray-{mode}.png")
                destination = f"/{mode}.webp"
                result = media.import_image(self.store, source, destination)
                with self.result_image(destination) as output:
                    self.assertEqual(output.size, (24, 17))
                self.assertEqual(result["provenance"]["source_mode"], mode)

    def test_metadata_and_orientation_preserved_without_rotation(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[315] = "GraviFold test"
        icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        xmp = '<x:xmpmeta xmlns:x="adobe:ns:meta/">example</x:xmpmeta>'
        info = PngImagePlugin.PngInfo()
        info.add_itxt("XML:com.adobe.xmp", xmp)
        info.add_text("Comment", "format-specific metadata is reported as omitted")
        source = self.source(exif=exif, icc_profile=icc, pnginfo=info)
        result = media.import_image(self.store, source, "/out.webp")
        with self.result_image() as output:
            self.assertEqual(output.size, (96, 48))
            self.assertEqual(output.getexif()[274], 6)
            self.assertEqual(output.getexif()[315], "GraviFold test")
            self.assertEqual(output.info["icc_profile"], icc)
            self.assertEqual(output.info["xmp"], xmp.encode())
        self.assertIn("Comment", result["provenance"]["metadata_policy"]["other_source_info_not_copied"])

    def test_quality_bounds_and_types(self):
        source = self.source()
        for quality in (-1, 101, True, 5.5, "80"):
            with self.subTest(quality=quality):
                self.assert_rejected(source, errno.EINVAL, quality=quality)
        for quality in (0, 100):
            result = media.import_image(self.store, source, f"/quality-{quality}.webp", quality=quality)
            self.assertEqual(result["provenance"]["quality"], quality)
            self.assertTrue(result["provenance"]["lossy"])

    def test_destination_extension_is_explicit(self):
        with self.assertRaises(OSError) as caught:
            media.import_image(self.store, self.source(), "/wrong.jpg")
        self.assertEqual(caught.exception.errno, errno.EINVAL)
        self.assertEqual(self.store.files, {})

    def test_existing_destination_is_unchanged(self):
        self.store.files["/out.webp"] = b"previous data"
        with self.assertRaises(FileExistsError):
            media.import_image(self.store, self.source(), "/out.webp")
        self.assertEqual(self.store.files["/out.webp"], b"previous data")

    def test_recognizes_content_not_input_extension(self):
        source = self.source(name="not-an-image.dat", format="PNG")
        result = media.import_image(self.store, source, "/out.webp")
        self.assertEqual(result["provenance"]["source_format"], "PNG")

    def test_rejects_invalid_image_with_plausible_name(self):
        source = self.directory / "fake.png"
        source.write_bytes(b"not an image")
        self.assert_rejected(source, errno.EINVAL)

    def test_rejects_animated_png(self):
        source = self.source(Image.new("RGB", (24, 24), "red"), save_all=True,
                             append_images=[Image.new("RGB", (24, 24), "blue")], duration=100)
        self.assert_rejected(source, errno.EOPNOTSUPP)

    def test_rejects_cmyk_jpeg(self):
        source = self.source(Image.new("CMYK", (24, 24)), name="cmyk.jpg")
        self.assert_rejected(source, errno.EOPNOTSUPP)

    def test_rejects_16_bit_rgb_even_when_decoder_reports_rgb(self):
        def chunk(name, value):
            return struct.pack(">I", len(value)) + name + value + struct.pack(">I", zlib.crc32(name + value))
        header = struct.pack(">IIBBBBB", 2, 1, 16, 2, 0, 0, 0)
        pixels = b"\x00" + b"\x12\x34\x56\x78\x9a\xbc" * 2
        source = self.directory / "rgb16.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                           + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
        with Image.open(source) as image:
            self.assertEqual(image.mode, "RGB")
        self.assert_rejected(source, errno.EOPNOTSUPP)

    def test_rejects_palette_and_grayscale_icc(self):
        source = self.source(Image.new("P", (24, 24)), name="palette.png")
        self.assert_rejected(source, errno.EOPNOTSUPP)
        source = self.source(Image.new("L", (24, 24)), name="profile-gray.png", icc_profile=b"gray-profile")
        self.assert_rejected(source, errno.EOPNOTSUPP)

    def test_pixel_and_source_size_limits(self):
        source = self.source()
        with mock.patch.object(media, "MAX_PIXELS", 100):
            self.assert_rejected(source, errno.EFBIG)
        with mock.patch.object(media, "MAX_SOURCE_BYTES", 16):
            self.assert_rejected(source, errno.EFBIG)

    def test_source_directory_refused(self):
        with self.assertRaises(OSError):
            media.import_image(self.store, self.directory, "/out.webp")
        self.assertEqual(self.store.files, {})

    def test_expansion_is_reported_honestly(self):
        source = self.source(Image.new("RGB", (1024, 1024), "white"))
        # The tiny PNG is often smaller than WebP; assert arithmetic either way
        # rather than depending on a particular encoder version's size choice.
        result = media.import_image(self.store, source, "/out.webp")
        self.assertEqual(result["expanded"], result["output_bytes"] > result["source_bytes"])
        self.assertEqual(result["media_saved_bytes"], result["source_bytes"] - result["output_bytes"])

    def test_round_trip_through_actual_store(self):
        from gravifold.store import Store
        path = self.directory / "store"
        Store.initialize(path)
        source = self.source()
        with Store(path) as store:
            result = media.import_image(store, source, "/photos/image.webp", parents=True)
            ino = store.resolve("/photos/image.webp")
            self.assertEqual(store.getattr(ino)["size"], result["output_bytes"])
            handle = store.open(ino, os.O_RDONLY)
            data = store.read(handle, 0, result["output_bytes"])
            store.release(handle)
            self.assertEqual(hashlib.sha256(data).hexdigest(), result["output_sha256"])
            persisted = json.loads(store.getxattr(ino, b"user.condensefs.provenance"))
            self.assertEqual(persisted["output_sha256"], result["output_sha256"])
            with Image.open(io.BytesIO(data)) as image:
                self.assertEqual(image.size, (96, 48))
            self.assertTrue(store.fsck()["ok"])

    def test_ordinary_edits_invalidate_import_provenance(self):
        from gravifold.store import Store
        path = self.directory / "store"
        Store.initialize(path)
        source = self.source()
        with Store(path) as store:
            for destination, edit in (("/written.webp", "write"), ("/truncated.webp", "truncate")):
                with self.subTest(edit=edit):
                    result = media.import_image(store, source, destination)
                    ino = store.resolve(destination)
                    self.assertIn(b"user.condensefs.provenance", store.listxattr(ino))
                    if edit == "write":
                        handle = store.open(ino, os.O_RDWR)
                        store.write(handle, 0, b"modified bytes")
                        store.release(handle)
                    else:
                        store.setattr(ino, size=result["output_bytes"] - 1)
                    self.assertNotIn(b"user.condensefs.provenance", store.listxattr(ino))


if __name__ == "__main__":
    unittest.main()
