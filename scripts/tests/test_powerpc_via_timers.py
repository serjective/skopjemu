#!/usr/bin/env python3
"""Check VIA clock/count/IFR results against independent Python big integers.

No CPU, solver or QEMU timer semantics are used; this fixture tests elapsed
time. The board layout below matches the private QEMU register comparison
(private/oracle/test_powerpc_board.py), which is not part of this project.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import subprocess

# The PowerMac test harness accesses the main UniNorth PCI bridge through
# these physical addresses. Both the config selector and data word are
# little-endian.
SELECT = 0xF2800000
DATA = 0xF2C00000
MACIO = 0x80006000  # OpenBIOS-style config selector for bus0/device12/function0.
MACIO_MEMORY = 0x80000000  # BAR0 this fixture programs; MacIO needs 512-KiB alignment.
# Oracle command operations (tests/machines/powermac/powermac_oracle.yugo): 1 is an MMIO write;
# 2 advances board time, with the value an absolute virtual time in microseconds.
CLOCK_OPERATION = 2

VIA = MACIO_MEMORY + 0x16000
STRIDE = 0x200  # MacIO maps register number to physical address bits 12:9.
T1CL, T1CH, T2CL, T2CH, ACR, IFR, IER = 4, 5, 8, 9, 11, 13, 14
T1_FLAG, T2_FLAG, SUMMARY = 0x40, 0x20, 0x80
COUNTER_MASK = (1 << 16) - 1
MAX_TIME_US = (1 << 64) - 1
SEED = 6522  # Stable random latch/duration coverage, recorded in the report.
COMMAND_LAYOUT = "<QIIQ"  # LE physical address:u64, width:u32, operation:u32, wire value:u64.


def fixtures() -> tuple[list[tuple[int, int, int, int]], list[int]]:
    commands: list[tuple[int, int, int, int]] = []
    expected: list[int] = []

    def command(address: int, width: int, operation: int, value: int, reply: int = 0) -> None:
        commands.append((address, width, operation, value))
        expected.append(reply)

    def write(register: int, value: int) -> None:
        command(VIA + register * STRIDE, 1, 1, value)

    def read(register: int, value: int) -> None:
        command(VIA + register * STRIDE, 1, 0, 0, value)

    command(SELECT, 4, 1, MACIO + 0x10)
    command(DATA, 4, 1, MACIO_MEMORY)
    command(SELECT, 4, 1, MACIO + 4)
    command(DATA, 2, 1, 2)  # Memory decode, no PCI DMA/bus-master enable.
    write(ACR, 0x40)  # Continuous T1, T2 interval mode, no timer pins.
    write(IER, SUMMARY | T1_FLAG | T2_FLAG)
    now = 0
    rng = random.Random(SEED)
    # Zero/minimum, exact 30us first IRQ / 60us period, byte carry and 16-bit maximum.
    counts = [0, 1, 22, 45, 255, 256, 65535]
    counts.extend(rng.randrange(1 << 16) for _ in range(80))
    for index, count in enumerate(counts):
        write(T1CL, count & 0xff)
        write(T1CH, count >> 8)
        write(T2CL, count & 0xff)
        write(T2CH, count >> 8)
        read(IFR, 0)
        loaded_half_cycle = now * 47 // 30  # 4.7MHz / 6, expressed in half cycles/us.
        # Include edges, many wraps, huge values beyond machine-sized products,
        # and the last representable timestamp. Python integers never overflow.
        durations = [1, 2, 30, 60, 120_000, rng.randrange(1, 2_000_000)]
        if index == len(counts) - 1:
            durations.extend([10**15, MAX_TIME_US - now - sum(durations) - 10**15])
        previous_elapsed = 0
        for duration in durations:
            now += duration
            command(0, 0, CLOCK_OPERATION, now)
            elapsed = now * 47 // 30 - loaded_half_cycle
            # T1 reloads every N+2 cycles; its IRQ precedes reload by half a cycle.
            period = 2 * (count + 2)
            timer1 = (count - (elapsed % period) // 2) & COUNTER_MASK
            timer2 = (count - elapsed // 2) & COUNTER_MASK
            expiry = 2 * count + 3
            old_expiries = (previous_elapsed + 1) // period
            new_expiries = (elapsed + 1) // period
            flags = T1_FLAG if new_expiries > old_expiries else 0
            if previous_elapsed < expiry <= elapsed:
                flags |= T2_FLAG
            read(IFR, flags | (SUMMARY if flags else 0))
            read(T1CH, timer1 >> 8)  # High-byte read does not acknowledge.
            read(IFR, flags | (SUMMARY if flags else 0))
            read(T1CL, timer1 & 0xff)
            remaining = flags & T2_FLAG
            read(IFR, remaining | (SUMMARY if remaining else 0))
            read(T2CH, timer2 >> 8)
            read(T2CL, timer2 & 0xff)
            read(IFR, 0)
            previous_elapsed = elapsed
    return commands, expected


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--oracle", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    summary = args.output / "summary.json"
    summary.write_text(json.dumps({"passed": False}) + "\n")
    commands, expected = fixtures()
    encoded = b"".join(struct.pack(COMMAND_LAYOUT, *command) for command in commands)
    (args.output / "commands.bin").write_bytes(encoded)
    result = subprocess.run([str(args.oracle.resolve())], input=encoded,
                            capture_output=True, check=True, timeout=30)
    (args.output / "native.bin").write_bytes(result.stdout)
    (args.output / "native.stderr").write_bytes(result.stderr)
    wanted = b"".join(struct.pack("<Q", value) for value in expected)
    (args.output / "expected.bin").write_bytes(wanted)
    if len(result.stdout) != len(wanted):
        raise RuntimeError("VIA oracle returned an invalid response size")
    actual = [value for (value,) in struct.iter_unpack("<Q", result.stdout)]
    mismatches = [{"index": index, "command": commands[index], "actual": got, "expected": want}
                  for index, (got, want) in enumerate(zip(actual, expected)) if got != want]
    report = {"passed": not mismatches, "transactions": len(commands),
              "read_expectations": sum(command[2] == 0 for command in commands),
              "seed": SEED, "maximum_microseconds": MAX_TIME_US,
              "fixture_sha256": hashlib.sha256(encoded).hexdigest(),
              "oracle_sha256": hashlib.sha256(args.oracle.read_bytes()).hexdigest(),
              "mismatches": mismatches}
    summary.write_text(json.dumps(report, indent=2) + "\n")
    if mismatches:
        raise RuntimeError(f"{len(mismatches)} VIA clock mismatches; see {summary}")
    print(f"VIA timers: {report['read_expectations']} independent count/IFR expectations passed")


if __name__ == "__main__":
    main()
