# GraviFold

**More data. Less matter.**

**An experimental Linux filesystem with lossless chunk compression,
deduplication, packed small objects, and explicitly requested lossy image import.**

Version **0.1.0** · Copyright © 2026 Blaine Bouvier · **CPAL-1.0**

GraviFold mounts a private backing directory through FUSE3. Programs can use
ordinary files and directories in the mount. The backing store holds Zstandard
compressed, content-addressed chunks and transactional SQLite metadata.

Normal writes preserve every byte. For selected static images, an explicit
`import-image --lossy` command creates a new WebP file with a chosen quality
setting. It leaves the source unchanged. The mounted filesystem exposes the
actual WebP bytes with the correct name and length.

This is implemented source with executable tests, not a kernel or block-device
filesystem. The original CondenseFS prototype passed 78 storage-engine, CLI, media and adapter tests before the GraviFold rename. Historical reports and raw results retain the original name. The renamed package requires a fresh runtime test on a host with its dependencies installed.
**A real FUSE mount could not run there because `/dev/fuse` is unavailable.**
Use the included mount test on a disposable directory on a Linux host before
considering the prototype for any valuable data. It is not a root/boot filesystem.

## What saves space

| Mechanism | Behavior |
|---|---|
| Zstandard compression | Independently compresses logical chunks. Keeps raw payload when compression would make it larger. Default level 9, configurable from 1 to 19. |
| Exact deduplication | Identical chunk contents share one SHA-256 addressed object across files. |
| Sparse ranges | All-zero chunks have no data object. Trailing zeros within a chunk are represented by its logical length. |
| Small-object packing | Compact encoded objects are packed into SQLite pages instead of each requiring a separate host file. |
| Explicit image conversion | Static PNG/JPEG/WebP can be imported as a new lossy WebP. Quality is selectable; it is not a guarantee of visual fidelity. |

There is no universal compression ratio. Random/encrypted bytes and existing
compressed formats can gain nothing and incur overhead. Tiny datasets still pay
for the metadata database. Deduplication needs identical aligned chunks; an
insertion can shift later chunks and reduce sharing. This is not a new general
compression algorithm and makes no measured superiority claim over Btrfs or ZFS.

See [verification and measurements](docs/VERIFICATION.md),
[raw benchmark results](results/benchmark.json), and the
[design](docs/DESIGN.md) for the evidence and tradeoffs.

## Install on Linux

Python 3.10 or newer is required. On Debian/Ubuntu, the build dependencies for
the optional FUSE binding are:

```bash
sudo apt install python3-venv python3-dev build-essential pkg-config fuse3 libfuse3-dev
```

On Fedora:

```bash
sudo dnf install python3-devel gcc pkgconf-pkg-config fuse3 fuse3-devel
```

Clone the repository and install from source:

```bash
git clone https://github.com/WebWalker3D/GraviFold.git
cd GraviFold
python3 -m venv .venv
source .venv/bin/activate
python -m pip install '.[mount,media]'
gravifold --version
```

For offline import/export and compression only, `python -m pip install .` needs
Zstandard but not FUSE, Trio, or Pillow. `python -m pip install '.[media]'` adds
the image importer without the mount dependencies. The OS packages are separate
from these Python dependencies. Container environments must expose `/dev/fuse`
and allow FUSE mounting; installing packages alone does not provide a device.

## Create and mount

Choose new directories. Do not put the mountpoint inside the backing store, or
the backing store inside the mountpoint.

```bash
gravifold init "$HOME/gravifold-store" --level 9
mkdir -p "$HOME/gravifold-mount"
gravifold mount "$HOME/gravifold-store" "$HOME/gravifold-mount"
```

The mount runs in the foreground. In another terminal, use it like a directory:

```bash
mkdir "$HOME/gravifold-mount/documents"
cp ./example.txt "$HOME/gravifold-mount/documents/"
cmp ./example.txt "$HOME/gravifold-mount/documents/example.txt"
```

Unmount before running offline management commands:

```bash
fusermount3 -u "$HOME/gravifold-mount"
gravifold stats "$HOME/gravifold-store"
gravifold fsck "$HOME/gravifold-store"
```

The mount and all CLI operations take the same exclusive store lock. An offline
command reports “store is already open” while a mount owns it. This prevents
uncoordinated imports or garbage collection from racing the daemon. The backing
directory is private, owned by the mounting user, and mode 0700. Do not edit its
internal database or object files.

## Use without mounting

The same engine is usable while the store is unmounted:

```bash
gravifold put "$HOME/gravifold-store" ./example.txt /documents/example.txt --parents
gravifold ls "$HOME/gravifold-store" /documents
gravifold get "$HOME/gravifold-store" /documents/example.txt ./example-restored.txt
cmp ./example.txt ./example-restored.txt
```

`put` and `get` refuse existing destinations. Import streams files in chunks;
it does not load an entire large file into memory. CLI paths are rooted in the
store; `..` traversal and following stored symlinks are not supported by the
offline commands. Mounted symlinks follow normal kernel path resolution.

## Explicit lossy image import

While unmounted:

```bash
gravifold import-image "$HOME/gravifold-store" ./photo.png /photos/photo.webp \
  --lossy --quality 85 --parents
gravifold get "$HOME/gravifold-store" /photos/photo.webp ./photo-optimized.webp
```

The returned JSON reports source/output hashes and byte counts, encoder
settings, dimensions, whether the result grew, and retained metadata. The output
is a separately named WebP file. A later exact write never automatically
recompresses it lossily. Source and output hashes describe different
representations; matching them is not expected.

V0.1 accepts static 8-bit PNG, JPEG and WebP in supported grayscale/RGB/alpha
modes. It refuses animation, unsupported high-precision/color modes, images
over 24 million pixels, and inputs over 128 MiB. Supported ICC/EXIF/XMP data and
alpha samples are verified after encoding. Other metadata may be omitted and
is reported in provenance. Orientation is retained without rotating the stored
pixels. See [the media contract](docs/MEDIA.md) for exact limits.

**Quality 100 is still lossy.** Keeping the original means the total space on
your machine includes both files. No originals are deleted or replaced, and
no space-saving claim counts those retained originals as removed. Review the
output before making your own retention decision. Audio/video transcoding and
automatic background conversion are not implemented.

## Commands

| Command | Purpose |
|---|---|
| `init STORE [--level 9] [--chunk-size 262144]` | Initialize an empty private backing directory. |
| `mount STORE MOUNTPOINT` | Foreground Linux FUSE3 mount. |
| `mkdir STORE /path [--parents]` | Create a directory while unmounted. |
| `put STORE SOURCE /destination [--parents]` | Import exact bytes; destination must be new. |
| `get STORE /source DESTINATION` | Export exact bytes; destination must be new. |
| `import-image STORE SOURCE /new.webp --lossy [--quality 80] [--parents]` | Import an explicitly lossy representation. |
| `ls STORE [/path]` | List entries as JSON. |
| `stat STORE /path` | File attributes as JSON. |
| `stats STORE` | Logical, object, database, and backing allocation sizes. |
| `fsck STORE` | Check metadata and all referenced object checksums. |
| `gc STORE` | Remove objects with no committed references; refuses a failed fsck. |

The installed `mkfs.gravifold STORE` and `fsck.gravifold STORE` commands are aliases for `gravifold init` and `gravifold fsck`. They operate on private backing directories, not raw disks or partitions.

The CLI uses JSON for reports and a nonzero status on error. `fsck` returns 1
when it finds a fault; it diagnoses corruption and does not invent repairs.

## Semantics and durability

Regular files support reads, writes, append, truncate, sparse growth, rename,
hard links, symlinks, permissions, timestamps, and user attributes. Open handles
and kernel lookup references retain an inode after unlink or rename. Replacement
rename preserves the old destination's open handles. Directory cycles and
nonempty directory removal are rejected. Filenames are stored as bytes rather
than assuming every Linux name is valid UTF-8.

External chunk objects are written and synchronized before their directory
entry is published and synchronized. SQLite references commit afterward using
WAL with `synchronous=FULL`. Packed small objects commit in the metadata
transaction. A failed operation can leave unreferenced external objects but
must not publish references to half-written new content. Every write commits
before returning success. SHA-256 and framing checks reject corrupt content.

This ordering relies on the underlying local filesystem and device honoring
their synchronization contracts. Process-exit and injected-write-failure tests
are included; hardware power-cut testing is separate. Hashes detect corruption
and do not repair it, encrypt content, or authenticate an adversarial store.

Read access times are not automatically updated. Mounts disable writeback/data
caching and use zero attribute/entry cache lifetimes. These conservative choices
and per-write synchronization cost latency. SQLite serializes operations and
large file `stat` calls inspect their mapped objects. This Python prototype has
not established production throughput or suitability for database workloads.

### Limits of version 0.1

- Single-user Linux mounts; `allow_other`, ACLs, arbitrary ownership changes,
  set-id/sticky modes, special devices and boot/root use are unsupported.
- `RENAME_NOREPLACE` is supported; `RENAME_EXCHANGE` is rejected.
- No mmap support contract, quotas, snapshots, encryption, network/distributed
  backing store, online management socket, or automatic garbage collector.
- No claim of comprehensive POSIX conformance or kernel-mount validation in
  the delivered test environment.
- Fixed chunk boundaries and separately allocated large objects have overhead.
  Packed-object garbage collection makes database pages reusable; it does not
  necessarily shrink the database file. `stats` is authoritative for allocation.
- Back up an unmounted store as a whole. Copying the database alone loses data;
  copying a live directory without a consistent snapshot is not a supported
  backup procedure.

## Verify and reproduce

Install the media extra to run every unit/integration test:

```bash
python -m unittest discover -s tests -v
python tools/benchmark.py --output /tmp/gravifold-benchmark.json
python tools/mount_smoke.py
```

The mount smoke script uses disposable directories, mounts the real adapter,
performs filesystem operations and unmounts. Exit 77 means the environment lacks
FUSE support. Unit tests include a **fake pyfuse3 transport with the real storage
engine**; those tests check callback contracts, not a kernel mount.

Benchmark inputs are explicitly synthetic and include unfavorable workloads.
It reports both encoded object bytes and total backing allocation. The media
benchmark isolates WebP encoding from storage import; the tests separately
exercise the actual importer and its provenance/consent boundary.

## Format and further engineering

The on-disk format is versioned and experimental. The initial rename retains format 1, including its legacy `CFS1` object magic and `user.condensefs.*` reserved attributes; compatibility has not been independently re-tested. Format migrations are not implemented. See [format details](docs/FORMAT.md),
[independent review](docs/REVIEW.md), and [media behavior](docs/MEDIA.md).

Useful next engineering milestones are a real mounted regression run,
kernel/cache/permission stress coverage, broader crash testing, write batching,
space-efficient packing for larger collections, and workload comparisons with
existing filesystems. Claims about better compression or speed require those
comparisons on the same data and hardware.

## Primary technical references

- [libfuse operation contracts](https://libfuse.github.io/doxygen/structfuse__operations.html)
- [pyfuse3 request handlers](https://www.rath.org/pyfuse3-docs/operations.html)
- [SQLite synchronization modes](https://www.sqlite.org/pragma.html#pragma_synchronous)
- [Zstandard decompression limits](https://python-zstandard.readthedocs.io/en/latest/decompressor.html)
- [Pillow WebP behavior](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html#webp)
- [Btrfs compression and tradeoffs](https://btrfs.readthedocs.io/en/latest/Compression.html)

## License

GraviFold is licensed under the Common Public Attribution License 1.0.
See [LICENSE](LICENSE) for the full terms and attribution information.
