# GraviFold 0.1 design

Working name: GraviFold. A Linux userspace compression filesystem prototype.
The request says “lossly”; lossy media is the provisional interpretation pending
clarification. Ordinary filesystem operations are always byte-exact, so the
storage engine is also useful if lossless was intended.

## Approach and boundaries

A FUSE3 mount gives ordinary Linux file access while retaining a testable
userspace engine. A native kernel/block filesystem would require a substantially
different durability, allocator, kernel integration, and validation effort.
An archive-only tool would not provide a mounted filesystem. FUSE is the chosen
implementation approach; this is an engineering decision, not a user-confirmed
requirement.

Use Python 3.10+, Zstandard, SQLite, and an optional pyfuse3 adapter. All data
operations are serialized in the mount process. This first version is single
user; no allow_other, writeback cache, or background lossy transformations.

## Storage and durability

Files map 256 KiB logical chunks to SHA-256 addressed immutable objects. Trailing
zero bytes are omitted canonically; entirely zero chunks are holes. Store Zstd
level 9 only when the compressed payload is smaller; otherwise store raw bytes.
Identical chunks share one object. Serialized objects of at most 2048 bytes are
packed in a WITHOUT ROWID SQLite table; larger objects are separate files.
Random reads and writes touch affected chunks,
and large lossless imports stream instead of buffering whole files.

SQLite owns inode metadata, BLOB directory names, chunk references, packed
small objects, and xattrs.
WAL and synchronous=FULL commit metadata. Write and fsync each new object,
publish atomically, fsync its parent directory, then commit references. Packed
objects and their references commit together in one SQLite transaction. Failed
transactions may leave unreachable objects; offline garbage collection removes
them. Every operation that changes data commits before reporting success.
This is a correctness-oriented prototype and has intentionally expensive writes.

One exclusive advisory lock covers every store session, including mounts and
CLI operations. CLI imports, exports, stats and garbage collection operate while
unmounted. The backing directory must stay private to its owner and must not be
modified behind the engine. Durability relies on the local host filesystem and
device honoring fsync; hardware power-cut validation is not implied.

Stable inode IDs and reference counts preserve open and kernel-looked-up inodes
after rename/unlink. Rename is transactional, prevents directory cycles, and
supports NOREPLACE; EXCHANGE is explicitly unsupported initially. Regular files,
directories, hard links, symlinks, sparse growth, chmod and timestamps are in
scope. Special devices, ACLs, ownership changes, quotas, encryption, mmap,
distributed storage, snapshots, and boot/root mounts are outside v0.1.

## Lossy boundary

An explicit image-import command reads a source image without modifying it and
creates a new .webp file. Mounted reads return those actual stable WebP bytes;
there is no forged original extension, changing size, or decode-on-read trick.
Normal cp and write stay exact. Reject animation/multipage, unsupported color
modes, and oversized images. Preserve orientation and supported EXIF/ICC/XMP
metadata according to the codec implementation's documented policy. Record
source/output hashes, codec, settings, dimensions, sizes, and metadata policy in
provenance. Quality is an encoder setting, not a fidelity guarantee. Replacing
or deleting originals is not automatic. Video and audio are future work.

## Evidence required

Tests cover exact round trips, random/chunk-crossing I/O, sparse/truncate/append,
rename and unlink handles, hard links, dedup/GC, process locking, corruption,
commit failure and subprocess interruption, and lossy opt-in boundaries.
Synthetic benchmark data must be identified as synthetic. Report logical data,
unique stored objects, metadata, allocated footprint, and codec loss separately.
Never claim superiority over Btrfs/ZFS without comparable measurements.
Real mount tests are distinct from engine and adapter tests. This execution
environment lacks /dev/fuse; that validation remains a host requirement.

## Shared Python API

`Store.initialize(path, chunk_size=262144, level=9)` creates a new store.
`with Store(path) as s:` takes its exclusive lock.

- `getattr(ino)` -> dict: ino, mode, uid, gid, nlink, size, atime_ns,
  mtime_ns, ctime_ns, blocks (512-byte units).
- `lookup(parent, name: bytes)` -> ino; includes . and .. handling.
- `readdir(parent)` -> list of (monotonic_cookie, name: bytes, ino).
- `create(parent, name, mode=0o644)`, `mkdir(parent, name, mode=0o755)`,
  `symlink(parent, name, target: bytes)` -> ino.
- `link(ino, parent, name)`, `unlink(parent, name)`, `rmdir(parent, name)`.
- `rename(old_parent, old_name, new_parent, new_name, noreplace=False)`.
- `readlink(ino)` -> bytes.
- `setattr(ino, *, mode=None, uid=None, gid=None, size=None,
  atime_ns=None, mtime_ns=None)` -> getattr dict. Ownership changes rejected.
- `pin(ino, count=1)` and `unpin(ino, count=1)` retain/unretain looked-up inodes.
- `open(ino, flags)` -> integer handle; `release(fh)` closes it.
- `read(fh, offset, size)` -> bytes; `write(fh, offset, data)` -> count;
  `fsync(fh=None)` commits/checkpoints metadata (writes already commit).
- `getxattr(ino, name)`, `listxattr(ino)`, `setxattr(ino, name, value)`,
  `removexattr(ino, name)`. Only user.* writable; user.condensefs.* reserved.
- `resolve(path)`, `resolve_parent(path)` -> ino / (parent,name).
  CLI traversal does not follow symlinks. `makedirs(path)` creates parents.
- `import_file(source, destination, *, parents=False, metadata=None)` -> dict;
  `import_stream(stream, destination, *, parents=False, metadata=None,
  mode=0o644)` -> dict; rejects an existing destination.
- `export_file(source, destination)` -> dict; destination must not exist.
- `stats()`, `fsck()`, `gc()` -> dicts. `path`, `chunk_size`, `level` properties.

Errors are OSError subclasses with errno. Adapter translates them to FUSEError.
Store method calls are serialized; async handlers must not move them into
parallel threads. Readdir cookies survive other entries being added/removed.
