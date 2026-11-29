#!/usr/bin/env python3
"""Build an offline, pinned i686/x86-64 Linux driver/initramfs/ext4 shell fixture.

Supply the two APKs listed in PACKAGES. No downloads, host mounts, package
installation or privileged device-node creation occur. Outputs must be new.
"""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import stat
import struct
import tarfile

from build_linux_initramfs import DHCP_SCRIPT, entry
from build_linux_rootfs import BUILD_EPOCH, build_image

BASE_URL = "https://dl-cdn.alpinelinux.org/alpine/v3.22/main/"
KERNEL_PACKAGE = "linux-lts-6.12.117-r0.apk"
BUSYBOX_PACKAGE = "busybox-static-1.37.0-r20.apk"
PACKAGES = {"x86_64": {
    KERNEL_PACKAGE: "2fe9ee0767aa6fe7e75ddc02358d624d9c35b9ed01fce31884716241d8ee63a0",
    BUSYBOX_PACKAGE: "488ad6efd04b5a722719e79f8e0dcc2c24afd6758867af3ce41b04839e60c74b",
}, "i686": {
    KERNEL_PACKAGE: "c47188c4e243739f612e536fce1e0c0af271e95047b0756dfd53d50c83bbf782",
    BUSYBOX_PACKAGE: "1c7ed0ce5f367dbab335bb66d32b8762be4deea969b19190382a65c01314825c",
}}
REPOSITORY_ARCH = {"x86_64": "x86_64", "i686": "x86"}
RELEASE = "6.12.117-0-lts"
# Runtime dependencies are not all represented in modules.dep: ext4 requests
# CRC32C by name, and udhcpc opens an AF_PACKET socket. This fixture uses insmod
# rather than a full module auto-loader, so include both providers explicitly.
MODULES = ("ata_piix", "sd_mod", "crc32c_generic", "ext4", "virtio_pci", "virtio_net",
           "af_packet", "psmouse", "evdev")
APPEND = "console=ttyS0,115200 earlycon=uart8250,io,0x3f8,115200n8 nokaslr"
# ELF gABI class and machine identifiers, independent of host architecture.
ELF_ARCH = {"x86_64": (2, 62), "i686": (1, 3)}  # ELFCLASS64/32, EM_X86_64/386.
APPLET_NAMES = ("sh mount umount mkdir cat ls echo sleep sync reboot poweroff hostname "
                "ifconfig route udhcpc rm mv cp chmod kill killall ps uname dd sha256sum "
                "touch stat grep env setsid insmod switch_root od wc head tr sed awk "
                "cut sort readlink stty nc wget nslookup ping timeout test").split()

BOOT_INIT = b"""#!/bin/sh
set -eu
export PATH=/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
/bin/sh /etc/load-drivers
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    [ -b /dev/sda ] && break
    sleep 1
done
mount -t ext4 -o rw /dev/sda /newroot
mount --move /dev /newroot/dev
mount --move /proc /newroot/proc
mount --move /sys /newroot/sys
exec switch_root /newroot /sbin/init
"""

ROOT_INIT = b"""#!/bin/sh
set -eu
export PATH=/bin:/sbin
mount -t tmpfs tmpfs /tmp
mount -t tmpfs tmpfs /run
export PS1='skopjemu-pc# '
echo SKOPJEMU_PC_DISK_SHELL_READY
exec setsid sh -c 'exec sh -i </dev/ttyS0 >/dev/ttyS0 2>&1'
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def package(path, arch):
    data = path.read_bytes()
    if digest(data) != PACKAGES[arch][path.name]:
        raise ValueError(f"package identity mismatch: {path}")
    archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    # APK v2 is concatenated gzip/tar streams (signature, control, payload).
    archive.ignore_zeros = True
    return archive


def elf(data, arch, *, executable=False):
    elf_class, machine = ELF_ARCH[arch]
    header_bytes = 64 if elf_class == 2 else 52
    if len(data) < header_bytes or data[:7] != b"\x7fELF" + bytes((elf_class, 1, 1)):
        raise ValueError(f"fixture needs little-endian {arch} ELF")
    if struct.unpack_from("<H", data, 18)[0] != machine:
        raise ValueError(f"fixture binary is not {arch}")
    if executable:
        # e_phoff/e_phentsize/e_phnum and program-header sizes differ by class.
        if elf_class == 2:
            table = struct.unpack_from("<Q", data, 32)[0]
            size, count = struct.unpack_from("<HH", data, 54)
            expected_size = 56
        else:
            table = struct.unpack_from("<I", data, 28)[0]
            size, count = struct.unpack_from("<HH", data, 42)
            expected_size = 32
        if size != expected_size or table + size * count > len(data):
            raise ValueError("invalid ELF program headers")
        for index in range(count):
            if struct.unpack_from("<I", data, table + index * size)[0] == 3:  # PT_INTERP
                raise ValueError("BusyBox must be static")


def driver_files(archive, members, arch, modules=MODULES):
    prefix = f"lib/modules/{RELEASE}/"
    dependencies = {}
    for line in archive.extractfile(members[prefix + "modules.dep"]).read().decode().splitlines():
        name, needed = line.split(":", 1)
        dependencies[name] = needed.split()
    by_name = {Path(name).name.removesuffix(".ko.gz"): name for name in dependencies}
    ordered = []
    visiting = set()

    def add(name):
        if name in ordered:
            return
        if name in visiting:
            raise ValueError("cyclic module dependencies")
        visiting.add(name)
        for dependency in dependencies[name]:
            add(dependency)
        visiting.remove(name)
        ordered.append(name)

    for name in modules:
        add(by_name[name])
    files = {}
    commands = ["#!/bin/sh", "set -eu"]
    for name in ordered:
        data = gzip.decompress(archive.extractfile(members[prefix + name]).read())
        elf(data, arch)
        destination = "drivers/" + Path(name).name.removesuffix(".gz")
        if destination in files:
            raise ValueError("ambiguous module basename")
        files[destination] = (stat.S_IFREG | 0o644, data)
        commands.append("/bin/busybox insmod /" + destination)
    files["etc/load-drivers"] = (stat.S_IFREG | 0o755, ("\n".join(commands) + "\n").encode())
    return files, ordered


def common_files(busybox):
    files = {name: (stat.S_IFDIR | 0o755, b"") for name in
             ("bin", "sbin", "etc", "dev", "proc", "sys", "run", "tmp", "root")}
    files["tmp"] = (stat.S_IFDIR | 0o1777, b"")
    files["dev/console"] = (stat.S_IFCHR | 0o600, b"")
    files["bin/busybox"] = (stat.S_IFREG | 0o755, busybox)
    for name in APPLET_NAMES:
        files["bin/" + name] = (stat.S_IFLNK | 0o777, b"busybox")
    return files


def cpio(files):
    result = bytearray()
    for inode, (name, (mode, data)) in enumerate(sorted(files.items()), 1):
        result.extend(entry(name, mode, data, inode=inode,
                            device=(5, 1) if name == "dev/console" else (0, 0)))
    result.extend(entry("TRAILER!!!", 0, inode=len(files) + 1))
    return bytes(result)


def root_tar(files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, (mode, data) in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.mode, member.uid, member.gid = stat.S_IMODE(mode), 0, 0
            member.mtime = BUILD_EPOCH
            if stat.S_ISDIR(mode):
                member.type = tarfile.DIRTYPE
            elif stat.S_ISLNK(mode):
                member.type, member.linkname = tarfile.SYMTYPE, data.decode()
            elif stat.S_ISCHR(mode):
                member.type, member.devmajor, member.devminor = tarfile.CHRTYPE, 5, 1
            else:
                member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mke2fs", type=Path, required=True)
    parser.add_argument("--arch", choices=PACKAGES, default="x86_64")
    parser.add_argument("--compat-inputs", type=Path,
                        help="add pinned i686 BusyBox applications to an x86-64 root disk")
    args = parser.parse_args()
    if args.compat_inputs and args.arch != "x86_64":
        parser.error("--compat-inputs requires an x86-64 kernel")
    # Exclusive directory creation protects persistent disks and evidence.
    args.output.mkdir(parents=True, exist_ok=False)
    with package(args.inputs / KERNEL_PACKAGE, args.arch) as archive:
        members = {member.name: member for member in archive}
        kernel = archive.extractfile(members["boot/vmlinuz-lts"]).read()
        config = archive.extractfile(members[f"boot/config-{RELEASE}"]).read()
        drivers, module_order = driver_files(archive, members, args.arch)
    if args.compat_inputs and b"CONFIG_IA32_EMULATION=y\n" not in config:
        raise ValueError("compatibility applications require CONFIG_IA32_EMULATION")
    with package(args.inputs / BUSYBOX_PACKAGE, args.arch) as archive:
        members = {member.name: member for member in archive}
        busybox = archive.extractfile(members["bin/busybox.static"]).read()
    elf(busybox, args.arch, executable=True)
    boot = common_files(busybox)
    boot.update(drivers)
    boot["drivers"] = (stat.S_IFDIR | 0o755, b"")
    boot["newroot"] = (stat.S_IFDIR | 0o755, b"")
    boot["init"] = (stat.S_IFREG | 0o755, BOOT_INIT)
    initrd = cpio(boot)
    root = common_files(busybox)
    root["sbin/init"] = (stat.S_IFREG | 0o755, ROOT_INIT)
    root["etc/udhcpc.script"] = (stat.S_IFREG | 0o755, DHCP_SCRIPT)
    root["etc/passwd"] = (stat.S_IFREG | 0o644, b"root:x:0:0:root:/root:/bin/sh\n")
    root["etc/group"] = (stat.S_IFREG | 0o644, b"root:x:0:\n")
    root["etc/hosts"] = (stat.S_IFREG | 0o644, b"127.0.0.1 localhost\n")
    compat = None
    if args.compat_inputs:
        with package(args.compat_inputs / BUSYBOX_PACKAGE, "i686") as archive:
            compat_box = archive.extractfile("bin/busybox.static").read()
        elf(compat_box, "i686", executable=True)
        for directory in ("opt", "opt/i686", "opt/i686/bin"):
            root[directory] = (stat.S_IFDIR | 0o755, b"")
        root["opt/i686/bin/busybox"] = (stat.S_IFREG | 0o755, compat_box)
        for name in APPLET_NAMES:
            root["opt/i686/bin/" + name] = (stat.S_IFLNK | 0o777, b"busybox")
        compat = {"busybox_sha256": digest(compat_box), "package": BUSYBOX_PACKAGE,
                  "package_sha256": PACKAGES["i686"][BUSYBOX_PACKAGE],
                  "url": BASE_URL + "x86/" + BUSYBOX_PACKAGE}
    hashes = {name: digest(data) for name, (_, data) in root.items() if data}
    disk = build_image(root_tar(root), hashes, args.output / "root.raw", args.mke2fs,
                       profile="pc-x86-v1-linux-shell", kernel_append=APPEND)
    for name, data in (("bzImage", kernel), ("config", config), ("init.cpio", initrd)):
        (args.output / name).write_bytes(data)
    record = {"format": 2, "arch": args.arch, "release": RELEASE, "kernel_append": APPEND,
              "packages": {name: {"url": BASE_URL + REPOSITORY_ARCH[args.arch] + "/" + name, "sha256": sha}
                           for name, sha in PACKAGES[args.arch].items()},
              "kernel_sha256": digest(kernel), "initrd_sha256": digest(initrd),
              "busybox_sha256": digest(busybox), "modules": module_order,
              "rootfs_sha256": disk["rootfs_sha256"]}
    if compat:
        record["compat_i686"] = compat
    (args.output / "manifest.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"Built pinned PC Linux fixture: {args.output}")


if __name__ == "__main__":
    main()
