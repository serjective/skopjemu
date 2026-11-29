#!/usr/bin/env python3
"""Build a deterministic serial-shell initramfs from supplied AArch64 binaries.

Accepts static BusyBox, or musl-linked BusyBox plus its matching --musl loader.
No downloads, root privileges, mounts, or changes to the input files are needed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import stat
import struct

ROOT = Path(__file__).resolve().parents[2]
MUSL_PATH = "/lib/ld-musl-aarch64.so.1"
ELF_MACHINE_AARCH64 = 183  # ELF gABI e_machine assignment, EM_AARCH64
PT_INTERP = 3  # program header containing the NUL-terminated dynamic loader path


def interpreter(data):
    # ELF64: 64-byte header; e_ident class=2, data=1 (LE), version=1.
    if len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01":
        raise ValueError("expected a little-endian ELF64 binary")
    # e_machine at +18, e_phoff at +32, e_phentsize/e_phnum at +54/+56.
    if struct.unpack_from("<H", data, 18)[0] != ELF_MACHINE_AARCH64:
        raise ValueError("expected an AArch64 binary")
    table = struct.unpack_from("<Q", data, 32)[0]
    entry_size, count = struct.unpack_from("<HH", data, 54)
    # Each ELF64 program header is two u32s followed by six u64s (56 bytes).
    if entry_size != 56 or table + count * entry_size > len(data):
        raise ValueError("invalid ELF program-header table")
    for index in range(count):
        kind, _, offset, _, _, size, _, _ = struct.unpack_from("<II6Q", data, table + index * entry_size)
        if kind == PT_INTERP:
            if offset + size > len(data) or size < 2 or data[offset + size - 1] != 0:
                raise ValueError("invalid ELF interpreter path")
            return data[offset:offset + size - 1].decode()
    return None


def entry(name, mode, data=b"", *, inode, device=(0, 0)):
    # Linux initramfs accepts the SVR4 'newc' format: magic, thirteen 8-digit
    # hexadecimal fields, NUL-terminated name, and separately 4-byte-padded data.
    # ino,mode,uid,gid,nlink,mtime,filesize,devmajor,devminor,rdevmajor,
    # rdevminor,namesize,check. Root ownership, one link, zero timestamp/check.
    fields = (inode, mode, 0, 0, 1, 0, len(data), 0, 0, *device, len(name) + 1, 0)
    header = b"070701" + b"".join(f"{value:08x}".encode() for value in fields)
    named = header + name.encode() + b"\0"
    return named + bytes(-len(named) % 4) + data + bytes(-len(data) % 4)


INIT_TEMPLATE = """#!/bin/sh
export PATH=/bin
mount -t proc proc /proc || exit 1
mount -t sysfs sysfs /sys || exit 1
mount -t devtmpfs devtmpfs /dev || exit 1
export PS1='skopjemu-linux# '
echo SKOPJEMU_LINUX_READY
exec setsid sh -c 'exec sh -i </dev/{console} >/dev/{console} 2>&1'
"""
# Interactive shell device. Skopjemu's virt machines expose a PL011 UART
# (ttyAMA0). Apple's Virtualization.framework has no PL011; its only serial
# device is a virtio console port, which Linux names hvc0
# (drivers/char/virtio_console.c, CONFIG_VIRTIO_CONSOLE). The default keeps
# existing archives byte-identical.
CONSOLES = ("ttyAMA0", "hvc0")


def init_script(console):
    if console not in CONSOLES:
        raise ValueError(f"unsupported console {console!r}")
    return INIT_TEMPLATE.format(console=console).encode()


# The default PL011 script, kept for fixtures that derive their own /init.
INIT = init_script("ttyAMA0")

# BusyBox's DHCP client delegates interface/route/DNS configuration to a script.
# Keep networking opt-in: /init does not invoke udhcpc automatically.
DHCP_SCRIPT = b"""#!/bin/sh
case "$1" in
deconfig)
    /bin/busybox ifconfig "$interface" 0.0.0.0
    ;;
bound|renew)
    /bin/busybox ifconfig "$interface" "$ip" netmask "$subnet" up || exit 1
    /bin/busybox route del default dev "$interface" 2>/dev/null || true
    for gateway in $router; do
        /bin/busybox route add default gw "$gateway" dev "$interface" || exit 1
        break
    done
    : >/etc/resolv.conf
    for server in $dns; do echo "nameserver $server" >>/etc/resolv.conf; done
    ;;
esac
"""


def build(busybox, musl=None, console="ttyAMA0"):
    loader = interpreter(busybox)
    if loader is not None and (loader != MUSL_PATH or musl is None):
        raise ValueError("dynamic BusyBox requires its matching AArch64 musl via --musl")
    if musl is not None:
        if loader is None:
            raise ValueError("--musl is unnecessary for static BusyBox")
        if interpreter(musl) is not None:
            raise ValueError("musl loader must not itself require an ELF interpreter")
    archive = bytearray()
    inode = 0

    def add(name, mode, data=b"", device=(0, 0)):
        nonlocal inode
        inode += 1
        archive.extend(entry(name, mode, data, inode=inode, device=device))

    for directory in ("bin", "lib", "dev", "proc", "sys", "tmp", "etc"):
        add(directory, stat.S_IFDIR | 0o755)
    # Linux /dev/console is character major 5, minor 1 (devices.txt); PID 1's
    # initial standard streams use it before devtmpfs populates /dev.
    add("dev/console", stat.S_IFCHR | 0o600, device=(5, 1))
    add("bin/busybox", stat.S_IFREG | 0o755, busybox)
    for applet in ("sh", "mount", "uname", "cat", "poweroff", "reboot", "sleep", "setsid", "ls"):
        add("bin/" + applet, stat.S_IFLNK | 0o777, b"busybox")
    if musl is not None:
        add(MUSL_PATH.lstrip("/"), stat.S_IFREG | 0o755, musl)
        add("lib/libc.musl-aarch64.so.1", stat.S_IFLNK | 0o777, b"ld-musl-aarch64.so.1")
    add("init", stat.S_IFREG | 0o755, init_script(console))
    add("etc/udhcpc.script", stat.S_IFREG | 0o755, DHCP_SCRIPT)
    add("TRAILER!!!", 0)
    return bytes(archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--busybox", type=Path, required=True)
    parser.add_argument("--musl", type=Path)
    parser.add_argument("--output", type=Path, default=ROOT / "build/linux/shell.cpio")
    parser.add_argument("--console", choices=CONSOLES, default="ttyAMA0",
                        help="shell device: ttyAMA0 (Skopjemu PL011) or hvc0 (virtio console)")
    args = parser.parse_args()
    busybox = args.busybox.read_bytes()
    musl = args.musl.read_bytes() if args.musl else None
    archive = build(busybox, musl, args.console)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(archive)
    hashes = {"busybox": hashlib.sha256(busybox).hexdigest(), "initramfs": hashlib.sha256(archive).hexdigest()}
    if args.console != "ttyAMA0":
        hashes["console"] = args.console
    if musl is not None:
        hashes["musl"] = hashlib.sha256(musl).hexdigest()
    args.output.with_suffix(".json").write_text(json.dumps(hashes, indent=2) + "\n")
    print(f"Built {args.output}: {len(archive)} bytes")


if __name__ == "__main__":
    main()
