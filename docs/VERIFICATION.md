# CondenseFS 0.1.0 — Implementation and verification

> Historical evidence from the original CondenseFS prototype, retained unchanged apart from this note. It is not a fresh test or review of the GraviFold rename.

Prepared December 12, 2026. Copyright © 2026 Blaine Bouvier. CPAL-1.0.

## Outcome

CondenseFS implements a Linux FUSE3 filesystem adapter, a transactional compressed
storage engine, an offline CLI, and explicit lossy static-image import. The source
and tests are included in the source bundle. A Python wheel was built and installed
into a separate target directory, and the installed package performed a verified
byte-exact round trip.

**78 tests passed. The real Linux mount test remains unperformed.** This host has
no `/dev/fuse`; it also lacks the FUSE3 development metadata needed to build the
optional native pyfuse3 binding. Adapter tests use fake pyfuse3 transport with the
real storage engine. Those are callback-contract tests, not evidence of an actual
kernel mount or native extension compatibility.

The original word “lossly” is treated provisionally as “lossy.” Ordinary file
operations preserve exact bytes; the image importer creates separately named
WebP files only when invoked explicitly. If lossless was intended, the ordinary
filesystem engine already supplies that behavior and never calls the image codec.

## Implemented mechanisms

- 256 KiB logical chunks by default, configurable at initialization.
- Zstandard level 9 by default, configurable from 1 to 19; raw fallback for
  payloads that would grow under compression.
- SHA-256 content-addressed exact deduplication across aligned chunks and files.
- Implicit zero ranges and canonical omission of trailing chunk zeros.
- Serialized objects up to 2,048 bytes packed into SQLite pages.
- Larger immutable objects published and fsynced before their references commit.
- SQLite WAL with `synchronous=FULL`; packed objects commit with their references.
- Stable inodes, open/lookup reference retention, atomic rename and link changes.
- Read verification, metadata/integrity checking, and exclusive offline garbage
  collection. Corruption is reported rather than repaired speculatively.
- Explicit static PNG/JPEG/WebP conversion to a new WebP at quality 0–100, with
  source/output hashes and conversion provenance. Source files remain unchanged.
- CPAL-1.0 source license and Blaine Bouvier attribution; no co-author attribution.

## Verification results

| Layer | Result | Meaning |
|---|---|---|
| Storage engine | 45 tests passed | Exact data, chunk I/O, sparse ranges, namespace, durability boundaries, object tiers |
| Media importer | 19 tests passed | Source preservation, output validity, dimensions, alpha, supported metadata, limits, provenance |
| FUSE adapter contracts | 6 tests passed | Fake pyfuse3 transport plus real Store; actual native objects/kernel unverified |
| CLI subprocess behavior | 8 tests passed | Commands, consent gate, exact import/export, no overwrite, error statuses |
| Python compilation | Passed | Package, tests and tool source compiled |
| Wheel build | Passed | `condensefs-0.1.0-py3-none-any.whl` created |
| Installed package smoke | Passed | 1,120,256-byte exact round trip from the installed wheel |
| Synthetic benchmark | 9 scenarios passed round trip and fsck | Compression/overhead observations below |
| Actual Linux FUSE mount | Skipped, exit 77 | `/dev/fuse` absent; no mounted behavior claim |

The wheel installation used a separate target directory and existing runtime
Zstandard dependency. It did not validate installation of native mount extras.
The native pyfuse3 build attempt stopped at missing `fuse3.pc`/development headers.

Meaningful failure tests include injected ENOSPC during a multi-chunk write,
process exit after external-object publication and before metadata commit,
missing/corrupt external objects, corrupt packed objects, rollback of packed
objects, failed stream import, and FIFO-source rejection without blocking.
Existing content remained complete in the tested interruption scenarios.
These are selected software failure boundaries, not hardware power-cut tests.

Full logs and machine-readable records are included in `results/tests.txt`,
`results/verification.json`, `results/build.txt`, `results/package-smoke.txt`,
and `results/mount.txt` in the source bundle.

## Measured compression and overhead

All inputs are deterministic **synthetic fixtures**. Every scenario begins with
an independent empty store. Results are not a real-user corpus, a throughput
benchmark, or a comparison against Btrfs/ZFS. All sizes below are **bytes**.

“Encoded objects” includes object headers and deduplication, but excludes most
metadata/allocation overhead. “Entire allocated store” includes the metadata
files and host allocation as reported by `st_blocks` in this environment.

| Scenario | Source bytes | Encoded unique objects | Entire allocated store | Full-store change |
|---|---:|---:|---:|---|
| Structured JSON text (lossless) | 4,194,304 | 242,071 | 352,256 | 91.6% smaller |
| Seeded random binary (lossless) | 4,194,304 | 4,194,448 | 4,349,952 | 3.7% larger |
| Two identical random files (lossless) | 4,194,304 | 2,097,224 | 2,220,032 | 47.1% smaller |
| All-zero data (lossless) | 4,194,304 | 0 | 90,112 | 97.9% smaller |
| 128 tiny files (lossless) | 16,658 | 16,608 | 151,552 | 809.8% larger |
| Synthetic PNG (byte-exact) | 821,325 | 821,361 | 925,696 | 12.7% larger |
| Synthetic JPEG (byte-exact) | 365,159 | 365,177 | 462,848 | 26.8% larger |
| Synthetic PNG → WebP, quality 85 (lossy) | 821,325 | 78,437 | 172,032 | 79.1% smaller |
| Synthetic JPEG → WebP, quality 85 (lossy) | 365,159 | 85,238 | 176,128 | 51.8% smaller |

Packed objects are physically part of SQLite. Object bytes and metadata-file
lengths overlap, so adding them double-counts storage. The complete allocation
column is the relevant total for this experiment. Host allocation reporting is
not a prediction of SSD usage on another machine.

The tiny-file workload initially consumed 643,072 allocated bytes; packing
reduced that to 151,552 bytes, a **76.4% reduction**. Its payload totals only
16,658 bytes, so fixed metadata overhead still produces roughly 9.1× expansion.
That limitation is visible in the table rather than hidden behind an object-only
compression ratio. At larger collection sizes the same fixed costs amortize,
but no unmeasured scaling result is claimed.

For the lossy PNG example, the source is 821,325 bytes, the new WebP is 78,430
bytes, and the complete allocated store is 172,032 bytes. Those are distinct
measurements. The lossy benchmark separately uses Pillow WebP encoding and
ordinary Store.import_stream; actual importer behavior is covered by tests.
Pixel RMSE/PSNR and codec settings are in `results/benchmark.json`. No claim of
indistinguishable visual quality is made, and quality 100 still uses lossy coding.

Retained source images are outside these store totals. If both source and
converted output remain on the same machine, the machine holds both. CondenseFS
does not delete originals or assume their space has been reclaimed.

## How to run

On a Linux host with FUSE3 and its development package installed, extract the
source bundle and run from its `condensefs-0.1.0` directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install '.[mount,media]'
condensefs init "$HOME/condense-store" --level 9
mkdir -p "$HOME/condense-mount"
condensefs mount "$HOME/condense-store" "$HOME/condense-mount"
```

Use a second terminal to copy files into the mounted directory. The daemon runs
in the foreground. Mount and store must be separate directory trees. Unmount
before offline commands:

```bash
fusermount3 -u "$HOME/condense-mount"
condensefs fsck "$HOME/condense-store"
condensefs stats "$HOME/condense-store"
```

Lossy import while unmounted:

```bash
condensefs import-image "$HOME/condense-store" ./photo.png /photos/photo.webp \
  --lossy --quality 85 --parents
```

Reproduce verification:

```bash
python -m unittest discover -s tests -v
python tools/benchmark.py --output results/benchmark.json
python tools/mount_smoke.py
```

The README includes Debian/Ubuntu and Fedora package prerequisites, all commands,
format details, and supported operations. Offline `put`/`get`/`fsck` work without
a FUSE device; image import additionally needs the media extra.

## Practical limits and next milestones

This is a single-user userspace prototype, not a native block allocator or
production/root filesystem. It deliberately synchronizes every write and avoids
writeback/data caching. Those choices trade performance for simpler consistency.
Random rewrites, large-file stat costs, concurrent applications and database
workloads have not received production performance validation.

Video/audio conversion, automatic lossy rewriting, snapshots, quotas, encryption,
ACLs, arbitrary ownership changes, special devices and distributed backing stores
are outside this version. The offline store lock excludes management commands
while mounted. Fixed-boundary deduplication loses effectiveness when insertions
shift chunk alignment. Inline garbage collection makes database pages reusable;
it does not automatically shrink the SQLite file.

The next evidence needed is the real mount regression on Linux, followed by
kernel/cache/permission stress and wider failure testing. Comparative compression
and speed claims need the same data/hardware on established filesystems.

## Primary references

- [libfuse operation contracts](https://libfuse.github.io/doxygen/structfuse__operations.html)
- [pyfuse3 request handlers](https://www.rath.org/pyfuse3-docs/operations.html)
- [SQLite synchronous modes](https://www.sqlite.org/pragma.html#pragma_synchronous)
- [SQLite atomic commit assumptions](https://www.sqlite.org/atomiccommit.html)
- [Zstandard decompression limits](https://python-zstandard.readthedocs.io/en/latest/decompressor.html)
- [Pillow WebP behavior](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html#webp)
- [Btrfs compression tradeoffs](https://btrfs.readthedocs.io/en/latest/Compression.html)
