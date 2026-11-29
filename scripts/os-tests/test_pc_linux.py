#!/usr/bin/env python3
"""Boot a supplied x86-64 Linux kernel to a tiny PID 1, then request ACPI S5.

Use a Release emulator for this opt-in OS test. Requires Clang and LLD; no
downloads, libc, external rootfs, mounted filesystems or attached disk images.
This is an initramfs/syscall smoke test, not interactive-shell acceptance.
"""
import argparse
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_initramfs import entry

ROOT = Path(__file__).resolve().parents[2]
READY = b"SKOPJEMU_PC_LINUX_PID1_OK"
DEFAULT_TIMEOUT_MS = 600000  # Ten-minute bound for a full Release OS probe.
CANCELLATION_GRACE_SECONDS = 15  # Allow the emulator to retire its worker after its own deadline.


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "build/pc-linux-smoke")
    parser.add_argument("--backend", choices=("interp", "jit"), default="jit")
    parser.add_argument("--timeout-ms", type=int, default=DEFAULT_TIMEOUT_MS)
    parser.add_argument("--clang", default="clang")
    parser.add_argument("--linker", default="ld.lld")
    args = parser.parse_args()
    if args.timeout_ms <= 0:
        parser.error("--timeout-ms must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    source = ROOT / "guests/x86/linux_init.S"
    init = output / "init"
    initrd = output / "init.cpio"
    subprocess.run([args.clang, "--target=x86_64-linux-gnu", "-c", str(source),
                    "-o", str(output / "init.o")], check=True)
    subprocess.run([args.linker, "-static", "-e", "_start", "-o", str(init),
                    str(output / "init.o")], check=True)
    # The newc archive writer is architecture-neutral. Major 5/minor 1 is
    # /dev/console; Linux opens PID 1's standard streams before execve(/init).
    archive = entry("dev", stat.S_IFDIR | 0o755, inode=1)
    archive += entry("dev/console", stat.S_IFCHR | 0o600, inode=2, device=(5, 1))
    archive += entry("init", stat.S_IFREG | 0o755, init.read_bytes(), inode=3)
    archive += entry("TRAILER!!!", 0, inode=4)
    initrd.write_bytes(archive)
    binary = args.binary.resolve()
    kernel = args.kernel.resolve()
    command = [str(binary), "--kernel", str(kernel), "--initrd", str(initrd),
               "--append", "console=ttyS0,115200 earlycon=uart8250,io,0x3f8,115200n8 nokaslr",
               "--backend", args.backend, "--timeout-ms", str(args.timeout_ms)]
    # Capture identities before starting: a separate build may replace the
    # executable on disk while this process still runs the original mapping.
    record = {"command": command, "binary_sha256": digest(binary),
              "kernel_sha256": digest(kernel), "initrd_sha256": digest(initrd),
              "source_sha256": digest(source)}
    started = time.monotonic()
    with (output / "serial.log").open("wb") as stdout, (output / "stderr.log").open("wb") as stderr:
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=stdout,
                                    stderr=stderr, timeout=args.timeout_ms / 1000 + CANCELLATION_GRACE_SECONDS)
            record["exit_code"] = result.returncode
        except subprocess.TimeoutExpired:
            record["host_timeout"] = True
    record["elapsed_seconds"] = time.monotonic() - started
    serial = (output / "serial.log").read_bytes()
    record["pid1_marker"] = serial.count(READY) == 1
    record["passed"] = (record.get("exit_code") == 0 and record["pid1_marker"]
                        and b"Kernel panic" not in serial
                        and not (output / "stderr.log").read_bytes())
    (output / "result.json").write_text(json.dumps(record, indent=2) + "\n")
    if not record["passed"]:
        raise SystemExit(f"PC Linux smoke test failed; see {output / 'result.json'} and serial/stderr logs")
    print(f"PC Linux PID 1, syscalls and poweroff passed; evidence: {output}")


if __name__ == "__main__":
    main()
