#!/usr/bin/env python3
"""Boot a saved direct-Linux profile through the manager and power off."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_initramfs import entry, init_script
from test_linux import Guest, ROOT

APPLE_BOOT_SECONDS = 60
PC_BOOT_SECONDS = 600
COMMAND_SECONDS = 30


def pc_settings(fixture, work):
    manifest = json.loads((fixture / "manifest.json").read_text())
    kernel, initrd, disk = (fixture / name for name in ("bzImage", "init.cpio", "root.raw"))
    for path, key in ((kernel, "kernel_sha256"), (initrd, "initrd_sha256"), (disk, "rootfs_sha256")):
        with path.open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == manifest[key], path
    writable = work / "disk.raw"
    shutil.copyfile(disk, writable)
    settings = {
        "boot": {"kernel": str(kernel), "initrd": str(initrd), "append": manifest["kernel_append"]},
        "disk": {"path": writable.name, "mode": "persistent"},
        "backend": "jit",
    }
    return settings, b"skopjemu-pc# ", PC_BOOT_SECONDS


def apple_settings(kernel, initrd, work):
    # Replace /init with the existing fixture's hvc0 variant. The overlay
    # inode numbers sit outside the range used by the base archive.
    archive = work / "shell-hvc0.cpio"
    archive.write_bytes(initrd.read_bytes() + entry("init", 0o100755, init_script("hvc0"), inode=9000)
                        + entry("TRAILER!!!", 0, inode=9001))
    settings = {"boot": {"kernel": str(kernel), "initrd": archive.name}}
    return settings, b"skopjemu-linux# ", APPLE_BOOT_SECONDS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for path in ("binary", "manager", "kernel", "initrd", "fixture"):
        parser.add_argument(f"--{path}", type=Path, required=path in ("binary", "manager"))
    parser.add_argument("--machine", choices=("apple-virt", "pc-x86-v1"), required=True)
    args = parser.parse_args()
    if args.machine == "pc-x86-v1" and not args.fixture:
        parser.error("PC boot requires --fixture")
    if args.machine == "apple-virt" and (not args.kernel or not args.initrd):
        parser.error("Apple Virtualization boot requires --kernel and --initrd")

    def manager(*argv):
        result = subprocess.run([str(args.manager.resolve()), *map(str, argv)],
                                capture_output=True, timeout=COMMAND_SECONDS)
        assert result.returncode == 0, result.stderr
        return result.stdout

    with tempfile.TemporaryDirectory(prefix="mg-os-", dir=ROOT / "build") as temporary:
        work = Path(temporary)
        if args.machine == "pc-x86-v1":
            settings, prompt, boot_timeout = pc_settings((ROOT / args.fixture).resolve(), work)
        else:
            settings, prompt, boot_timeout = apple_settings(
                (ROOT / args.kernel).resolve(), (ROOT / args.initrd).resolve(), work)
        profile = work / "linux.json"
        control = work / "control"
        profile.write_text(json.dumps({
            "version": 1, "name": "Linux smoke test", "machine": args.machine,
            "binary": str(args.binary.resolve()), "monitor": control.name,
            "runtime": {"directory": "runs"}, **settings,
        }), encoding="utf-8")
        guest = Guest([str(args.manager.resolve()), "run", str(profile)])
        try:
            guest.expect(prompt, timeout=boot_timeout)
            status = json.loads(manager("monitor", profile, "status"))
            assert status["state"] == "running", status
            start = len(guest.stdout)
            guest.send(b"printf 'MANAGER_BOOT_%s\\n' OK\n")
            guest.expect(b"MANAGER_BOOT_OK", start=start, timeout=COMMAND_SECONDS)
            guest.send(b"sync; poweroff -f\n")
            if args.machine == "pc-x86-v1":
                guest.expect(b"reboot: Power down", timeout=COMMAND_SECONDS)
            guest.finish()
            run, = (work / "runs").glob("run-*")
            result = json.loads((run / "result.json").read_bytes())
            assert result["guest_exit_code"] == 0 and result["error"] is None, result
            assert not control.exists(), "monitor endpoint survived exit"
        finally:
            guest.close()
            for stream in (guest.process.stdin, guest.process.stdout, guest.process.stderr):
                stream.close()
    print(f"{args.machine} direct Linux through skopjemu-mgnt passed")


if __name__ == "__main__":
    main()
