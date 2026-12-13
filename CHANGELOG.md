# Changelog

## 0.1.0 — 2026-12-13

- Initial public source as GraviFold, previously developed as CondenseFS.
- Renamed Python package, console entry point, docs and mount identity.
- Retained the existing format 1 object magic and reserved provenance attribute namespace.
- Preserved original test logs and benchmark evidence under `results/`.
- Added `mkfs.gravifold` and `fsck.gravifold` userspace directory-store helpers. These do not format or check block devices.
- Native FUSE mount and post-rename runtime regression remain unverified.
