# SPDX-License-Identifier: CPAL-1.0
# The contents of this file are subject to the Common Public Attribution License Version 1.0 (the “License”); you may not use this file except in compliance with the License. You may obtain a copy of the License at https://opensource.org/license/CPAL-1.0. The License is based on the Mozilla Public License Version 1.1 but Sections 14 and 15 have been added to cover use of software over a computer network and provide for limited attribution for the Original Developer. In addition, Exhibit A has been modified to be consistent with Exhibit B.
# Software distributed under the License is distributed on an “AS IS” basis, WITHOUT WARRANTY OF ANY KIND, either express or implied. See the License for the specific language governing rights and limitations under the License.
# The Original Code is GraviFold.
# The Original Developer is not the Initial Developer and is __________. If left blank, the Original Developer is the Initial Developer.
# The Initial Developer of the Original Code is Blaine Bouvier. All portions of the code written by Blaine Bouvier are Copyright (c) 2026 Blaine Bouvier. All Rights Reserved.
# Contributor: none designated in this notice.

"""Command-line interface. All non-mount commands operate while unmounted."""

from __future__ import annotations

import argparse
import errno
import json
import os
import stat
import sys

from .store import Store


def _mode(value):
    try:
        mode = int(value, 8)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("mode must be octal, such as 755") from exc
    if mode < 0 or mode > 0o777:
        raise argparse.ArgumentTypeError("mode must be between 000 and 777")
    return mode


def _quality(value):
    try:
        quality = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("quality must be an integer") from exc
    if not 0 <= quality <= 100:
        raise argparse.ArgumentTypeError("quality must be between 0 and 100")
    return quality


def parser():
    result = argparse.ArgumentParser(
        prog="gravifold",
        description="Experimental Linux compression filesystem. Offline commands require an unmounted store.",
    )
    result.add_argument("--version", action="version", version="GraviFold 0.1.0")
    commands = result.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create a new, empty backing store")
    init.add_argument("store")
    init.add_argument("--level", type=int, default=9, help="Zstd level 1..19 (default: 9)")
    init.add_argument("--chunk-size", type=int, default=262144,
                      help="power of two, 4096..4194304 bytes (default: 262144)")

    directory = commands.add_parser("mkdir", help="create a directory in the store")
    directory.add_argument("store")
    directory.add_argument("path")
    directory.add_argument("-p", "--parents", action="store_true")
    directory.add_argument("--mode", type=_mode, default=0o755)

    put = commands.add_parser("put", help="import a file byte-for-byte; never overwrite")
    put.add_argument("store")
    put.add_argument("source")
    put.add_argument("destination", help="absolute path within the filesystem")
    put.add_argument("-p", "--parents", action="store_true")

    get = commands.add_parser("get", help="export a file byte-for-byte; never overwrite")
    get.add_argument("store")
    get.add_argument("source", help="absolute path within the filesystem")
    get.add_argument("destination")

    listing = commands.add_parser("ls", help="list a directory as JSON")
    listing.add_argument("store")
    listing.add_argument("path", nargs="?", default="/")
    attrs = commands.add_parser("stat", help="show file attributes as JSON")
    attrs.add_argument("store")
    attrs.add_argument("path")

    for name, help_text in (
        ("stats", "show logical, stored, metadata, and allocated bytes"),
        ("fsck", "verify metadata and referenced object checksums"),
        ("gc", "remove unreachable backing objects while unmounted"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("store")

    image = commands.add_parser("import-image", help="explicitly convert a static image into a new WebP file")
    image.add_argument("store")
    image.add_argument("source")
    image.add_argument("destination", help="new absolute .webp path within the filesystem")
    image.add_argument("--lossy", action="store_true", required=True,
                       help="acknowledge that the new file loses image detail; source remains unchanged")
    image.add_argument("--quality", type=_quality, default=80,
                       help="WebP encoder quality 0..100; not a fidelity guarantee (default: 80)")
    image.add_argument("-p", "--parents", action="store_true")

    mounting = commands.add_parser("mount", help="mount in foreground; Ctrl-C or fusermount3 -u to stop")
    mounting.add_argument("store")
    mounting.add_argument("mountpoint", help="existing empty directory outside the store")
    return result


def run(args):
    if args.command == "init":
        Store.initialize(args.store, chunk_size=args.chunk_size, level=args.level)
        return {"initialized": os.path.abspath(args.store), "level": args.level,
                "chunk_size": args.chunk_size}, 0
    if args.command == "mount":
        from .fuse import mount
        mount(args.store, args.mountpoint)
        return {"unmounted": os.path.abspath(args.mountpoint)}, 0

    with Store(args.store) as store:
        if args.command == "mkdir":
            if args.parents:
                try:
                    inode = store.resolve(args.path)
                    if not stat.S_ISDIR(store.getattr(inode)["mode"]):
                        raise OSError(errno.ENOTDIR, "Path exists and is not a directory")
                except OSError as exc:
                    if exc.errno != errno.ENOENT:
                        raise
                    store.makedirs(args.path)
                    inode = store.resolve(args.path)
                    store.setattr(inode, mode=args.mode)
            else:
                parent, name = store.resolve_parent(args.path)
                inode = store.mkdir(parent, name, args.mode)
            return store.getattr(inode), 0
        if args.command == "put":
            return store.import_file(args.source, args.destination, parents=args.parents), 0
        if args.command == "get":
            return store.export_file(args.source, args.destination), 0
        if args.command == "ls":
            inode = store.resolve(args.path)
            entries = []
            for cookie, name, child in store.readdir(inode):
                entry = store.getattr(child)
                entry["name"] = os.fsdecode(name)
                entries.append(entry)
            return {"path": args.path, "entries": entries}, 0
        if args.command == "stat":
            return store.getattr(store.resolve(args.path)), 0
        if args.command == "stats":
            return store.stats(), 0
        if args.command == "fsck":
            report = store.fsck()
            return report, 0 if report["ok"] else 1
        if args.command == "gc":
            return store.gc(), 0
        if args.command == "import-image":
            from .media import import_image
            return import_image(store, args.source, args.destination,
                                quality=args.quality, parents=args.parents), 0
    raise ValueError("Unknown command")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result, status = run(args)
        if result is not None:
            print(json.dumps(result, indent=2, sort_keys=True))
        return status
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print("gravifold: " + str(exc), file=sys.stderr)
        return 1
    except ImportError as exc:
        print("gravifold: missing optional dependency: " + str(exc), file=sys.stderr)
        return 1


def mkfs_main():
    """Initialize a new directory-backed store (never a block device)."""
    return main(["init", *sys.argv[1:]])


def fsck_main():
    """Check an unmounted GraviFold directory-backed store."""
    return main(["fsck", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
