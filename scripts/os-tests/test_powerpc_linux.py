#!/usr/bin/env python3
"""Check the pinned Linux G3 fixture through the production PowerMac launcher.

This is an explicit OS integration check, separate from component tests and the
QEMU fixture reference. It retains an exact launcher copy and boot evidence in a
new output directory. No media is written and no desktop is opened.
Use the Release build for interpreter OS acceptance; Debug is for focused checks.
"""
import argparse
import hashlib
import json
import re
import resource
from pathlib import Path
import shutil
import subprocess
import time

EXPECTED_RELEASE = "7.3.1-skopjemu-g3"
DEFAULT_TIMEOUT_SECONDS = 1800  # Interpreter/OpenBIOS boot, not a speed requirement.
STARTUP_GRACE_SECONDS = 30  # CLI timeout excludes initial file loading.
STOP_GRACE_SECONDS = 10  # Allow the owned worker to retire after SIGTERM.


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stop(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(timeout=STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=STOP_GRACE_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--backend", choices=("interp", "jit"), default="interp")
    parser.add_argument("--jit-policy", choices=("eager", "adaptive"), help="JIT compilation policy (default eager)")
    parser.add_argument("--fixture", type=Path, required=True, help="pinned Linux fixture directory")
    parser.add_argument("--firmware-fixture", type=Path, required=True, help="OpenBIOS directory with manifest.json")
    parser.add_argument("--output", type=Path, required=True, help="new evidence directory")
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args()
    if not 1 <= args.timeout_seconds <= 86400:  # At most one host day; milliseconds fit the CLI's numeric bound.
        parser.error("--timeout-seconds must be between 1 and 86400")

    linux = args.fixture.resolve()
    firmware = args.firmware_fixture.resolve()
    manifest = json.loads((linux / "manifest.json").read_text())
    firmware_manifest = json.loads((firmware / "manifest.json").read_text())
    inputs = {"kernel": linux / "vmlinux", "initramfs": linux / "initramfs.cpio",
              "firmware": firmware / "openbios-ppc.elf"}
    for name, path in inputs.items():
        source_manifest = firmware_manifest if name == "firmware" else manifest
        if digest(path) != source_manifest[name + "_sha256"]:
            parser.error(f"{name} does not match its fixture manifest")

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    binary = output / "skopjemu-ppc"
    shutil.copy2(args.binary, binary)
    command = [str(binary), "--backend", args.backend, "--firmware", str(inputs["firmware"]),
               "--kernel", str(inputs["kernel"]), "--initrd", str(inputs["initramfs"]),
               "--append", "console=ttyPZ0 rdinit=/init panic=-1", "--ram-mib", "256",
               "--display", "none", "--timeout-ms", str(args.timeout_seconds * 1000),
               "--failure-state", str(output / "failure.values")]
    if args.backend == "jit":
        command.append("--jit-stats")
        if args.jit_policy:
            command += ["--jit-policy", args.jit_policy]
    report = {"passed": False, "backend": f"Skopjemu PowerPC {args.backend}", "command": command,
              "original_binary": str(args.binary.resolve()), "binary_sha256": digest(binary),
              "inputs": {name: {"path": str(path), "sha256": digest(path)} for name, path in inputs.items()}}
    result_path = output / "result.json"
    result_path.write_text(json.dumps(report, indent=2) + "\n")
    started = time.monotonic()
    usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    print(f"Linux boot check running; evidence: {output}", flush=True)
    with (output / "serial.log").open("xb") as serial_file, (output / "diagnostics.log").open("xb") as diagnostics:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=serial_file, stderr=diagnostics)
        try:
            try:
                child.wait(timeout=args.timeout_seconds + STARTUP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                report["host_watchdog_expired"] = True
                stop(child)
        finally:
            stop(child)  # Also retire this child on a test exception or keyboard interruption.

    serial = (output / "serial.log").read_bytes()
    usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
    required = (f"SKOPJEMU_PPC_LINUX_READY {EXPECTED_RELEASE} ppc".encode(),
                b"SKOPJEMU_PPC_LINUX_POWEROFF", b"reboot: Power down")
    report.update(exit_code=child.returncode, elapsed_seconds=round(time.monotonic() - started, 3),
                  process_cpu_seconds=round(usage_after.ru_utime + usage_after.ru_stime
                                            - usage_before.ru_utime - usage_before.ru_stime, 3),
                  serial_sha256=digest(output / "serial.log"),
                  diagnostics_sha256=digest(output / "diagnostics.log"),
                  missing_markers=[marker.decode() for marker in required if marker not in serial])
    report["passed"] = (child.returncode == 0 and not report.get("host_watchdog_expired", False)
                        and not report["missing_markers"] and b"Kernel panic" not in serial
                        and b"_FAILED" not in serial)
    if args.backend == "jit":
        summaries = re.findall(r"^PowerPC JIT: (.+)$", (output / "diagnostics.log").read_text(), re.MULTILINE)
        report["jit_statistics"] = [dict((key, int(value)) for key, value in re.findall(r"(\w+)=(\d+)", line))
                                    for line in summaries]
        # A fallback-only run is not acceptance of generated host execution.
        if not any(row.get("native", 0) > 0 for row in report["jit_statistics"]):
            report["passed"] = False
    failure = output / "failure.values"
    if failure.exists():
        report["failure_sha256"] = digest(failure)
        report["passed"] = False
    result_path.write_text(json.dumps(report, indent=2) + "\n")
    if not report["passed"]:
        raise RuntimeError(f"Linux did not reach PID 1 and power off successfully; see {output}")
    print(f"Linux {EXPECTED_RELEASE} reached PID 1 and powered off in {report['elapsed_seconds']} seconds")


if __name__ == "__main__":
    main()
