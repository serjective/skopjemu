#!/usr/bin/env python3
"""Fetch pinned APK inputs explicitly, or build an offline graphical guest disk.

This is a fixture assembler, not an APK installer. It never executes package
scripts or extracts guest paths onto the host. Versions and SHA-256 digests are
locked; package acquisition uses Alpine HTTPS, not an APK signature trust store.
"""
import argparse
import concurrent.futures
import copy
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import tarfile
import tempfile
from urllib.parse import urlparse
from urllib.request import urlopen

from build_linux_rootfs import (BUILD_EPOCH, MUSL_PATH, ROOT, archive_inputs,
                                build_image, file_hash, interpreter, needed_libraries)

GUEST_FILES = ROOT / "guests/linux-desktop"
DEFAULT_LOCK = GUEST_FILES / "packages.lock.json"
DEFAULT_CACHE = ROOT / "build/desktop-inputs"
DOWNLOAD_TIMEOUT_SECONDS = 60
DOWNLOAD_WORKERS = 6
DESKTOP_SIZE_MIB = 512  # Includes the packaged Mesa dependencies, despite 2D-only Xorg.
# Alpine's LLVM library has this versioned RUNPATH. Its dependencies also exist
# in the usual musl fallback directories; no host paths or $ORIGIN are accepted.
DESKTOP_LIBRARY_PATHS = ("/lib", "/usr/lib", "/usr/lib/llvm20")


def load_lock(path, *, architectures=("aarch64",)):
    lock = json.loads(path.read_text())
    if lock.get("format") != 1 or lock.get("architecture") not in architectures:
        raise ValueError("expected version-1 package lock for " + ", ".join(architectures))
    architecture = lock["architecture"]
    seen = set()
    for package in lock["packages"]:
        name = package["name"]
        filename = f"{name}-{package['version']}.apk"
        url = urlparse(package["url"])
        expected = f"/alpine/v3.22/{package['repository']}/{architecture}/{filename}"
        if (not re.fullmatch(r"[a-zA-Z0-9+_.-]+", filename)
                or package["repository"] not in ("main", "community")
                or url.scheme != "https" or url.netloc != "dl-cdn.alpinelinux.org"
                or url.path != expected or url.query or url.fragment
                or not re.fullmatch(r"[0-9a-f]{64}", package["sha256"])
                or not isinstance(package["bytes"], int) or package["bytes"] <= 0
                or name in seen):
            raise ValueError(f"invalid or duplicate locked package: {name}")
        seen.add(name)
    if not seen:
        raise ValueError("empty package lock")
    return lock


def package_path(cache, package):
    return cache / f"{package['name']}-{package['version']}.apk"


def verify_package(path, package):
    if path.stat().st_size != package["bytes"] or file_hash(path) != package["sha256"]:
        raise ValueError(f"package does not match lock: {path.name}")


def fetch_packages(lock, cache):
    cache.mkdir(parents=True, exist_ok=True)

    def fetch(package):
        destination = package_path(cache, package)
        if os.path.lexists(destination):
            verify_package(destination, package)
            return
        with tempfile.NamedTemporaryFile(dir=cache, prefix=".download-") as temporary:
            with urlopen(package["url"], timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                # Bound each download by its locked length, even for a bad server.
                remaining = package["bytes"] + 1
                while remaining:
                    chunk = response.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    temporary.write(chunk)
                    remaining -= len(chunk)
            temporary.flush()
            verify_package(Path(temporary.name), package)
            try:
                os.link(temporary.name, destination)
            except FileExistsError:
                verify_package(destination, package)
    with concurrent.futures.ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as pool:
        list(pool.map(fetch, lock["packages"]))


def safe_name(name):
    path = PurePosixPath(name.rstrip("/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != name.rstrip("/"):
        raise ValueError(f"unsafe archive path: {name}")
    return path.as_posix()


def read_archive(data, *, apk=False, allow_hardlinks=False):
    entries = {}
    # APK v2 concatenates signature, control and payload gzip/tar streams.
    # ignore_zeros reads all of them; metadata/scripts stay outside the guest.
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*", ignore_zeros=apk) as archive:
        for entry in archive:
            if apk and entry.name.startswith(".") and "/" not in entry.name:
                continue
            name = safe_name(entry.name)
            if not (entry.isdir() or entry.isfile() or entry.issym() or
                    (allow_hardlinks and entry.islnk()) or (not apk and entry.ischr())):
                raise ValueError(f"unsupported archive entry: {name}")
            if name in entries:
                raise ValueError(f"duplicate archive path: {name}")
            entry = copy.copy(entry)
            entry.name = name
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            entry.mtime = BUILD_EPOCH
            entry.pax_headers = {}
            # No package setuid/setgid executable is needed by a root-only fixture.
            entry.mode &= 0o1777
            payload = archive.extractfile(entry).read() if entry.isfile() else b""
            entries[name] = (entry, payload)
    if allow_hardlinks:
        # Compiler APKs alias binaries with tar hard links. Resolve only regular
        # files in this archive, then emit independent bytes into the initramfs.
        # Tar hard-link targets are archive-root relative, unlike symlinks.
        def contents(name, active):
            if name in active or name not in entries:
                raise ValueError(f'missing or cyclic archive hard link: {name}')
            info, payload = entries[name]
            if info.isfile():
                return payload
            if not info.islnk():
                raise ValueError(f'archive hard link must resolve to a regular file: {name}')
            return contents(safe_name(info.linkname), active | {name})
        for name, (info, _) in entries.items():
            if info.islnk():
                payload = contents(name, set())
                info.type, info.linkname, info.size = tarfile.REGTYPE, '', len(payload)
                entries[name] = info, payload
    return entries


def link_target(name, target):
    if not target or "\0" in target:
        raise ValueError(f"invalid guest symlink: {name}")
    candidate = target.lstrip("/") if target.startswith("/") else posixpath.join(posixpath.dirname(name), target)
    normalized = posixpath.normpath(candidate)
    return safe_name(normalized)


def resolve_file(entries, name, seen=None):
    seen = set() if seen is None else seen
    if name in seen:
        raise ValueError(f"guest symlink cycle: {name}")
    seen.add(name)
    if name not in entries:
        raise ValueError(f"missing guest file: {name}")
    entry, data = entries[name]
    if entry.issym():
        return resolve_file(entries, link_target(name, entry.linkname), seen)
    if not entry.isfile():
        raise ValueError(f"expected guest regular file: {name}")
    return data


def validate_entries(entries):
    for name, (entry, data) in entries.items():
        for parent in PurePosixPath(name).parents:
            if str(parent) == ".":
                continue
            if str(parent) not in entries or not entries[str(parent)][0].isdir():
                raise ValueError(f"archive parent must be a real directory: {name}")
        if entry.issym():
            link_target(name, entry.linkname)  # Never allow an escape above guest root.
        if not data.startswith(b"\x7fELF"):
            continue
        loader = interpreter(data)
        if loader is not None:
            if loader != MUSL_PATH:
                raise ValueError(f"unsupported ELF interpreter: {name}: {loader}")
            resolve_file(entries, loader.lstrip("/"))
        for library in needed_libraries(data, allowed_search_paths=DESKTOP_LIBRARY_PATHS):
            for directory in (path.lstrip("/") for path in DESKTOP_LIBRARY_PATHS):
                candidate = f"{directory}/{library}"
                if candidate in entries:
                    resolve_file(entries, candidate)
                    break
            else:
                raise ValueError(f"{name}: missing ELF dependency {library}")


def desktop_archive(lock, cache, authorized_key):
    entries = {}
    for package in lock["packages"]:
        path = package_path(cache, package)
        verify_package(path, package)
        for name, value in read_archive(path.read_bytes(), apk=True).items():
            if name in entries and not (value[0].isdir() and entries[name][0].isdir()):
                raise ValueError(f"packages collide at {name}")
            entries[name] = value

    # Reuse the serial/SSH fixture's ownership, init and host-identity policies.
    # Resolve only its ELF closure here; the full desktop closure is checked below.
    libraries = {}
    pending = ["bin/busybox", "usr/sbin/dropbear", "usr/bin/dropbearkey"]
    while pending:
        data = resolve_file(entries, pending.pop())
        for name in needed_libraries(data):
            if name == "libc.musl-aarch64.so.1":
                continue
            path = next((f"{directory}/{name}" for directory in ("lib", "usr/lib")
                         if f"{directory}/{name}" in entries), None)
            if path is None:
                raise ValueError(f"missing base library {name}")
            if path not in libraries:
                libraries[path] = resolve_file(entries, path)
                pending.append(path)
    base, _ = archive_inputs(*(resolve_file(entries, name) for name in
                              ("bin/busybox", "usr/sbin/dropbear", "usr/bin/dropbearkey")),
                             resolve_file(entries, MUSL_PATH.lstrip("/")), libraries, authorized_key)
    entries.update(read_archive(base))

    def put(name, data, mode=0o644):
        for parent in reversed(PurePosixPath(name).parents):
            if str(parent) != "." and str(parent) not in entries:
                entry = tarfile.TarInfo(str(parent))
                entry.type, entry.mode, entry.mtime = tarfile.DIRTYPE, 0o755, BUILD_EPOCH
                entries[str(parent)] = entry, b""
        entry = tarfile.TarInfo(name)
        entry.mode, entry.mtime, entry.size = mode, BUILD_EPOCH, len(data)
        entries[name] = entry, data

    for source, name, mode in (("xorg.conf", "etc/X11/skopjemu.conf", 0o644),
                               ("start-desktop", "usr/bin/skopjemu-desktop", 0o755),
                               ("xsession", "usr/bin/skopjemu-xsession", 0o755),
                               ("resize-display", "usr/bin/skopjemu-resize-display", 0o755),
                               ("stop-desktop", "etc/init.d/stop-desktop", 0o755),
                               ("twmrc", "root/.twmrc", 0o644),
                               ("profile", "etc/profile", 0o644)):
        put(name, (GUEST_FILES / source).read_bytes(), mode)
    put("etc/inittab", entries["etc/inittab"][1] + b"tty1::once:/usr/bin/skopjemu-desktop\n")
    # Stop X clients before the existing shutdown hook remounts the root read-only.
    shutdown = entries["etc/init.d/rcK"][1]
    shutdown = shutdown.replace(b"killall dropbear udhcpc", b"/etc/init.d/stop-desktop\nkillall dropbear udhcpc")
    put("etc/init.d/rcK", shutdown, 0o755)
    put("etc/skopjemu-desktop-packages.json", (json.dumps(lock, indent=2, sort_keys=True) + "\n").encode())
    validate_entries(entries)
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(entries):
            entry, data = entries[name]
            archive.addfile(entry, io.BytesIO(data))
    hashes = {name: hashlib.sha256(data).hexdigest() for name, (_, data) in sorted(entries.items()) if data}
    return output.getvalue(), hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fetch", "build"))
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--authorized-key", type=Path)
    parser.add_argument("--mke2fs", type=Path)
    parser.add_argument("--size-mib", type=int, default=DESKTOP_SIZE_MIB)
    parser.add_argument("--output", type=Path, default=ROOT / "build/linux/desktop.raw")
    args = parser.parse_args()
    try:
        lock = load_lock(args.lock)
        if args.action == "fetch":
            fetch_packages(lock, args.cache)
            print(f"Verified {len(lock['packages'])} locked packages in {args.cache}")
        else:
            if args.authorized_key is None or args.mke2fs is None:
                raise ValueError("build requires --authorized-key and --mke2fs")
            archive, hashes = desktop_archive(lock, args.cache, args.authorized_key.read_bytes())
            manifest = build_image(archive, hashes, args.output.absolute(), args.mke2fs,
                                   args.size_mib, profile={"name": "xorg-software-desktop",
                                   "package_lock_sha256": file_hash(args.lock),
                                   "package_count": len(lock["packages"])})
            print(f"Built {args.output}: {manifest['rootfs_sha256']}")
    except (ValueError, OSError, KeyError, tarfile.TarError, subprocess.SubprocessError) as error:
        parser.exit(1, f"desktop: {error}\n")


if __name__ == "__main__":
    main()
