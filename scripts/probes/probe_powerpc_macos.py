#!/usr/bin/env python3
"""Collect a Mac CD boot attempt through the Release PowerMac interpreter or JIT.

This is an observation harness, not an automatic Finder/install acceptance test.
It attaches a read-only CD, no disk, and volatile NVRAM. Desktop milestones must
be recorded separately with actual observations. Use a new evidence directory.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import resource
import shutil
import signal
import subprocess
import time

DEFAULT_TIMEOUT_SECONDS = 1800  # Observer bound, not a guest performance requirement.
STARTUP_GRACE_SECONDS = 30  # The launcher's timeout excludes loading boot inputs.
STOP_GRACE_SECONDS = 10  # Allow normal worker retirement after host SIGTERM.
MAX_TIMEOUT_SECONDS = 86400  # One host day; converted milliseconds fit the CLI.
PROGRESS_INTERVAL_MS = 10000  # Low-volume observations for long OS attempts.


def progress_records(text: str) -> list[dict[str, int]]:
    fields = {"host_elapsed_ns", "epoch", "PC", "instruction_attempts", "guest_ticks", "running", "paused", "waiting"}
    records = []
    current = None
    for line in text.splitlines():
        if line == "powerpc-progress-v1":
            current = {}
        elif line == "powerpc-progress-end":
            if current is not None and current.keys() == fields:
                records.append(current)
            current = None
        elif current is not None:
            key, separator, value = line.partition("=")
            if key not in fields or key in current or not separator or not value.startswith("0x"):
                current = None
                continue
            try:
                current[key] = int(value, 16)
            except ValueError:
                current = None
    return records


def progress_rates(records: list[dict[str, int]]) -> list[dict]:
    rates = []
    for previous, current in zip(records, records[1:]):
        elapsed = current["host_elapsed_ns"] - previous["host_elapsed_ns"]
        attempts = current["instruction_attempts"] - previous["instruction_attempts"]
        # Reset replaces the CPU/counters. Never turn a different epoch or a
        # truncated/regressed counter into a throughput measurement.
        if current["epoch"] != previous["epoch"] or elapsed <= 0 or attempts < 0:
            continue
        elapsed_seconds = elapsed / 1_000_000_000  # Monotonic host nanoseconds to seconds.
        rates.append({"epoch": current["epoch"], "ending_host_ns": current["host_elapsed_ns"],
                      "ending_PC": current["PC"], "million_attempts_per_wall_second": attempts / elapsed_seconds / 1_000_000})
    return rates


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def stop(child: subprocess.Popen) -> bool:
    if child.poll() is not None:
        return False
    child.terminate()
    try:
        child.wait(timeout=STOP_GRACE_SECONDS)
        return False
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=STOP_GRACE_SECONDS)
        return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True, help="Release skopjemu-ppc executable")
    parser.add_argument("--firmware-fixture", type=Path, required=True, help="OpenBIOS directory with manifest.json")
    parser.add_argument("--cdrom", type=Path, required=True)
    parser.add_argument("--provenance", type=Path, required=True, help="CD provenance JSON containing sha256")
    parser.add_argument("--ndrv", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new evidence directory")
    parser.add_argument("--display", choices=("cocoa", "headless"), default="cocoa")
    parser.add_argument("--backend", choices=("interp", "jit"), default="interp")
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args()
    if not 1 <= args.timeout_seconds <= MAX_TIMEOUT_SECONDS:
        parser.error("--timeout-seconds must be between 1 and 86400")

    # Catch accidental selection of the local Debug build.
    # A published product links into build/.yugo/<target>/<profile>/actions/...;
    # preserved executable copies carry no profile, so their Release provenance
    # remains caller supplied.
    parts = args.binary.resolve().parts
    if ".yugo" in parts and "release" not in parts[parts.index(".yugo"):]:
        parser.error("interpreter OS probes require a Release build")
    firmware_dir = args.firmware_fixture.resolve()
    firmware_manifest = json.loads((firmware_dir / "manifest.json").read_text())
    provenance = json.loads(args.provenance.read_text())
    inputs = {"firmware": firmware_dir / "openbios-ppc.elf",
              "cdrom": args.cdrom.resolve(), "ndrv": args.ndrv.resolve()}
    hashes = {name: digest(path) for name, path in inputs.items()}
    if hashes["firmware"] != firmware_manifest["firmware_sha256"]:
        parser.error("firmware does not match its fixture manifest")
    if hashes["cdrom"] != provenance["sha256"]:
        parser.error("CD does not match its provenance hash")

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    bundle = output / "PowerMac Mac OS 9.app"
    contents = bundle / "Contents"
    executable_dir = contents / "MacOS"
    executable_dir.mkdir(parents=True)
    binary = executable_dir / "skopjemu-ppc"
    shutil.copy2(args.binary, binary)
    # A distinct bundle identity makes the live instance discoverable without
    # accidentally relaunching a previously stopped evidence copy.
    bundle_id = "org.skopjemu.probe.macos9." + hashlib.sha256(str(output).encode()).hexdigest()[:12]
    with (contents / "Info.plist").open("xb") as info:
        plistlib.dump({"CFBundleExecutable": binary.name, "CFBundleIdentifier": bundle_id,
                      "CFBundleName": "PowerMac Mac OS 9", "CFBundleDisplayName": "PowerMac Mac OS 9",
                      "CFBundlePackageType": "APPL", "CFBundleVersion": "1",
                      "NSHighResolutionCapable": True}, info)
    shutil.copy2(args.provenance, output / "cd-provenance.json")
    shutil.copy2(firmware_dir / "manifest.json", output / "firmware-manifest.json")
    shutil.copy2(__file__, output / "probe-driver.py")
    revision = subprocess.run(["git", "-C", str(Path(__file__).resolve().parents[2]),
                               "rev-parse", "HEAD"], capture_output=True, text=True)
    command = [str(binary), "--backend", args.backend, "--firmware", str(inputs["firmware"]), "--ram-mib", "256",
               "--cdrom", str(inputs["cdrom"]), "--boot", "cdrom", "--display", args.display,
               "--vga-ndrv", str(inputs["ndrv"]), "--timeout-ms", str(args.timeout_seconds * 1000),
               "--progress-ms", str(PROGRESS_INTERVAL_MS),
               "--screenshot", str(output / "final.ppm"),
               "--failure-state", str(output / "failure.values"),
               "--timeout-state", str(output / "timeout.values")]
    if args.backend == "jit":
        command.append("--jit-stats")
    report = {"outcome": "running", "acceptance": "unassessed; manual desktop evidence required",
              "command": command, "bundle_id": bundle_id, "backend": args.backend,
              "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "repository_revision_at_launch": revision.stdout.strip() if revision.returncode == 0 else None,
              "probe_sha256": digest(output / "probe-driver.py"),
              "original_binary": str(args.binary.resolve()), "binary_sha256": digest(binary),
              "disk": "absent", "nvram": "volatile", "input": "ADB relative",
              "display_scaling": "none", "timeout_seconds": args.timeout_seconds,
              "inputs": {name: {"path": str(path), "sha256": hashes[name]} for name, path in inputs.items()}}
    result_path = output / "run.json"
    result_path.write_text(json.dumps(report, indent=2) + "\n")
    cancelled = []
    previous_handlers = {}
    for number in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[number] = signal.signal(number, lambda received, frame: cancelled.append(received))
    # Measure only the emulated process, after fixture/hash/revision work.
    # Wall time also includes periods when other host work deschedules it.
    before_cpu = resource.getrusage(resource.RUSAGE_CHILDREN)
    started = time.monotonic()
    # Timestamp the emulator launch separately from fixture hashing/copying so
    # external desktop observations can measure boot, not harness preparation.
    report["launch_monotonic_ns"] = time.monotonic_ns()
    report["launch_unix_ns"] = time.time_ns()
    report["host_load_at_launch"] = list(os.getloadavg())
    child = None
    print(f"Mac CD probe running; manual assessment required; evidence: {output}", flush=True)
    try:
        with (output / "serial.log").open("xb") as serial, (output / "diagnostics.log").open("xb") as diagnostics:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=serial, stderr=diagnostics)
            report["pid"] = child.pid
            result_path.write_text(json.dumps(report, indent=2) + "\n")
            deadline = started + args.timeout_seconds + STARTUP_GRACE_SECONDS
            while child.poll() is None:
                if cancelled or time.monotonic() >= deadline:
                    report["host_watchdog_expired"] = not bool(cancelled)
                    report["forced_termination"] = stop(child)
                    break
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
    except Exception as error:
        report["harness_error"] = str(error)
    finally:
        if child is not None:
            report["forced_termination"] = stop(child) or report.get("forced_termination", False)
            report["exit_code"] = child.returncode
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        after_cpu = resource.getrusage(resource.RUSAGE_CHILDREN)
        report["process_cpu_seconds"] = round(
            after_cpu.ru_utime + after_cpu.ru_stime - before_cpu.ru_utime - before_cpu.ru_stime, 3)
        report["cancelled_signals"] = cancelled
        report["artifacts"] = {name: digest(output / name) for name in
                               ("serial.log", "diagnostics.log", "final.ppm", "failure.values", "timeout.values")
                               if (output / name).is_file()}
        diagnostics_path = output / "diagnostics.log"
        if diagnostics_path.exists():
            records = progress_records(diagnostics_path.read_text(errors="replace"))
            report["progress"] = records
            report["instruction_rates"] = progress_rates(records)
        if "harness_error" in report:
            report["outcome"] = "harness_error"
        elif cancelled:
            report["outcome"] = "cancelled"
        elif "failure.values" in report["artifacts"] or report.get("exit_code") not in (0, 124):
            report["outcome"] = "runtime_failure"
        elif report.get("host_watchdog_expired") or report.get("exit_code") == 124:
            report["outcome"] = "timeout"
        else:
            report["outcome"] = "clean_stop"
        result_path.write_text(json.dumps(report, indent=2) + "\n")
        for number, previous in previous_handlers.items():
            signal.signal(number, previous)
    print(f"Mac CD probe: {report['outcome']}; no automatic boot/install acceptance", flush=True)
    return {"clean_stop": 0, "timeout": 124, "cancelled": 130}.get(report["outcome"], 1)


if __name__ == "__main__":
    raise SystemExit(main())
