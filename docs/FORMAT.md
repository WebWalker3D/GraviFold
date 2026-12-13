# GraviFold on-disk format 1

This is a development format; do not assume future versions can open it without
an explicit migration. Python source in `gravifold/store.py` is authoritative.

The original prototype was named CondenseFS. The GraviFold rename intentionally retains `CFS1` and the `user.condensefs.*` namespace to avoid an implicit on-disk format change. No migration tool or fresh compatibility test is included.

## Backing directory

```
metadata.sqlite3       SQLite inode, namespace, chunk map and packed-object store
metadata.sqlite3-wal   SQLite write-ahead log while needed
metadata.sqlite3-shm   SQLite WAL coordination while open
store.lock            Exclusive advisory process lock
objects/              Immutable larger objects in two-hex-character shards
tmp/                  Private unpublished object temporary files
```

The store is owned by the invoking user with root directory mode 0700. It must
reside on a local filesystem supporting advisory locks, hard links, SQLite WAL,
and directory/file synchronization. Sharing the backing directory between
hosts or editing files behind the store process is unsupported.

## Metadata

- `config`: format version, chunk size, Zstandard level and owner UID.
- `nodes`: monotonically allocated inode identity, kind, mode, owner, link
  count, logical size, timestamps, directory parent and optional symlink bytes.
- `entries`: monotonic readdir cookie, parent inode, byte-string name and inode.
- `chunks`: inode, logical chunk index, object SHA-256 identity.
- `xattrs`: inode, byte-string name and byte-string value.
- Packed small objects are stored alongside this metadata as serialized object
  payloads, sharing the same SHA-256 identities as external objects.

Inode 1 is the root. Internal `nlink` counts namespace references, with a special
root reference. Directory `stat` calculates the conventional two links plus
subdirectories. Unlinked inodes remain until their file/lookup references are
released. Startup removes unlinked inodes because process/kernel references
cannot survive the previous session.

## Object identity and framing

The default logical chunk size is 262,144 bytes. Initialization supports powers
of two from 4096 to 4,194,304 bytes. Trailing zero bytes are removed before
hashing and encoding. An all-zero chunk requires no object. Missing chunk-map
entries represent zero-filled ranges. Logical file size remains authoritative.

Each object contains this big-endian header, followed by its payload:

| Field | Bytes | Meaning |
|---|---:|---|
| Magic | 4 | `CFS1` |
| Codec | 1 | 0 = raw, 1 = Zstandard |
| Decoded length | 4 | Canonical nonzero-terminated byte sequence length |
| Payload | Variable | Raw canonical bytes or one complete Zstandard frame |

The identity is the hexadecimal SHA-256 of the canonical **decoded** bytes.
External objects use `objects/<first two hex digits>/<remaining 62 hex digits>`.
Encoded objects small enough for inline storage are packed into SQLite instead.
The same reference format is used regardless of storage location.

Zstandard is chosen only when its payload is shorter than raw bytes. The object
header and host/database allocation overhead remain even when compression is
skipped. Read validation checks magic, codec, bounded length, Zstandard frame
size, exact frame consumption, canonical trailing-byte rule, and SHA-256.

## Publication

For external objects: write a private temporary file, fsync it, hard-link it to
its final immutable name, fsync the shard directory, then commit metadata.
Creating a new shard also synchronizes the objects directory. Temporary files
are unlinked and stale temporary files are removed after exclusive startup.

For packed objects, object payloads and their references share the SQLite
transaction. SQLite operates with WAL and `synchronous=FULL`. A successful write
has committed its object mapping, size and timestamps before returning.

Failed external writes or transactions may leave unreachable objects. Garbage
collection checks integrity, derives the set of referenced identities, and
removes unreferenced objects. Packed-object deletion releases SQLite pages for
reuse; no automatic database compaction or VACUUM is performed. Read-only
checksums cannot reconstruct missing/corrupt data.

## Provenance

Explicit lossy imports store UTF-8 JSON in
`user.condensefs.provenance`. The schema records the source and output content
hashes, dimensions, image codec/settings and metadata policy. A later nonempty
ordinary write or size-changing truncate removes that attribute because it no
longer describes the file's current bytes. The reserved namespace is not
writable through normal xattr calls.

## Statistics

`logical_bytes` counts linked regular-file inode lengths, counting hard-linked
content once. Chunk references and unique objects reveal deduplication. Encoded
object byte counts include the object header. Apparent backing size sums file
lengths; allocated backing size uses the host's `st_blocks` and includes metadata
and directory allocation. Values reflect the execution host's storage reporting.

Packed object bytes are physically inside SQLite files. Therefore object bytes
and database/metadata file lengths are overlapping measures and must not simply
be added. Use `store_apparent_bytes` or `store_allocated_bytes` for total usage.
Neither total includes an external source file retained after import.
