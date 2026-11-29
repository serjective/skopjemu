#!/usr/bin/env python3
"""Exercise the standalone production PowerMac session with synthetic ROMs only."""
import argparse
import os
from pathlib import Path
import pty
import select
import signal
import stat
import struct
import subprocess
import tempfile
import termios
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_powerpc_display import STOP, fixture, load, read, store
from test_powerpc_firmware_probe import ELF_HEADER_BYTES, RESET_VECTOR, rom
from probe_powerpc_macos import progress_records, progress_rates

# Independently encoded main UniNorth selector/data addresses and the
# MacIO selector for device 12, function 0.
PCI_SELECT = 0xF2800000
PCI_DATA = 0xF2C00000
MACIO_SELECT = 0x80006000
MACIO_BASE = 0x80000000
SCC_CONTROL = MACIO_BASE + 0x13020
SCC_DATA = SCC_CONTROL + 16
FW_CFG = 0xF0000510
NVRAM_CELL = 0x1800
NVRAM_ADDRESS = 0xFFE00000 + NVRAM_CELL * 2  # NewWorld byte cells have stride two.
HOST_TIMEOUT = 20  # Seconds; bounds failed tests independently of guest progress.
SPIN = 0x48000000  # b .: guest stays alive until a host control request.


def macio() -> list[int]:
    return (store(PCI_SELECT, MACIO_SELECT + 0x10) + store(PCI_DATA, MACIO_BASE)
            + store(PCI_SELECT, MACIO_SELECT + 4) + store(PCI_DATA, 2))  # PCI MSE.


def console() -> list[int]:
    words = macio()
    # WR4 async/x16/one stop; WR3 eight-bit RX; WR5 eight-bit TX, RTS and DTR.
    for value in (4, 0x44, 3, 0xC1, 5, 0xEA):
        words += store(SCC_CONTROL, value, 1)
    return words


def emit(register: int = 5) -> list[int]:
    # stb rS,0(r6), with r6 holding the SCC A data address.
    return load(6, SCC_DATA) + [0x98060000 | register << 21]


def echo(count: int | None) -> list[int]:
    words = console() + load(4, SCC_CONTROL) + load(7, count or 0)
    words += [0x38A00052, 0x98A40010]  # li r5,'R'; stb r5,16(r4): ready marker.
    words += [0x88A40000, 0x70A50001, 0x4182FFF8,  # lbz/andi. RR0 RX-available; beq poll.
              0x88A40010, 0x98A40010]  # lbz/stb SCC data, preserving all eight bits.
    if count is None:
        words += [0x4BFFFFEC]  # b -20: poll again after each echoed byte.
    else:
        words += [0x38E7FFFF, 0x2C070000, 0x4082FFE4, STOP]  # decrement/cmp/bne poll.
    return words


def read_exact(stream, size: int) -> bytes:
    data = bytearray()
    deadline = time.monotonic() + HOST_TIMEOUT
    while len(data) < size:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"timed out after reading {bytes(data)!r}"
        assert select.select([stream], [], [], remaining)[0], "console did not become readable"
        chunk = os.read(stream.fileno(), size - len(data))
        assert chunk, f"unexpected console EOF after {bytes(data)!r}"
        data.extend(chunk)
    return bytes(data)


def values_file(path: Path) -> list[tuple[str, int, str, int, int]]:
    lines = path.read_text().splitlines()
    assert lines[0] == "skopjemu-values-v1" and lines[-1] == "complete"
    values = []
    for line in lines[1:-1]:
        section, instance, name, index, value = line.split("\t")
        assert all(len(field) == 16 and all(c in "0123456789abcdef" for c in field)
                   for field in (instance, index, value)), line
        values.append((section, int(instance, 16), name, int(index, 16), int(value, 16)))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, "failure evidence must be private"
    return values


def record_value(records, section: str, name: str, index: int = 0) -> int:
    found = [number for group, instance, field, offset, number in records
             if group == section and instance == 0 and field == name and offset == index]
    assert len(found) == 1, (section, name, index, found)
    return found[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--backend", choices=("interp", "jit"), default="interp")
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    cases = 0
    with tempfile.TemporaryDirectory(prefix="skopjemu-ppc-cli-") as temporary:
        root = Path(temporary)

        def image(name: str, words: list[int]) -> Path:
            path = root / f"{name}.elf"
            path.write_bytes(rom(words))
            return path

        def run(*arguments, status=0, input=b"", expected=b""):
            nonlocal cases
            # Optional `run` must stay first; explicit per-case backend checks
            # may override the suite selection after this default argument.
            prefix = ["run"] if arguments and arguments[0] == "run" else []
            remaining = arguments[1:] if prefix else arguments
            result = subprocess.run([binary, *prefix, "--backend", args.backend, *map(str, remaining)], input=input,
                                    capture_output=True, timeout=HOST_TIMEOUT)
            assert result.returncode == status, (arguments, result.returncode, result.stderr)
            if expected is not None:
                assert result.stdout == expected, (arguments, result.stdout, expected, result.stderr)
            cases += 1
            return result

        stopped = image("stop", [STOP])
        spinning = image("spin", [SPIN])
        base = ["--firmware", stopped, "--ram-mib", 128]
        assert b"PowerMac" in run("--help", expected=None).stdout
        run("--firmware", status=2)  # A missing operand is invalid; an omitted flag now selects bundled OpenBIOS.
        for invalid in (("--backend", "hvf"), ("--cpus", 2), ("--machine", "virt-v1"),
                        ("--ram-mib", 127), ("--ram-mib", 1025), ("--timeout-ms", "-1"),
                        ("--unknown", "x"), ("--disk-writable",), ("--initrd", "x"),
                        ("--append", "x"), ("--cdrom", "x", "--cdrom-empty"),
                        ("--nvram", "x", "--create-nvram", "y"),
                        ("--disk-writable", "--disk-ephemeral"), ("--screenshot", "x"),
                        ("--display-scaling", "fit"), ("--display", "headless", "--pointer", "absolute"),
                        ("--display-width", 1024), ("--display-height", 768),
                        ("--display", "headless", "--display-width", 0),
                        ("--display", "headless", "--display-height", 0),
                        ("--display", "headless", "--display-width", 1025),
                        ("--display", "headless", "--display-width", "-1"),
                        ("--display", "headless", "--display-width", 999999999),
                        ("--failure-state", "x", "--failure-state", "y"),
                        ("--timeout-state", "x"), ("--timeout-state", "x", "--timeout-ms", "0"),
                        ("--timeout-ms", "150", "--timeout-state", "x", "--timeout-state", "y"),
                        ("--progress-ms", "99"),
                        ("--firmware", stopped), ("--kernel",)):
            run(*base, *invalid, status=2)
        failure = run("run", *base, "--machine", "powermac-g3-v1", "--backend", "interp", "--cpus", 1, status=1)
        assert f"Guest PC: 0x{RESET_VECTOR:016x}".encode() in failure.stderr
        assert f"Instruction: 0x{STOP:016x}".encode() in failure.stderr
        run("--firmware", spinning, "--ram-mib", 128, "--timeout-ms", 150, status=124)
        # STOP would fail immediately if --paused allowed any CPU execution.
        run(*base, "--paused", "--timeout-ms", 150, status=124)

        # The worker has already released CPU/RAM before the launcher writes
        # these immutable values. A guest-set register distinguishes the capture
        # from reset state; failure context identifies the exact next instruction.
        evidence = root / "failure.values"
        register_failure = image("register_failure", [0x3860002A, STOP])  # li r3,42; stop.
        evidence_args = ["--firmware", register_failure, "--ram-mib", 128,
                         "--failure-state", evidence]
        run(*evidence_args, status=1)
        records = values_file(evidence)
        assert record_value(records, "powerpc.capture", "epoch") == 1
        assert record_value(records, "powerpc.capture", "failure") == 1
        assert record_value(records, "powerpc.capture", "sequence") > 0
        assert record_value(records, "powerpc.failure", "stage.backend") == 1
        assert record_value(records, "powerpc.failure", "PC") == RESET_VECTOR + 4
        assert record_value(records, "powerpc.failure", "instruction") == STOP
        assert record_value(records, "powerpc.cpu", "GPR", 3) == 42
        assert record_value(records, "powerpc.cpu", "PC") == RESET_VECTOR + 4
        assert record_value(records, "powerpc.cpu", "instruction_attempts") == 2
        if args.backend == "jit":
            assert record_value(records, "powerpc.jit", "native_instructions") == 1
            assert record_value(records, "powerpc.jit", "fallback_instructions") == 1
            statistics = run(*base, "--jit-stats", status=1)
            assert b"PowerPC JIT:" in statistics.stderr
        else:
            run(*base, "--jit-stats", status=2)
        assert record_value(records, "powermac.nvram", "pending") == 0
        assert not Path(str(evidence) + ".ram").exists()
        # An unmapped physical store must retain its update-form base register
        # and pending bus context. This checks evidence captured before retirement
        # detaches the unfinished transaction, not just an unsupported opcode.
        unmapped = 0x70000000  # Outside configured RAM and all PowerMac apertures.
        store_failure = image("store_failure", load(4, unmapped)
                              + [0x38A0002A, 0x94A40004, STOP])  # li r5,42; stwu r5,4(r4).
        memory_evidence = root / "memory-failure.values"
        run("--firmware", store_failure, "--ram-mib", 128,
            "--failure-state", memory_evidence, status=1)
        memory_records = values_file(memory_evidence)
        assert record_value(memory_records, "powerpc.failure", "stage.memory") == 1
        assert record_value(memory_records, "powerpc.failure", "physical") == unmapped + 4
        assert record_value(memory_records, "powerpc.failure", "effective") == unmapped + 4
        assert record_value(memory_records, "powerpc.failure", "width") == 4
        # stwu's big-endian bytes 00 00 00 2a occupy normalized bus byte lanes.
        assert record_value(memory_records, "powerpc.failure", "wire_value") == 0x2A000000
        assert record_value(memory_records, "powerpc.failure", "write") == 1
        assert record_value(memory_records, "powerpc.cpu", "GPR", 4) == unmapped
        assert record_value(memory_records, "powerpc.cpu", "PC") == RESET_VECTOR + 12
        assert record_value(memory_records, "powerpc.machine", "pending_memory") == 1
        saved_evidence = evidence.read_bytes()
        refused = run(*evidence_args, status=1)
        assert b"Guest PC:" in refused.stderr and b"could not create diagnostic file" in refused.stderr
        assert evidence.read_bytes() == saved_evidence
        alias = root / "alias.values"
        alias.symlink_to(evidence)
        run(*base, "--failure-state", alias, status=1)
        assert alias.is_symlink() and evidence.read_bytes() == saved_evidence
        missing_parent = root / "missing" / "failure.values"
        refused = run(*base, "--failure-state", missing_parent, status=1)
        assert b"Guest PC:" in refused.stderr and not missing_parent.exists()
        no_failure = root / "no-failure.values"
        run("--firmware", spinning, "--ram-mib", 128, "--timeout-ms", 150,
            "--failure-state", no_failure, status=124)
        assert not no_failure.exists(), "host timeout must not invent a CPU failure capture"

        # A timeout requests a paused observational capture, distinct from the
        # automatic failure path. li r3,42 followed by b . gives a stable PC and
        # register value without relying on an interpreter throughput threshold.
        timeout_rom = image("timeout_register", [0x3860002A, SPIN])
        timeout_evidence = root / "timeout.values"
        timeout_args = ["--firmware", timeout_rom, "--ram-mib", 128, "--timeout-ms", 1000,
                        "--timeout-state", timeout_evidence, "--failure-state", no_failure]
        timed = run(*timeout_args, status=124)
        assert b"guest execution timed out" in timed.stderr and not no_failure.exists()
        timeout_records = values_file(timeout_evidence)
        assert record_value(timeout_records, "powerpc.capture", "timeout") == 1
        assert record_value(timeout_records, "powerpc.capture", "failure") == 0
        assert record_value(timeout_records, "powerpc.capture", "epoch") == 1
        assert record_value(timeout_records, "powerpc.capture", "sequence") > 0
        assert record_value(timeout_records, "powerpc.cpu", "PC") == RESET_VECTOR + 4
        assert record_value(timeout_records, "powerpc.cpu", "GPR", 3) == 42
        assert not any(section == "powerpc.failure" for section, *_ in timeout_records)
        assert not Path(str(timeout_evidence) + ".ram").exists()
        timeout_saved = timeout_evidence.read_bytes()
        refused = run(*timeout_args, status=1)
        assert b"could not create diagnostic file" in refused.stderr
        assert timeout_evidence.read_bytes() == timeout_saved
        timeout_alias = root / "timeout-alias.values"
        timeout_alias.symlink_to(timeout_evidence)
        run("--firmware", spinning, "--ram-mib", 128, "--timeout-ms", 150,
            "--timeout-state", timeout_alias, status=1)
        assert timeout_alias.is_symlink() and timeout_evidence.read_bytes() == timeout_saved
        missing_timeout = root / "missing" / "timeout.values"
        run("--firmware", spinning, "--ram-mib", 128, "--timeout-ms", 150,
            "--timeout-state", missing_timeout, status=1)
        assert not missing_timeout.exists()
        paused_evidence = root / "paused-timeout.values"
        run("--firmware", timeout_rom, "--ram-mib", 128, "--paused", "--timeout-ms", 150,
            "--timeout-state", paused_evidence, status=124)
        paused_records = values_file(paused_evidence)
        assert record_value(paused_records, "powerpc.cpu", "PC") == RESET_VECTOR
        assert record_value(paused_records, "powerpc.cpu", "GPR", 3) == 0
        assert record_value(paused_records, "powerpc.cpu", "instruction_attempts") == 0
        no_timeout = root / "no-timeout.values"
        run(*base, "--timeout-ms", 1000, "--timeout-state", no_timeout, status=1)
        assert not no_timeout.exists(), "CPU failure must not fabricate timeout evidence"

        progress = run("--firmware", timeout_rom, "--ram-mib", 128, "--timeout-ms", 1000,
                       "--progress-ms", 100, status=124)
        samples = progress_records(progress.stderr.decode())
        assert len(samples) >= 2 and all(row["paused"] == 0 for row in samples)
        active = [row for row in samples if row["running"] and row["instruction_attempts"] > 0]
        assert active and all(row["epoch"] == 1 and row["PC"] == RESET_VECTOR + 4 for row in active)
        assert all(a["host_elapsed_ns"] < b["host_elapsed_ns"] for a, b in zip(samples, samples[1:]))
        assert all(row["million_attempts_per_wall_second"] >= 0 for row in progress_rates(samples))
        paused_progress = run("--firmware", spinning, "--ram-mib", 128, "--paused", "--timeout-ms", 300,
                              "--progress-ms", 100, status=124)
        paused_samples = progress_records(paused_progress.stderr.decode())
        assert len(paused_samples) >= 2
        assert all(row["instruction_attempts"] == row["guest_ticks"] == 0 for row in paused_samples)
        disabled = run("--firmware", spinning, "--ram-mib", 128, "--timeout-ms", 150,
                       "--progress-ms", 0, status=124)
        assert b"powerpc-progress-v1" not in disabled.stderr
        # Torn diagnostic writes and reset boundaries must not invent rates.
        assert progress_records(progress.stderr.decode() + "powerpc-progress-v1\nepoch=0x1\n") == samples
        first = {"host_elapsed_ns": 1_000_000_000, "epoch": 1, "instruction_attempts": 10}
        reset = {"host_elapsed_ns": 2_000_000_000, "epoch": 2, "instruction_attempts": 2, "PC": 4}
        later = {"host_elapsed_ns": 3_000_000_000, "epoch": 2, "instruction_attempts": 1_000_002, "PC": 8}
        rates = progress_rates([first, reset, later])
        assert len(rates) == 1 and rates[0]["million_attempts_per_wall_second"] == 1

        # Send immediately, including more than two host input queues. Startup
        # and backpressure must retain bytes; Ctrl-A x/p/r are ordinary pipe data.
        payload = bytes(range(256)) * 48
        echo_path = image("echo", echo(len(payload)))
        run("--firmware", echo_path, "--ram-mib", 128, status=1,
            input=payload, expected=b"R" + payload)

        nvram = root / "nvram.bin"
        malformed = root / "malformed.elf"
        malformed.write_bytes(b"not an ELF")
        run("--firmware", malformed, "--create-nvram", nvram, status=1)
        assert not nvram.exists(), "invalid firmware created persistent state"
        run("--firmware", malformed, "--failure-state", no_failure, status=1)
        assert not no_failure.exists(), "startup failure has no CPU/device capture"
        run(*base, "--kernel", malformed, "--failure-state", no_failure, status=1)
        assert not no_failure.exists(), "worker startup failure has no retired CPU capture"
        run("--firmware", malformed, "--timeout-ms", 1000, "--timeout-state", no_timeout, status=1)
        assert not no_timeout.exists(), "startup failure must not fabricate timeout evidence"
        nvram_write = image("nvram_write", store(NVRAM_ADDRESS, 0xA7, 1) + [STOP])
        run("--firmware", nvram_write, "--ram-mib", 128, "--create-nvram", nvram, status=1)
        saved = nvram.read_bytes()
        assert len(saved) == 8192 and saved[NVRAM_CELL] == 0xA7
        nvram_read = image("nvram_read", console() + read(NVRAM_ADDRESS, 5, 1) + emit() + [STOP])
        run("--firmware", nvram_read, "--ram-mib", 128, "--nvram", nvram, status=1, expected=b"\xa7")
        run(*base, "--create-nvram", nvram, status=1)
        assert nvram.read_bytes() == saved, "exclusive creation replaced existing NVRAM"

        disk, cdrom = root / "disk.raw", root / "cdrom.iso"
        disk_bytes, cdrom_bytes = bytes(range(256)) * 16, bytes(range(256)) * 8
        disk.write_bytes(disk_bytes)
        cdrom.write_bytes(cdrom_bytes)
        boot_read = image("boot_device", console() + store(FW_CFG, 12, 2, little=False)
                          + read(FW_CFG + 2, 5, 1) + emit() + [STOP])
        boot_base = ["--firmware", boot_read, "--ram-mib", 128]
        run(*boot_base, expected=b"c", status=1)  # OpenBIOS disk boot designator.
        run(*boot_base, "--cdrom", cdrom, expected=b"d", status=1)
        run(*boot_base, "--cdrom", cdrom, "--disk", disk, expected=b"c", status=1)
        run(*boot_base, "--cdrom-empty", "--boot", "cdrom", expected=b"d", status=1)
        for mode in ([], ["--disk-writable"], ["--disk-ephemeral"]):
            run(*base, "--disk", disk, *mode, status=1)
        assert disk.read_bytes() == disk_bytes and cdrom.read_bytes() == cdrom_bytes

        # PowerPC-local fw_cfg selectors 0x8000/1 contain little-endian width
        # and height. Read through the guest bus to cover CLI-to-board wiring.
        words = console()
        for selector in (0x8000, 0x8001):
            words += store(FW_CFG, selector, 2, little=False)
            for _ in range(2):
                words += read(FW_CFG + 2, 5, 1) + emit()
        geometry = image("display_geometry", words + [STOP])
        for width, height in ((800, 600), (1024, 768)):
            geometry_options = [] if (width, height) == (800, 600) else [
                "--display-width", width, "--display-height", height]
            run("--firmware", geometry, "--ram-mib", 128, "--display", "headless",
                *geometry_options, status=1, expected=struct.pack("<HH", width, height))

        # A preloaded kernel changes fw_cfg to 'm'. Check relocation, BSS,
        # initrd and command placement through ROM reads, without booting an OS.
        kernel = bytearray(rom([SPIN]))
        struct.pack_into(">I", kernel, 24, 0xC0000000)  # ELF virtual entry.
        struct.pack_into(">II", kernel, ELF_HEADER_BYTES + 8, 0xC0000000, 0)
        struct.pack_into(">I", kernel, ELF_HEADER_BYTES + 20, 16)  # Twelve BSS bytes.
        kernel_path, initrd = root / "kernel.elf", root / "initrd.bin"
        kernel_path.write_bytes(kernel)
        initrd.write_bytes(b"\xa5")
        words = console()
        for address in (0x01000000, 0x01000004, 0x01101000, 0x01102000):
            words += read(address, 5, 1) + emit()
        words += store(FW_CFG, 12, 2, little=False) + read(FW_CFG + 2, 5, 1) + emit() + [STOP]
        preload = image("preloaded", words)
        run("--firmware", preload, "--ram-mib", 128, "--kernel", kernel_path,
            "--initrd", initrd, "--append", "test", status=1, expected=b"\x48\0\xa5tm")

        # DISPI requires eight-pixel horizontal alignment. Cross both 128-pixel
        # tile axes and allow one 60-Hz scanout after the fill (500,000 ticks at
        # 25 MHz = 20 ms), then fail. Capture retains the last published frame.
        words, pixels = fixture(32, 264, 129, ports=False, little=False)
        words[-1:] = load(7, 500_000) + [0x7CE903A6, 0x42000000, STOP]  # mtctr; bdnz .
        painted = image("painted", words)
        capture = root / "frame.ppm"
        run("--firmware", painted, "--ram-mib", 128, "--display", "headless",
            "--usb", "--screenshot", capture, status=1)
        assert capture.read_bytes() == pixels, "final VGA frame was incomplete or rescaled"
        run("--firmware", painted, "--ram-mib", 128, "--display", "headless",
            "--screenshot", capture, status=1)
        assert capture.read_bytes() == pixels, "existing capture was overwritten"

        # CUDA poweroff reaches a successful session stop and never executes STOP.
        words = macio()
        cuda = MACIO_BASE + 0x16000
        for offset, value in zip((0, 0x1600, 0x1400, 0, 0x1400, 0, 0x1600, 0),
                                 (0x28, 0x10, 1, 8, 0x0A, 0x18, 0, 0x38)):
            words += store(cuda + offset, value, 1)
        poweroff = image("poweroff", words + [STOP])
        run("--firmware", poweroff, "--ram-mib", 128)
        run("--firmware", poweroff, "--ram-mib", 128, "--failure-state", no_failure)
        assert not no_failure.exists(), "successful poweroff must not fabricate failure evidence"
        run("--firmware", poweroff, "--ram-mib", 128, "--timeout-ms", 1000, "--timeout-state", no_timeout)
        assert not no_timeout.exists(), "successful poweroff must not fabricate timeout evidence"

        # stdin is a PTY; stdout remains a pipe so guest bytes can be compared
        # independently of host terminal rendering. Every exit restores termios.
        interactive = image("interactive", echo(None))
        for stop_with_signal in (False, True):
            master, slave = pty.openpty()
            original = termios.tcgetattr(slave)
            child = subprocess.Popen([binary, "--backend", args.backend, "--firmware", str(interactive), "--ram-mib", "128"],
                                     stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                assert read_exact(child.stdout, 1) == b"R"
                assert termios.tcgetattr(slave) != original
                if stop_with_signal:
                    child.send_signal(signal.SIGTERM)
                else:
                    os.write(master, b"\x01a")  # Literal SOH, with TTY-only escape processing.
                    assert read_exact(child.stdout, 1) == b"\x01"
                    os.write(master, b"\x01p\x01p")  # Pause then resume within one host input batch.
                    os.write(master, b"Q")
                    assert read_exact(child.stdout, 1) == b"Q"
                    os.write(master, b"\x01r")
                    assert read_exact(child.stdout, 1) == b"R", "reset did not reload retained ROM"
                    os.write(master, b"\x01x")
                _, diagnostics = child.communicate(timeout=HOST_TIMEOUT)
                assert child.returncode == 0, diagnostics
                restored = termios.tcgetattr(slave)
                # Darwin sets PENDIN when queued input returns to canonical
                # processing; it is transient bookkeeping, not a mode change.
                original[3] &= ~termios.PENDIN
                restored[3] &= ~termios.PENDIN
                assert restored == original, ("terminal settings were not restored", original, restored)
                cases += 1
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
                os.close(master)
                os.close(slave)
    print(f"PowerMac standalone CLI: {cases} synthetic acceptance cases passed")


if __name__ == "__main__":
    main()
