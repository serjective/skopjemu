#!/usr/bin/env python3
"""Read CMOS through guest instructions and check public RTC startup policies."""
import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time

from test_pc_cli import bzimage

MARKER = b'RTC-calendar:'
CMOS_FIELDS = (0x32, 9, 8, 7, 4, 2, 0)  # Century, year, month, day, hour, minute, second.
CMOS_INDEX_PORT = 0x70
CMOS_DATA_PORT = CMOS_INDEX_PORT + 1
RTC_STATUS_B = 0x0b
RTC_SET = 1 << 7  # Status B.SET inhibits calendar updates.
RTC_24H = 1 << 1  # Status B.DM remains clear for BCD, with 24-hour fields.
DEBUGCON_PORT = 0x402  # Firmware profile's diagnostic byte sink.
COM1_DATA_PORT = 0x3f8
COM1_LINE_STATUS_PORT = COM1_DATA_PORT + 5
ACPI_CONTROL_PORT = 0x404  # Direct-kernel profile's PM1 control register.
RESET_CONTROL_PORT = 0xcf9
ROM_BYTES = 64 * 1024
RESET_VECTOR_OFFSET = ROM_BYTES - 16  # RESET enters sixteen bytes below the ROM top.
GUEST_TIMEOUT_MS = 600  # Halted/guest-reset ROM; allow host startup and at least two reset epochs.
HOST_TIMEOUT_SECONDS = 10
GUEST_STEP_NS = 1000  # One microsecond per instruction keeps UART polling bounded in Debug.


def fixture(bits, reset=False):
    code = bytearray(b'\xfa')  # CLI: no interrupt handler needed by this polling probe.

    def dx(port):
        code.extend((b'\x66' if bits == 32 else b'') + b'\xba' + struct.pack('<H', port))

    def out(port, value):
        dx(port)
        code.extend(bytes((0xb0, value, 0xee)))  # MOV AL,imm8; OUT DX,AL.

    def wait_uart():
        dx(COM1_LINE_STATUS_PORT)
        code.extend(b'\xec\xa8\x40\x74\xfb')  # LSR.TEMT: wait for the preceding byte to drain.

    def emit_al():
        if bits == 32:
            code.append(0x50)  # PUSH EAX: polling LSR must not destroy the value.
            wait_uart()
            code.append(0x58)
        dx(DEBUGCON_PORT if bits == 16 else COM1_DATA_PORT)
        code.append(0xee)

    if bits == 32:
        for port, value in ((0x3fb, 0x83), (0x3f8, 1), (0x3f9, 0),
                            (0x3fb, 3), (0x3fa, 7), (0x3fc, 8)):
            out(port, value)  # COM1: 115200 baud, 8N1, FIFOs and OUT2.
    out(CMOS_INDEX_PORT, RTC_STATUS_B)
    out(CMOS_DATA_PORT, RTC_SET | RTC_24H)  # Coherent snapshot across second boundaries.
    for byte in MARKER:
        code.extend(bytes((0xb0, byte)))
        emit_al()
    for index in CMOS_FIELDS:
        out(CMOS_INDEX_PORT, index)
        dx(CMOS_DATA_PORT)
        code.append(0xec)  # IN AL,DX.
        emit_al()
    code.extend(b'\xb0\x0a')
    emit_al()
    if bits == 32:
        wait_uart()
        dx(ACPI_CONTROL_PORT)
        code.extend(b'\x66\xb8\x00\x34\x66\xef\x0f\x0b')  # ACPI S5; UD2 on forbidden fallthrough.
        return bzimage(code)
    if reset:
        # Dirty a guest calendar field before a CF9 whole-machine reset. Each
        # subsequent report must contain the selected initial date again.
        out(CMOS_INDEX_PORT, 9)  # Calendar year register.
        out(CMOS_DATA_PORT, 0x99)  # Staged BCD year 99 must not survive reset.
        out(RESET_CONTROL_PORT, 6)  # RCPU|SRST.
    code.extend(b'\xf4\xeb\xfd')  # HLT; retry HLT if externally awakened.
    rom = bytearray(ROM_BYTES)
    rom[:len(code)] = code
    rom[RESET_VECTOR_OFFSET:RESET_VECTOR_OFFSET+5] = b'\xea\x00\x00\x00\xf0'  # RESET -> F000:0000.
    return rom


def calendars(data, allow_partial=False):
    result = []
    parts = data.split(b'PC execution timed out', 1)[0].split(MARKER)[1:]
    for index, part in enumerate(parts):
        # A timeout can interrupt the last reset epoch between output bytes.
        # Require all earlier reports to be complete, and at least two below.
        if allow_partial and index == len(parts) - 1 and len(part) < 8:
            break
        assert len(part) >= 8 and part[7] == 10, part
        fields = []
        for byte in part[:7]:
            assert byte >> 4 <= 9 and byte & 15 <= 9, part
            fields.append((byte >> 4) * 10 + (byte & 15))
        century, year, month, day, hour, minute, second = fields
        result.append(datetime(century * 100 + year, month, day, hour, minute, second))
    assert result, data
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    count = 0
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        paths = {}
        for bits in (16, 32):
            paths[bits] = root / f'rtc-{bits}.bin'
            paths[bits].write_bytes(fixture(bits))
        reset = root / 'reset.bin'
        reset.write_bytes(fixture(16, reset=True))
        fixed = datetime(2000, 2, 29, 12, 34, 56)
        # A minute offset makes accidental UTC/local equivalence impossible.
        east = timezone(timedelta(hours=5, minutes=45))
        for backend in ('interp', 'jit'):
            for bits in (16, 32):
                for selection in (None, 'utc', 'localtime', fixed.isoformat()):
                    command = [binary, '--bios' if bits == 16 else '--kernel', str(paths[bits]),
                               '--backend', backend, '--ram-mib', '16', '--timeout-ms', str(GUEST_TIMEOUT_MS),
                               '--clock', 'deterministic', '--deterministic-step-ns', str(GUEST_STEP_NS)]
                    if selection is not None:
                        command += ['--rtc-base', selection]
                    env = dict(os.environ, TZ='NPT-5:45')
                    before = int(time.time())
                    result = subprocess.run(command, env=env, capture_output=True, timeout=HOST_TIMEOUT_SECONDS)
                    after = int(time.time())
                    assert result.returncode == (124 if bits == 16 else 0), result
                    observed = calendars(result.stderr if bits == 16 else result.stdout)
                    assert len(observed) == 1, observed
                    if selection == fixed.isoformat():
                        assert observed[0] == fixed, observed
                    else:
                        # The default is UTC for both BIOS and direct-kernel entry.
                        local = selection == 'localtime'
                        zone = east if local else timezone.utc
                        first = datetime.fromtimestamp(before, zone).replace(tzinfo=None)
                        last = datetime.fromtimestamp(after, zone).replace(tzinfo=None)
                        assert first <= observed[0] <= last, (command, first, observed, last)
                    count += 1
            for selection in (fixed.isoformat(), 'utc'):
                before = int(time.time())
                result = subprocess.run([binary, '--bios', str(reset), '--backend', backend,
                                         '--ram-mib', '16', '--timeout-ms', str(GUEST_TIMEOUT_MS),
                                         '--rtc-base', selection], capture_output=True, timeout=HOST_TIMEOUT_SECONDS)
                after = int(time.time())
                assert result.returncode == 124, result
                observed = calendars(result.stderr, allow_partial=True)
                assert len(observed) >= 2, observed
                for value in observed:
                    if selection == fixed.isoformat():
                        assert value == fixed, observed
                    else:
                        assert datetime.fromtimestamp(before, timezone.utc).replace(tzinfo=None) <= value <= \
                            datetime.fromtimestamp(after, timezone.utc).replace(tzinfo=None), observed
                count += 1
        for invalid in ('2001-02-29T00:00:00', '1969-12-31T23:59:59', '2400-01-01T00:00:00',
                        '2000-01-01T00:00:00Z', 'now'):
            result = subprocess.run([binary, '--bios', str(paths[16]), '--rtc-base', invalid],
                                    capture_output=True, timeout=HOST_TIMEOUT_SECONDS)
            assert result.returncode == 2 and MARKER not in result.stderr, result
        for selection in ('utc', fixed.isoformat(), 'localtime'):
            result = subprocess.run([binary, '--kernel', str(paths[32]), '--rtc-base', selection],
                                    env=dict(os.environ, TZ='/missing-skopjemu-timezone'),
                                    capture_output=True, timeout=HOST_TIMEOUT_SECONDS)
            if selection == 'localtime':
                assert result.returncode == 1 and b'host timezone' in result.stderr, result
            else:
                assert result.returncode == 0 and MARKER in result.stdout, result
        result = subprocess.run([binary, '--bios', str(paths[16]), '--rtc-base', 'utc', '--rtc-base', 'localtime'],
                                capture_output=True, timeout=HOST_TIMEOUT_SECONDS)
        assert result.returncode == 2 and b'only one --rtc-base' in result.stderr, result
    print(f'PC RTC: {count} BIOS/direct/guest-reset cases passed, plus invalid-date and timezone-failure checks')


if __name__ == '__main__':
    main()
