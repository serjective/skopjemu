#!/usr/bin/env python3
"""Check public PC entry points and CPU profiles with independent guest probes."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile

from test_pc_cli import bzimage, serial_fixture


PROFILE_MARKER = b'CPU-profile-ok\n'
DIAGNOSTIC_PORT = 0x402  # Firmware debug console; only decoded in BIOS mode.
SETUP_BYTES = 5 * 512  # Boot sector plus four setup sectors in the shared fixture.
UART_MARKER = b'PC-ready\n'
RESET_OFFSET = 0xfff0  # RESET IP within the 64-KiB ROM alias.
# The ROM halts after reporting its CPU. This is a correctness check, not a
# speed gate: allow worker startup and host scheduling during concurrent builds.
BIOS_TIMEOUT_MS = 1000
KERNEL_TIMEOUT_MS = 2000  # Synthetic UART/S5 probe, not an OS boot deadline.
HOST_TIMEOUT_SECONDS = 10  # Includes worker startup and retirement.


def probe(bits, wide):
    code = bytearray(b'\xfa')  # CLI: no interrupt tables in this probe.
    dword = b'\x66' if bits == 16 else b''

    def mov_eax(value):
        code.extend(dword + b'\xb8' + struct.pack('<I', value))

    def compare_eax(value):
        code.extend(dword + b'\x3d' + struct.pack('<I', value))
        code.extend(b'\x74\x02\x0f\x0b')  # JE over UD2; mismatch is an architectural failure.

    mov_eax(0x80000001)
    code.extend(b'\x0f\xa2')  # CPUID, always implicit dword GPRs.
    code.extend(dword + b'\x89\xd0')  # MOV EAX,EDX.
    # Independent extended features: NX/RDTSCP on both; SYSCALL/LM on x64.
    extended = (1 << 20) | (1 << 27)
    if wide:
        extended |= (1 << 11) | (1 << 29)
    compare_eax(extended)
    mov_eax(0x80000008)
    code.extend(b'\x0f\xa2')
    compare_eax(36 | ((48 if wide else 32) << 8))  # MAXPHYADDR / linear width.
    if bits == 32:
        # Direct entry owns ACPI at402h; it has no firmware debug console.
        # Reuse the production-boundary UART/S5 probe after our CPU checks.
        code.extend(serial_fixture(0)[SETUP_BYTES:])
        return code
    code.extend(b'\xba' + struct.pack('<H', DIAGNOSTIC_PORT))  # MOV DX,imm16.
    for byte in PROFILE_MARKER:
        code.extend(bytes((0xb0, byte, 0xee)))  # MOV AL,imm8; OUT DX,AL.
    # Firmware must configure ACPI PCI decode before using PM1_CNT. This
    # minimal ROM simply halts after the marker, with a bounded host timeout.
    code.extend(b'\xf4\xeb\xfd')  # HLT; JMP back to HLT.
    return code


def bios(code):
    image = bytearray(65536)  # Minimum supported system ROM size, F0000h alias.
    image[:len(code)] = code
    image[RESET_OFFSET:RESET_OFFSET+5] = b'\xea\x00\x00\x00\xf0'  # JMP FAR F000:0.
    return image


def invoke(binary, *options):
    return subprocess.run([str(binary), *map(str, options)], input=b'', capture_output=True, timeout=HOST_TIMEOUT_SECONDS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('x86', 'x64'):
        parser.add_argument('--'+option, type=Path, required=True)
    args = parser.parse_args()
    count = 0
    with tempfile.TemporaryDirectory(prefix='skopjemu-launchers-') as temporary:
        directory = Path(temporary)
        for binary, wide, name in ((args.x86, False, 'skopjemu-x86'),
                                   (args.x64, True, 'skopjemu-x64')):
            binary = binary.resolve()
            help_result = invoke(binary, '--help')
            assert help_result.returncode == 0 and help_result.stdout.startswith((name + ':').encode()), help_result
            assert b'skopjemu-x86-test --image' in help_result.stdout
            for option in (('--image', 'raw.bin'), ('--mode', '16'), ('--backend', 'hvf')):
                rejected = invoke(binary, *option)
                assert rejected.returncode == 2, (name, option, rejected)
            for backend in ('interp', 'jit'):
                for bits, boot_option in ((16, '--bios'), (32, '--kernel')):
                    image = directory / f'{name}-{bits}.bin'
                    payload = probe(bits, wide)
                    image.write_bytes(bios(payload) if bits == 16 else bzimage(payload))
                    result = invoke(binary, boot_option, image, '--backend', backend,
                                    '--ram-mib', 16, '--timeout-ms', BIOS_TIMEOUT_MS if bits == 16 else KERNEL_TIMEOUT_MS)
                    assert result.returncode == (124 if bits == 16 else 0), (name, backend, bits, result.stderr)
                    if bits == 16:
                        assert result.stdout == b'', result
                        assert result.stderr.startswith(PROFILE_MARKER + b'PC execution timed out\n'), result
                    else:
                        assert result.stdout == UART_MARKER and result.stderr == b'', result
                    count += 1
            # Mark a valid direct-entry probe as a 64-bit kernel, even though
            # the probe itself stops in protected32. Test preflight, not a panic.
            marked = bytearray(bzimage(probe(32, True)))
            struct.pack_into('<H', marked, 0x206, 0x20c)  # Protocol2.12.
            struct.pack_into('<H', marked, 0x236, 1)  # XLF_KERNEL_64.
            image = directory / 'marked64.bzImage'
            image.write_bytes(marked)
            result = invoke(binary, '--kernel', image, '--ram-mib', 16, '--timeout-ms', KERNEL_TIMEOUT_MS)
            if wide:
                assert result.returncode == 0 and result.stdout == UART_MARKER and result.stderr == b'', result
            else:
                assert result.returncode == 1 and b'requires skopjemu-x64' in result.stderr, result
                assert PROFILE_MARKER not in result.stderr
            count += 1
    print(f'PC launcher profiles: {count} BIOS/direct-boot cases passed, plus help and option checks')


if __name__ == '__main__':
    main()
