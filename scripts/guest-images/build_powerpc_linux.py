#!/usr/bin/env python3
"""Build the pinned G3 Linux kernel and tiny static acceptance init on Linux.

Requires an existing powerpc-linux-gnu GCC/binutils toolchain and normal kernel
build dependencies. Inputs are read-only; all generated files stay in --output.
No downloads or package installation occur in this script.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import tarfile

from build_linux_initramfs import entry

ROOT = Path(__file__).resolve().parents[2]
VERSION = "7.3.1"
ARCHIVE_SHA256 = "fa595aad93734f829c963c2a90ef7c3673224fd7fdae7b49406e397cde2de231"
BUILD_TIMEOUT_SECONDS = 1800


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cross-compile", default="powerpc-linux-gnu-")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if platform.system() != "Linux":
        parser.error("run this builder on Linux (an isolated build VM is suitable)")
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    if digest(args.archive) != ARCHIVE_SHA256:
        parser.error("Linux archive does not match the pinned kernel.org checksum")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    source = output / f"linux-{VERSION}"
    extraction_stamp = output / "source.sha256"
    if source.exists() and (not extraction_stamp.is_file() or extraction_stamp.read_text().strip() != ARCHIVE_SHA256):
        parser.error("existing source extraction is incomplete or unrecognized; choose a new output directory")
    if not source.exists():
        with tarfile.open(args.archive) as archive:
            archive.extractall(output, filter="data")
        extraction_stamp.write_text(ARCHIVE_SHA256 + "\n")
    build = output / "kernel"
    build.mkdir(exist_ok=True)
    environment = os.environ.copy()
    environment.update(KBUILD_BUILD_USER="skopjemu", KBUILD_BUILD_HOST="fixture",
                       KBUILD_BUILD_TIMESTAMP="2026-10-30 00:00:00 UTC", KBUILD_BUILD_VERSION="1")
    make = ["make", "-C", str(source), f"O={build}", "ARCH=powerpc", f"CROSS_COMPILE={args.cross_compile}"]
    with (output / "build.log").open("w") as log:
        def run(command):
            subprocess.run(command, env=environment, stdout=log, stderr=subprocess.STDOUT,
                           check=True, timeout=BUILD_TIMEOUT_SECONDS)
        run(make + ["pmac32_defconfig"])
        config = [str(source / "scripts/config"), "--file", str(build / ".config")]
        # PowerMac32 baseline, single 750 with serial console and an initramfs.
        # Keep storage support; desktop/network/audio acceptance has separate scope.
        # Use ttyPZ0 for MacIO SCC. The defconfig's ttyS naming collides with
        # 8250's registered minors and prevents the real console opening.
        for symbol in ("SMP", "ALTIVEC", "MODULES", "DEBUG_INFO", "DEBUG_INFO_BTF", "NET", "SOUND", "DRM", "USB",
                       "SERIAL_PMACZILOG_TTYS", "XMON_DEFAULT"):
            config += ["--disable", symbol]
        for symbol in ("BLK_DEV_INITRD", "RD_GZIP", "DEVTMPFS", "DEVTMPFS_MOUNT", "PROC_FS", "SYSFS",
                       "SERIAL_PMACZILOG", "SERIAL_PMACZILOG_CONSOLE", "ATA", "PATA_MACIO", "EXT4_FS"):
            config += ["--enable", symbol]
        config += ["--set-str", "LOCALVERSION", "-skopjemu-g3", "--disable", "LOCALVERSION_AUTO"]
        run(config)
        run(make + ["olddefconfig"])
        run(make + [f"-j{args.jobs}", "vmlinux"])
        init = output / "init"
        # -nostdlib also suppresses libgcc. PPC32 GCC emits out-of-line GPR
        # save/restore helpers at -Os; link those compiler helpers explicitly
        # without introducing libc or a dynamic loader (GCC Link Options).
        run([args.cross_compile + "gcc", "-Os", "-mcpu=750", "-mno-altivec", "-m32", "-mbig-endian",
             "-ffreestanding", "-fno-builtin", "-fno-stack-protector", "-fno-pie", "-no-pie", "-nostdlib", "-static",
             "-Wl,-e,_start", "-Wl,--build-id=none", str(ROOT / "guests/powerpc/linux_init.c"), "-lgcc", "-o", str(init)])
    binary = init.read_bytes()
    if binary[:7] != b"\x7fELF\x01\x02\x01" or binary[18:20] != b"\x00\x14":
        raise RuntimeError("cross-compiler did not produce a big-endian PPC32 executable")
    records = [entry(".", stat.S_IFDIR | 0o755, inode=1),
               entry("dev", stat.S_IFDIR | 0o755, inode=2),
               entry("dev/console", stat.S_IFCHR | 0o600, inode=3, device=(5, 1)),
               entry("init", stat.S_IFREG | 0o755, binary, inode=4),
               entry("TRAILER!!!", 0, inode=5)]
    initrd = output / "initramfs.cpio"
    initrd.write_bytes(b"".join(records))
    shutil.copyfile(build / "vmlinux", output / "vmlinux")
    config_text = (build / ".config").read_text()
    for required in ("CONFIG_PPC32=y", "CONFIG_PPC_PMAC=y", "CONFIG_SERIAL_PMACZILOG_CONSOLE=y"):
        if required not in config_text.splitlines():
            raise RuntimeError(f"required kernel option missing: {required}")
    for absent in ("CONFIG_ALTIVEC=y", "CONFIG_SMP=y"):
        if absent in config_text.splitlines():
            raise RuntimeError(f"unsupported G3 fixture option enabled: {absent}")
    manifest = {"linux": VERSION, "source_sha256": ARCHIVE_SHA256,
                "compiler": subprocess.check_output([args.cross_compile + "gcc", "--version"], text=True).splitlines()[0],
                "config_sha256": digest(build / ".config"), "kernel_sha256": digest(output / "vmlinux"),
                "init_sha256": digest(init), "initramfs_sha256": digest(initrd),
                "boot_test": "not run"}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Built Linux {VERSION} G3 fixture: {output}")


if __name__ == "__main__":
    main()
