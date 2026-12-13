# Independent storage review

> Historical evidence from the original CondenseFS prototype, retained unchanged apart from this note. It is not a fresh test or review of the GraviFold rename.

## Design conclusions

The central boundary is sound: normal filesystem operations preserve exact file
bytes, and lossy image import creates an explicitly requested, separately named
WebP representation. Applications therefore see stable contents, sizes, and
formats. A filesystem-wide setting that silently changes files at close would
break this contract and was deliberately excluded.

The implementation uses established building blocks rather than claiming a new
compression algorithm. Zstandard compresses byte streams, SHA-256 identities
enable exact chunk deduplication, and SQLite transactions maintain namespace,
chunk references, and packed small objects. Serialized objects up to 2048 bytes
share SQLite pages instead of using one backing file each. All-zero chunks need
no object. Existing filesystems already
offer compression, so this prototype makes no unmeasured claim of superiority.

## Risks addressed by the design

1. Publish and synchronize external immutable data before committing references.
   Packed objects commit atomically with references inside SQLite. Failed
   commits may produce unreachable external objects, which offline garbage
   collection can reclaim, but must not publish a partial replacement file.
2. Preserve inode identity independently of pathnames. Rename, unlink, and
   replacing an open destination must not redirect existing handles to new data.
3. Retain unlinked objects while open handles or kernel lookup references exist.
4. Serialize sessions with an exclusive store lock. Offline imports and garbage
   collection must not race a mounted owner.
5. Fail reads on missing or corrupt objects. Silent substitution would defeat
   the byte-exact storage contract.
6. Use explicit filesystem permission checking and a single-user mount. ACLs,
   ownership changes, and cross-user access need separate implementation work.
7. Report complete metadata and allocation overhead alongside object savings.
   Small files, incompressible data, and already-compressed formats may occupy
   more backing space than their logical length.

## Verification scope

`tests/test_store.py` is an independent behavioral suite for the documented
storage API. It covers exact round trips, seeded random writes and truncations,
sparse data, chunk boundaries, append, inode lifetimes, directory cycles, hard
links, deduplication, garbage collection, xattrs, process locking, corruption,
and interrupted writes.

The injected-failure test raises ENOSPC during a multi-chunk write. The process
interruption test exits immediately after object publication and before metadata
commit. These exercises validate transaction ordering and restart behavior at
selected software boundaries. They are **not** physical power-cut or storage
firmware tests.

`tools/benchmark.py` creates deterministic synthetic data in fresh stores. It
includes both favorable and unfavorable cases: structured text, duplicated
binary files, seeded random bytes, zeros, many tiny files, lossless PNG/JPEG
storage, and optional WebP image conversion. It reports logical sizes, unique
object bytes, complete apparent and allocated backing sizes, codec settings,
pixel error, and sample elapsed times. The image generator is synthetic; it
must not be described as a real photographic corpus. Codec conversion timing
is isolated from the application's image importer and labeled accordingly.

Direct engine and adapter tests cannot establish mounted Linux correctness.
Real FUSE tests, concurrent application behavior, permission interactions,
kernel cache behavior, and broader failure testing remain distinct validation
steps. The supplied execution environment does not expose `/dev/fuse`.

## Findings from this implementation

The external immutable-object publication, SQLite packed-object transactions,
stable inode handles, and exclusivity lock match the reviewed design. Selected
process-exit and ENOSPC scenarios preserve the previous complete file. Both
storage tiers use the same reader checks for framing, decompression limits, and
SHA-256, returning EIO on missing or corrupt data. Garbage collection refuses a
failed consistency check. Additional checks reject nonzero chunk tails beyond
logical EOF and inconsistent node kinds or directory parents.

Two practical limitations deserve explicit attention:

- **Packing substantially reduces tiny-object overhead, but metadata remains.**
  In the deterministic experiment, 128 files totaling 16,658 logical bytes used
  643,072 allocated bytes before packing and 151,552 bytes afterward, a 76.4%
  reduction in complete backing allocation. The remaining 9.1-fold expansion
  shows why logical payload savings cannot substitute for complete footprint
  accounting. These numbers are synthetic and environment-dependent.
- **Durable small writes are intentionally expensive.** Each data operation
  compresses/publishes affected chunks and commits metadata. Coalescing writes
  or adding asynchronous durability would require a separately tested crash
  and fsync contract.

These findings do not establish application compatibility through a mounted
kernel interface; the environment limitation above remains.

### Accounting and reclamation

`inline_object_bytes` and `external_object_bytes` describe serialized object
payload, including object framing. `metadata_bytes` includes the SQLite files
and therefore also contains packed objects; object and metadata categories are
**not additive**. `store_apparent_bytes` and `store_allocated_bytes` measure the
complete backing store without double-counting packed payload.

Per-inode `blocks` apportions each inline object in 512-byte units and is an
estimate, because shared SQLite pages cannot be attributed exactly to a file.
The complete store allocation is authoritative for this experiment.

Garbage collection deletes unreachable packed objects transactionally. Its
`freed_inline_payload_bytes` describes payload removed from SQLite, making pages
reusable; it does not promise an equal reduction of operating-system allocation.
The prototype does not run VACUUM automatically. External-object deletion keeps
the existing synchronization behavior.

## Primary references

- [libfuse operation contracts](https://libfuse.github.io/doxygen/structfuse__operations.html):
  flush may occur repeatedly or not at all; release's result is ignored; file
  handles carry stable operation state.
- [Linux FUSE I/O modes](https://kernel.org/doc/html/latest/filesystems/fuse/fuse-io.html):
  writeback-cache behavior and its consistency assumptions.
- [SQLite atomic commit](https://sqlite.org/atomiccommit.html): transaction
  ordering and dependence on host filesystem synchronization behavior.
- [Pillow image-format documentation](https://pillow.readthedocs.io/en/stable/handbook/image-file-formats.html):
  WebP options, metadata, and multiframe-image handling.
- [Btrfs introduction](https://btrfs.readthedocs.io/en/stable/Introduction.html):
  prior compression and deduplication features.

This document records a design/behavior review, not an independent security
audit or certification for production data.
