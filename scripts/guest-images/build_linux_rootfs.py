#!/usr/bin/env python3
"""Build a raw ext4 SSH root disk from explicitly supplied AArch64 binaries.

Requires mke2fs with libarchive support (tested with e2fsprogs 1.47.3). No
downloads, host mounts, root privileges, or writes to source files are needed.
The tar input carries guest ownership and device nodes without creating them on
the host. Existing outputs are never overwritten, including dangling symlinks.
"""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import struct
import subprocess
import tarfile
import tempfile

from build_linux_initramfs import DHCP_SCRIPT, MUSL_PATH, ROOT, interpreter

GUEST_FILES = ROOT / "guests/linux-rootfs"
MIB = 1024 * 1024
BLOCK_BYTES = 4096  # Match the supported Linux kernel's 4 KiB filesystem blocks.
INODE_BYTES = 256  # ext4 extended inode, including creation time/checksum fields.
INODE_COUNT = 4096  # Room for the fixture and later user files on this small disk.
DEFAULT_SIZE_MIB = 128
# Keep enough room for ext4's journal while bounding temporary disk consumption.
MIN_SIZE_MIB = 64
MAX_SIZE_MIB = 4096
FORMAT_TIMEOUT_SECONDS = 120
# Fixed build identity, not a per-VM identity. Host SSH keys are created at boot.
FILESYSTEM_UUID = "40e67b67-4736-4ee5-bb35-8ef122f841a7"
BUILD_EPOCH = 1704067200  # 2024-01-01 UTC; normalizes metadata, not guest time.
KERNEL_APPEND = "console=ttyAMA0 root=/dev/vda rootfstype=ext4 rw rootwait init=/sbin/init"

# ELF gABI program-header/dynamic tags. Dynamic strings are addressed by virtual
# address, so resolve DT_STRTAB through a file-backed PT_LOAD, never as an offset.
PT_LOAD = 1
PT_DYNAMIC = 2
ELF_DYNAMIC_ENTRY_BYTES = 16  # Elf64_Dyn: eight-byte tag plus eight-byte value.
DT_NULL = 0
DT_NEEDED = 1
DT_STRTAB = 5
DT_STRSZ = 10
DT_RPATH = 15
DT_RUNPATH = 29


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(MIB), b""):
            digest.update(chunk)
    return digest.hexdigest()


def needed_libraries(data, *, allowed_search_paths=("/lib", "/usr/lib")):
    interpreter(data)  # Also validates ELF64 little-endian AArch64 headers.
    # ELF64 e_phoff is at +32; e_phentsize/e_phnum are at +54/+56.
    table = struct.unpack_from("<Q", data, 32)[0]
    entry_size, count = struct.unpack_from("<HH", data, 54)
    segments = [struct.unpack_from("<II6Q", data, table + i * entry_size) for i in range(count)]
    dynamic = []
    for kind, _, offset, _, _, size, _, _ in segments:
        if offset + size > len(data):
            raise ValueError("ELF segment exceeds file")
        if kind == PT_DYNAMIC:
            if size % ELF_DYNAMIC_ENTRY_BYTES:
                raise ValueError("invalid ELF dynamic segment")
            for at in range(offset, offset + size, ELF_DYNAMIC_ENTRY_BYTES):
                tag, value = struct.unpack_from("<qQ", data, at)
                if tag == DT_NULL:
                    break
                dynamic.append((tag, value))
    names = [value for tag, value in dynamic if tag == DT_NEEDED]
    paths = [value for tag, value in dynamic if tag in (DT_RPATH, DT_RUNPATH)]
    if not names and not paths:
        return []
    fields = dict(dynamic)
    address, length = fields.get(DT_STRTAB), fields.get(DT_STRSZ)
    if address is None or length is None:
        raise ValueError("ELF dependencies have no string table")
    for kind, _, offset, virtual, _, size, _, _ in segments:
        if kind == PT_LOAD and virtual <= address and address + length <= virtual + size:
            start = offset + address - virtual
            strings = data[start:start + length]
            break
    else:
        raise ValueError("ELF dynamic strings are not file backed")

    def string_at(offset):
        end = strings.find(b"\0", offset)
        if offset >= length or end < 0:
            raise ValueError("invalid ELF dependency name")
        return strings[offset:end].decode("ascii")

    for offset in paths:
        if any(path not in allowed_search_paths for path in string_at(offset).split(":")):
            raise ValueError("custom ELF library search paths are outside this fixture profile")
    result = []
    for offset in names:
        name = string_at(offset)
        if not name or "/" in name:
            raise ValueError("ELF dependency must be a library basename")
        result.append(name)
    return result


def public_key(data):
    fields = data.decode("ascii").strip().split()
    if len(data.splitlines()) != 1 or len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise ValueError("supply one ssh-ed25519 public key (the .pub file)")
    raw = base64.b64decode(fields[1], validate=True)
    prefix = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32)
    if len(raw) != len(prefix) + 32 or not raw.startswith(prefix):
        raise ValueError("invalid Ed25519 public key encoding")
    return (" ".join(fields[:2]) + "\n").encode()


def archive_inputs(busybox, dropbear, dropbearkey, musl, libraries, authorized_key):
    files = {"bin/busybox": busybox, "usr/sbin/dropbear": dropbear,
             "usr/bin/dropbearkey": dropbearkey}
    if musl is not None:
        files[MUSL_PATH.lstrip("/")] = musl
        files["lib/libc.musl-aarch64.so.1"] = musl
    for name, data in libraries.items():
        path = PurePosixPath(name)
        if (path.parent not in (PurePosixPath("lib"), PurePosixPath("usr/lib"))
                or ".." in path.parts or path.as_posix() != name):
            raise ValueError("--library destinations must be lib/NAME or usr/lib/NAME")
        if name in files:
            raise ValueError(f"duplicate library destination: {name}")
        if any(PurePosixPath(existing).name == path.name for existing in files):
            raise ValueError(f"ambiguous library basename: {path.name}")
        files[name] = data
    for name, data in files.items():
        loader = interpreter(data)
        if loader is not None and (loader != MUSL_PATH or musl is None):
            raise ValueError(f"{name}: dynamic input needs its matching AArch64 --musl loader")
        for dependency in needed_libraries(data):
            if not any(f"{directory}/{dependency}" in files for directory in ("lib", "usr/lib")):
                raise ValueError(f"{name}: missing --library for {dependency}")

    entries = {}

    def add(name, mode, data=b"", kind=tarfile.REGTYPE, target="", device=(0, 0)):
        entry = tarfile.TarInfo(name)
        entry.mode, entry.uid, entry.gid = mode, 0, 0
        entry.mtime = BUILD_EPOCH
        entry.type, entry.linkname = kind, target
        entry.devmajor, entry.devminor = device
        entry.size = len(data)
        entries[name] = (entry, data)

    for directory in ("bin", "sbin", "lib", "usr", "usr/bin", "usr/sbin", "usr/lib",
                      "etc", "etc/init.d", "dev", "proc", "sys", "run", "var"):
        add(directory, 0o755, kind=tarfile.DIRTYPE)
    for directory in ("root", "root/.ssh", "etc/dropbear"):
        add(directory, 0o700, kind=tarfile.DIRTYPE)
    add("tmp", 0o1777, kind=tarfile.DIRTYPE)
    add("var/run", 0o777, kind=tarfile.SYMTYPE, target="/run")
    # Linux devices.txt: /dev/console is character major 5, minor 1. The kernel
    # opens it for PID 1 before rcS mounts devtmpfs and populates other nodes.
    add("dev/console", 0o600, kind=tarfile.CHRTYPE, device=(5, 1))
    for name, data in files.items():
        add(name, 0o755, data)
    for applet in ("sh", "mount", "umount", "mkdir", "cat", "ls", "echo", "sleep",
                   "sync", "reboot", "poweroff", "hostname", "ifconfig", "route",
                   "udhcpc", "rm", "mv", "cp", "chmod", "chown", "kill", "killall",
                   "ps", "uname", "dd", "sha256sum", "touch", "stat", "grep", "env"):
        add("bin/" + applet, 0o777, kind=tarfile.SYMTYPE, target="busybox")
    for applet in ("init", "reboot", "poweroff"):
        add("sbin/" + applet, 0o777, kind=tarfile.SYMTYPE, target="/bin/busybox")
    for source, destination, mode in (("rcS", "etc/init.d/rcS", 0o755),
                                     ("rcK", "etc/init.d/rcK", 0o755),
                                     ("inittab", "etc/inittab", 0o644),
                                     ("profile", "etc/profile", 0o644)):
        add(destination, mode, (GUEST_FILES / source).read_bytes())
    add("etc/udhcpc.script", 0o755, DHCP_SCRIPT)
    # '*' cannot authenticate as a password. Dropbear -s additionally removes
    # password authentication from the protocol; key access remains available.
    add("etc/passwd", 0o644, b"root:*:0:0:root:/root:/bin/sh\n")
    add("etc/group", 0o644, b"root:x:0:\n")
    add("etc/shells", 0o644, b"/bin/sh\n")
    add("etc/hosts", 0o644, b"127.0.0.1 localhost skopjemu\n")
    add("root/.ssh/authorized_keys", 0o600, public_key(authorized_key))
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in sorted(entries):
            entry, data = entries[name]
            archive.addfile(entry, io.BytesIO(data))
    hashes = {name: hashlib.sha256(data).hexdigest() for name, (_, data) in sorted(entries.items())
              if data}
    return output.getvalue(), hashes


def build_image(archive, hashes, output, mke2fs, size_mib=DEFAULT_SIZE_MIB, *, profile=None,
                kernel_append=KERNEL_APPEND):
    if not MIN_SIZE_MIB <= size_mib <= MAX_SIZE_MIB:
        raise ValueError(f"root disk size must be {MIN_SIZE_MIB}..{MAX_SIZE_MIB} MiB")
    manifest_path = output.with_name(output.name + ".json")
    if os.path.lexists(output) or os.path.lexists(manifest_path):
        raise FileExistsError(f"refusing to overwrite {output} or its manifest")
    output.parent.mkdir(parents=True, exist_ok=True)
    mke2fs = mke2fs.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix=".rootfs-", dir=output.parent) as temporary:
        work = Path(temporary)
        tar = work / "root.tar"
        tar.write_bytes(archive)
        disk = work / "root.raw"
        with disk.open("xb") as stream:
            stream.truncate(size_mib * MIB)
        # Do not inherit host mke2fs.conf feature defaults or usage profiles.
        config = work / "mke2fs.conf"
        config.write_text("[defaults]\n[fs_types]\n ext4 = {\n  features = extent\n }\n")
        environment = dict(os.environ, MKE2FS_CONFIG=str(config),
                           E2FSPROGS_FAKE_TIME=str(BUILD_EPOCH), LC_ALL="C")
        # A journal provides normal ext4 recovery; metadata_csum protects its
        # metadata. Use explicit UUID/hash seed and eager zeroing for repeatable
        # images. No partition table, discard, host ownership, or lazy writes.
        features = ",".join(("none", "has_journal", "ext_attr", "dir_index", "filetype",
                             "extent", "64bit", "sparse_super", "large_file", "huge_file",
                             "dir_nlink", "extra_isize", "metadata_csum"))
        extended = ",".join(("root_owner=0:0", f"hash_seed={FILESYSTEM_UUID}",
                             "lazy_itable_init=0", "lazy_journal_init=0", "nodiscard"))
        # Zero reserved percentage avoids reserving space from this root-only
        # fixture. -T default prevents size-dependent usage-profile selection.
        command = [str(mke2fs), "-q", "-t", "ext4", "-T", "default", "-b", str(BLOCK_BYTES),
                   "-I", str(INODE_BYTES), "-N", str(INODE_COUNT), "-m", "0", "-L", "skopjemu-root",
                   "-U", FILESYSTEM_UUID, "-O", features, "-E", extended,
                   "-d", str(tar), str(disk)]
        subprocess.run(command, env=environment, check=True, timeout=FORMAT_TIMEOUT_SECONDS)
        digest = file_hash(disk)
        version = subprocess.run([str(mke2fs), "-V"], capture_output=True, text=True, check=True)
        manifest = {"format": 1, "size_mib": size_mib, "uuid": FILESYSTEM_UUID,
                    "epoch": BUILD_EPOCH, "rootfs_sha256": digest,
                    "tar_sha256": hashlib.sha256(archive).hexdigest(), "files_sha256": hashes,
                    "mke2fs_sha256": file_hash(mke2fs),
                    "mke2fs_version": (version.stdout + version.stderr).strip(),
                    "kernel_append": kernel_append}
        if profile is not None:
            manifest["profile"] = profile
        temporary_manifest = work / "manifest.json"
        temporary_manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        # Hard-link publication fails atomically if another process created the
        # destination. Never rename over a user's existing persistent root disk.
        os.link(temporary_manifest, manifest_path)
        try:
            os.link(disk, output)
        except BaseException:
            manifest_path.unlink()
            raise
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for binary in ("busybox", "dropbear", "dropbearkey"):
        parser.add_argument("--" + binary, type=Path, required=True)
    parser.add_argument("--musl", type=Path)
    parser.add_argument("--library", action="append", default=[], metavar="GUEST_PATH=HOST_PATH")
    parser.add_argument("--authorized-key", type=Path, required=True)
    parser.add_argument("--mke2fs", type=Path, required=True)
    parser.add_argument("--size-mib", type=int, default=DEFAULT_SIZE_MIB)
    parser.add_argument("--output", type=Path, default=ROOT / "build/linux/root.raw")
    args = parser.parse_args()
    try:
        libraries = {}
        for mapping in args.library:
            name, path = mapping.split("=", 1)
            if name in libraries:
                raise ValueError(f"duplicate --library: {name}")
            libraries[name] = Path(path).read_bytes()
        archive, hashes = archive_inputs(args.busybox.read_bytes(), args.dropbear.read_bytes(),
                                         args.dropbearkey.read_bytes(),
                                         args.musl.read_bytes() if args.musl else None,
                                         libraries, args.authorized_key.read_bytes())
        manifest = build_image(archive, hashes, args.output.absolute(), args.mke2fs, args.size_mib)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"rootfs: {error}\n")
    print(f"Built {args.output}: {manifest['rootfs_sha256']}")


if __name__ == "__main__":
    main()
