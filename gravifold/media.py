# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Explicit, source-preserving lossy image imports.

This module is never called by ordinary filesystem writes.  A successful import
creates a new WebP file containing the actual bytes returned to readers.
"""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import PurePosixPath
import stat
import tempfile
from typing import TYPE_CHECKING, BinaryIO
import warnings

if TYPE_CHECKING:
    from .store import Store


MAX_SOURCE_BYTES = 128 * 1024 * 1024
MAX_PIXELS = 24_000_000
MAX_WEBP_DIMENSION = 16_383
SPOOL_MEMORY_BYTES = 8 * 1024 * 1024
_READ_SIZE = 1024 * 1024
_FORMATS = ("PNG", "JPEG", "WEBP")
_MODES = ("RGB", "RGBA", "L", "LA")


class MediaError(OSError):
    """An explicitly rejected or invalid media conversion."""


def _copy_source(source: os.PathLike | str, target: BinaryIO) -> tuple[int, str]:
    """Snapshot a bounded regular file and hash exactly the bytes decoded."""
    descriptor = os.open(source, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise MediaError(errno.EINVAL, "Image source must be a regular file")
        if before.st_size > MAX_SOURCE_BYTES:
            raise MediaError(errno.EFBIG, "Image source exceeds the 128 MiB limit")
        digest = hashlib.sha256()
        total = 0
        while True:
            block = handle.read(min(_READ_SIZE, MAX_SOURCE_BYTES - total + 1))
            if not block:
                break
            total += len(block)
            if total > MAX_SOURCE_BYTES:
                raise MediaError(errno.EFBIG, "Image source exceeds the 128 MiB limit")
            digest.update(block)
            target.write(block)
        after = os.fstat(handle.fileno())
        if (
            (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            or total != before.st_size
        ):
            raise MediaError(errno.EBUSY, "Image source changed while being read")
    target.seek(0)
    return total, digest.hexdigest()


def _hash_stream(stream: BinaryIO) -> tuple[int, str]:
    stream.seek(0)
    digest = hashlib.sha256()
    length = 0
    while block := stream.read(_READ_SIZE):
        digest.update(block)
        length += len(block)
    stream.seek(0)
    return length, digest.hexdigest()


def _metadata_bytes(value, label: str) -> bytes:
    if value is None:
        return b""
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    raise MediaError(errno.EINVAL, f"Unsupported {label} metadata representation")


def _exif_payload(value: bytes) -> bytes:
    # JPEG/PNG may include this wrapper; Pillow's WebP encoder removes it.
    return value[6:] if value.startswith(b"Exif\x00\x00") else value


def import_image(
    store: Store,
    source: os.PathLike | str,
    destination: os.PathLike | str,
    quality: int = 80,
    parents: bool = False,
) -> dict:
    """Import a new, lossy WebP without changing or deleting ``source``.

    Only static 8-bit PNG, JPEG and WebP are accepted.  The caller must make
    lossy intent explicit to its user; the CLI requires ``--lossy``.  A quality
    setting is not a fidelity guarantee, including quality=100.
    """
    if isinstance(quality, bool) or not isinstance(quality, int) or not 0 <= quality <= 100:
        raise MediaError(errno.EINVAL, "WebP quality must be an integer from 0 to 100")
    destination = os.fsdecode(os.fspath(destination))
    if PurePosixPath(destination).suffix.lower() != ".webp":
        raise MediaError(errno.EINVAL, "Lossy image destinations must end in .webp")

    # Pillow remains optional for the byte-exact storage engine.
    try:
        import PIL
        from PIL import Image, UnidentifiedImageError, features
    except ImportError as exc:
        raise MediaError(
            errno.ENOSYS, "Image import requires the optional Pillow dependency"
        ) from exc
    if not features.check("webp"):
        raise MediaError(errno.ENOSYS, "Pillow was built without WebP support")

    # Avoid costly decoding if the destination already exists.  import_stream
    # performs the authoritative check again before its transaction commits.
    try:
        store.resolve(destination)
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(errno.EEXIST, "Destination already exists", destination)

    with tempfile.SpooledTemporaryFile(max_size=SPOOL_MEMORY_BYTES) as original:
        source_bytes, source_sha256 = _copy_source(source, original)
        with tempfile.SpooledTemporaryFile(max_size=SPOOL_MEMORY_BYTES) as encoded:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", Image.DecompressionBombWarning)
                    with Image.open(original, formats=_FORMATS) as image:
                        width, height = image.size
                        if width * height > MAX_PIXELS:
                            raise MediaError(errno.EFBIG, "Image exceeds the 24 megapixel limit")
                        if max(width, height) > MAX_WEBP_DIMENSION:
                            raise MediaError(errno.EFBIG, "WebP dimensions cannot exceed 16383 pixels")
                        if getattr(image, "n_frames", 1) != 1 or getattr(image, "is_animated", False):
                            raise MediaError(errno.EOPNOTSUPP, "Animated or multiframe images are unsupported")
                        if image.mode not in _MODES:
                            raise MediaError(errno.EOPNOTSUPP, f"Unsupported image mode: {image.mode}")
                        source_format, source_mode = image.format, image.mode
                        if source_format == "PNG":
                            # Pillow can decode 16-bit RGB PNG as mode RGB, losing
                            # precision before the mode check can notice it.
                            position = original.tell()
                            original.seek(24)
                            bit_depth = original.read(1)
                            original.seek(position)
                            if bit_depth != b"\x08":
                                raise MediaError(errno.EOPNOTSUPP, "Only 8-bit PNG input is supported")
                        if source_format == "JPEG" and getattr(image, "bits", 8) != 8:
                            raise MediaError(errno.EOPNOTSUPP, "Only 8-bit JPEG input is supported")

                        image.load()
                        # PNG EXIF/text metadata may only appear after load().
                        metadata_blobs = {
                            "icc_profile": _metadata_bytes(image.info.get("icc_profile"), "ICC"),
                            "exif": _metadata_bytes(image.info.get("exif"), "EXIF"),
                            "xmp": _metadata_bytes(
                                image.info.get("xmp", image.info.get("XML:com.adobe.xmp")), "XMP"
                            ),
                        }
                        if source_mode in ("L", "LA") and metadata_blobs["icc_profile"]:
                            raise MediaError(
                                errno.EOPNOTSUPP,
                                "Grayscale images with ICC profiles need explicit color conversion first",
                            )
                        has_alpha = "A" in image.getbands() or "transparency" in image.info
                        output_mode = "RGBA" if has_alpha else "RGB"
                        conversion = image.convert(output_mode)
                        try:
                            conversion.save(
                                encoded, format="WEBP", lossless=False,
                                quality=quality, alpha_quality=100, method=6,
                                exact=True, **metadata_blobs,
                            )
                            encoded.seek(0)
                            with Image.open(encoded, formats=("WEBP",)) as restored:
                                restored.load()
                                if restored.size != image.size or getattr(restored, "n_frames", 1) != 1:
                                    raise MediaError(errno.EIO, "Encoder changed image dimensions or frame count")
                                if has_alpha:
                                    expected_alpha = conversion.getchannel("A")
                                    actual_alpha = restored.convert("RGBA").getchannel("A")
                                    try:
                                        if expected_alpha.tobytes() != actual_alpha.tobytes():
                                            raise MediaError(errno.EIO, "Encoder failed lossless alpha verification")
                                    finally:
                                        expected_alpha.close()
                                        actual_alpha.close()
                                for key, value in metadata_blobs.items():
                                    actual = _metadata_bytes(restored.info.get(key), key)
                                    if key == "exif":
                                        value, actual = _exif_payload(value), _exif_payload(actual)
                                    if value != actual:
                                        raise MediaError(errno.EIO, f"Encoder failed {key} metadata verification")
                        finally:
                            conversion.close()
                        discarded_keys = sorted(
                            str(key) for key in image.info
                            if key not in {"icc_profile", "exif", "xmp", "XML:com.adobe.xmp", "transparency"}
                        )
            except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
                raise MediaError(errno.EFBIG, "Image exceeds safe decoder dimensions") from exc
            except (UnidentifiedImageError, SyntaxError, ValueError) as exc:
                raise MediaError(errno.EINVAL, "Source is not a supported valid PNG, JPEG or WebP image") from exc

            output_bytes, output_sha256 = _hash_stream(encoded)
            provenance = {
                "schema": "gravifold.image-provenance.v1",
                "lossy": True,
                "codec": "webp",
                "source_format": source_format,
                "source_mode": source_mode,
                "output_mode": output_mode,
                "source_sha256": source_sha256,
                "output_sha256": output_sha256,
                "source_bytes": source_bytes,
                "output_bytes": output_bytes,
                "width": width,
                "height": height,
                "quality": quality,
                "alpha_quality": 100,
                "alpha_verified": has_alpha,
                "encoder_method": 6,
                "metadata_policy": {
                    "exif_icc_xmp": "preserved and verified; EXIF container prefix may change",
                    "orientation": "pixels not rotated; EXIF orientation retained",
                    "preserved_bytes": {key: len(value) for key, value in metadata_blobs.items()},
                    "other_source_info_not_copied": discarded_keys,
                },
                "encoder": {"pillow": PIL.__version__, "libwebp": features.version("webp")},
            }
            result = store.import_stream(
                encoded, destination, parents=parents, metadata=provenance,
            )
            return {
                **result,
                "source_bytes": source_bytes,
                "output_bytes": output_bytes,
                "source_sha256": source_sha256,
                "output_sha256": output_sha256,
                "media_saved_bytes": source_bytes - output_bytes,
                "media_savings_fraction": 1 - output_bytes / source_bytes,
                "expanded": output_bytes > source_bytes,
                "source_retained": True,
                "provenance": provenance,
            }
