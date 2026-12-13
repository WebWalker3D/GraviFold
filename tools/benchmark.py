#!/usr/bin/env python3
# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Reproducible synthetic storage experiment, not a hardware benchmark.

Each scenario uses an independent empty store. Report both object payload and
the complete store footprint so metadata/allocation costs stay visible.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import platform
import random
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gravifold.store import Store


SEED = 20261212
MIB = 1024 * 1024


def text_data(size):
    content = bytearray()
    index = 0
    while len(content) < size:
        content.extend((json.dumps({
            "event": "synthetic request completed", "sequence": index,
            "worker": index % 12, "path": f"/sample/{index % 47}",
            "duration_ms": (index * 17) % 871, "status": 200,
        }, sort_keys=True) + "\n").encode())
        index += 1
    return bytes(content[:size])


def synthetic_image():
    from PIL import Image

    width, height = 768, 512
    rng = random.Random(SEED)
    pixels = bytearray(width * height * 3)
    pos = 0
    for y in range(height):
        for x in range(width):
            texture = 20 * math.sin(x / 39) * math.cos(y / 27)
            circle = 35 if (x - width * 0.64) ** 2 + (y - height * 0.44) ** 2 < 105 ** 2 else 0
            bases = (
                30 + 180 * x / width + texture + circle,
                30 + 170 * y / height - texture,
                150 + 45 * math.sin((x + y) / 91) - circle,
            )
            for base in bases:
                pixels[pos] = max(0, min(255, round(base + rng.uniform(-14, 14))))
                pos += 1
    return Image.frombytes("RGB", (width, height), bytes(pixels))


def image_bytes(image, format_name, **options):
    output = io.BytesIO()
    image.save(output, format=format_name, **options)
    return output.getvalue()


def measure_store(workspace, name, files, chunk_size, level, source_bytes=None, extra=None):
    path = workspace / name
    Store.initialize(path, chunk_size=chunk_size, level=level)
    started = time.perf_counter()
    hashes = {}
    with Store(path) as store:
        for filename, data in files:
            store.import_stream(io.BytesIO(data), "/" + filename)
            hashes[filename] = hashlib.sha256(data).hexdigest()
        store.fsync()
        elapsed = time.perf_counter() - started
        for filename, data in files:
            ino = store.resolve("/" + filename)
            handle = store.open(ino, 0)
            try:
                actual = store.read(handle, 0, len(data) + 1)
            finally:
                store.release(handle)
            if actual != data:
                raise RuntimeError(f"Round trip failed: {name}/{filename}")
        integrity = store.fsck()
    # Measure after closing/reopening so inactive WAL growth does not masquerade
    # as permanent footprint. Opening can create an empty WAL/SHM: report it.
    with Store(path) as store:
        stats = store.stats()
    logical = sum(len(data) for _, data in files)
    result = {
        "scenario": name,
        "file_count": len(files),
        "source_bytes": logical if source_bytes is None else source_bytes,
        "logical_bytes": logical,
        "stats": stats,
        "import_elapsed_seconds": round(elapsed, 6),
        "round_trip_verified": True,
        "sha256": hashes,
        "fsck": integrity,
        "source_to_unique_object_ratio": (
            round((logical if source_bytes is None else source_bytes) / stats["referenced_object_bytes"], 4)
            if stats["referenced_object_bytes"] else None
        ),
        "source_to_allocated_store_ratio": (
            round((logical if source_bytes is None else source_bytes) / stats["store_allocated_bytes"], 4)
            if stats["store_allocated_bytes"] else None
        ),
    }
    if extra:
        result.update(extra)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("results/benchmark.json"))
    parser.add_argument("--chunk-size", type=int, default=262144)
    parser.add_argument("--level", type=int, default=9)
    parser.add_argument("--size-mib", type=int, default=4)
    args = parser.parse_args()
    if args.size_mib < 1 or args.size_mib > 64:
        parser.error("--size-mib must be between 1 and 64")
    scenarios = []
    notes = [
        "All inputs are deterministic synthetic fixtures, not user data or representative application traces.",
        "Every scenario starts with an independent empty store; file lists are intentional workload choices.",
        "Object sizes include object framing; complete apparent/allocated store sizes include metadata.",
        "Serialized objects of at most 2048 bytes are packed in SQLite. Their object bytes are already included in metadata_bytes: these categories must not be added together.",
        "Allocated bytes use st_blocks from this execution environment, not a prediction of physical SSD use.",
        "Import times include metadata commits and sync calls. They are smoke measurements, not throughput claims.",
        "No Btrfs/ZFS comparison, actual mounted FUSE benchmark, or hardware power-cut test is performed.",
        "A null object ratio means no objects were needed (all-zero holes), not an infinite practical disk saving.",
    ]
    size = args.size_mib * MIB
    with tempfile.TemporaryDirectory(prefix="gravifold-benchmark-") as temp:
        work = Path(temp)
        workloads = [
            ("synthetic_json_text", [("events.jsonl", text_data(size))]),
            ("seeded_random_binary", [("random.bin", random.Random(SEED).randbytes(size))]),
            ("duplicate_random_files", [
                ("copy1.bin", random.Random(SEED + 1).randbytes(size // 2)),
                ("copy2.bin", random.Random(SEED + 1).randbytes(size // 2)),
            ]),
            ("all_zero_sparse_data", [("zeros.bin", bytes(size))]),
            ("many_small_files", [
                (f"record-{index:03}.txt", text_data(128) + str(index).encode())
                for index in range(128)
            ]),
        ]
        for name, files in workloads:
            scenarios.append(measure_store(work, name, files, args.chunk_size, args.level))
        try:
            from PIL import Image, ImageChops, ImageStat, features
        except ImportError:
            notes.append("Image scenarios skipped: Pillow is not installed.")
        else:
            image = synthetic_image()
            png = image_bytes(image, "PNG")
            jpeg = image_bytes(image, "JPEG", quality=95, subsampling=0)
            for name, filename, data in (
                ("synthetic_raster_png_lossless", "synthetic.png", png),
                ("synthetic_raster_jpeg_lossless", "synthetic.jpg", jpeg),
            ):
                scenarios.append(measure_store(work, name, [(filename, data)], args.chunk_size, args.level,
                    extra={"image": {"origin": "synthetic RGB gradient, geometric shape and seeded texture", "dimensions": [768, 512]}}))
            if features.check("webp"):
                # This deliberately isolates the codec from filesystem storage.
                # The separate media tests exercise the application's importer.
                for name, data in (("png", png), ("jpeg", jpeg)):
                    with Image.open(io.BytesIO(data)) as source:
                        reference = source.convert("RGB")
                        started = time.perf_counter()
                        webp = image_bytes(reference, "WEBP", quality=85, method=6)
                        encode_seconds = time.perf_counter() - started
                    with Image.open(io.BytesIO(webp)) as decoded:
                        diff = ImageChops.difference(reference, decoded.convert("RGB"))
                        rms = ImageStat.Stat(diff).rms
                        rmse = math.sqrt(sum(value * value for value in rms) / 3)
                    scenarios.append(measure_store(work, f"synthetic_{name}_to_webp_q85",
                        [("synthetic.webp", webp)], args.chunk_size, args.level,
                        source_bytes=len(data), extra={
                            "lossy_conversion": True,
                            "codec": "Pillow WebP",
                            "quality": 85,
                            "method": 6,
                            "encode_elapsed_seconds": round(encode_seconds, 6),
                            "pixel_rmse_0_to_255": round(rmse, 6),
                            "psnr_db": round(20 * math.log10(255 / rmse), 6) if rmse else None,
                            "dimensions": [768, 512],
                            "source_sha256": hashlib.sha256(data).hexdigest(),
                            "codec_pipeline": "Pillow encoding, then ordinary Store.import_stream; not an end-to-end image-importer timing",
                        }))
            else:
                notes.append("Lossy image scenarios skipped: Pillow lacks WebP support.")
    report = {
        "schema_version": 1,
        "title": "GraviFold deterministic synthetic storage experiment",
        "seed": SEED,
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "sqlite": sqlite3.sqlite_version,
            "chunk_size": args.chunk_size,
            "zstd_level": args.level,
            "bulk_fixture_bytes": size,
            "fuse_mounted": False,
        },
        "notes": notes,
        "scenarios": scenarios,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(args.output.resolve()), "scenarios": len(scenarios)}, sort_keys=True))


if __name__ == "__main__":
    main()
