#!/usr/bin/env python3
"""Check realtime CPU pacing, calibration loops and concurrent ISA audio service."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile

from pc_sb16_fixture import bios_fixture
from test_pc_cli import bzimage

LOOP_ITERATIONS = 1_000_000
PM_TIMER_PORT = 0x408
PM_TIMER_MASK = (1 << 24) - 1  # The profile exposes a wrapping 24-bit ACPI timer.
PM_TIMER_HZ = 3_579_545
MINIMUM_LOOP_TICKS = PM_TIMER_HZ // 200  # Five ms, below ten ms at the tested 100-MIPS ceiling.
PM_CONTROL_PORT = 0x404
S5_CONTROL = (5 << 10) | (1 << 13)  # SLP_TYP=5, SLP_EN=1.


def calibration_fixture():
    code = bytearray(b'\xfa')  # CLI: no guest interrupt handler in this fixture.
    code += b'\x66\xba' + struct.pack('<H', PM_TIMER_PORT)  # MOV DX,timer.
    code += b'\xed\x89\xc3'  # IN EAX,DX; MOV EBX,EAX.
    code += b'\xb9' + struct.pack('<I', LOOP_ITERATIONS)
    code += b'\xe2\xfe'  # LOOP self: the fast native loop used by IOS calibration.
    code += b'\xed\x29\xd8'  # IN EAX,DX; SUB EAX,EBX.
    code += b'\x25' + struct.pack('<I', PM_TIMER_MASK)
    code += b'\x3d' + struct.pack('<I', MINIMUM_LOOP_TICKS)
    code += b'\x73\x02\x0f\x0b'  # JAE past UD2; fail if the guest timer barely advanced.
    code += b'\x66\xba' + struct.pack('<H', PM_CONTROL_PORT)
    code += b'\x66\xb8' + struct.pack('<H', S5_CONTROL)
    code += b'\x66\xef\x0f\x0b'  # OUT DX,AX powers off; UD2 on forbidden fallthrough.
    return bzimage(code)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    binary = str(parser.parse_args().binary.resolve())
    with tempfile.TemporaryDirectory(prefix='sk-cpu-pacing-') as directory:
        root = Path(directory)
        kernel = root / 'calibration.bin'
        kernel.write_bytes(calibration_fixture())
        bios = root / 'audio.rom'
        bios.write_bytes(bios_fixture())
        for backend in ('interp', 'jit'):
            for mips in (1, 100):
                result = subprocess.run([binary, '--kernel', str(kernel), '--backend', backend,
                    '--ram-mib', '16', '--clock', 'realtime', '--cpu-max-mips', str(mips), '--timeout-ms', '10000'],
                    capture_output=True, timeout=15)
                assert result.returncode == 0, result
            # The strictest ceiling makes pacing waits observable. DMA8/DMA16
            # and the OPL timer must still finish through realtime device service.
            result = subprocess.run([binary, '--bios', str(bios), '--backend', backend,
                '--ram-mib', '16', '--sound', 'sb16', '--audio', 'none',
                '--clock', 'realtime', '--cpu-max-mips', '1', '--timeout-ms', '1000'],
                capture_output=True, timeout=5)
            assert result.returncode == 124 and b'SB16-DMA8-DMA16-OPL-ok\n' in result.stderr, result
        for options in (['--cpu-max-mips', '1001'], ['--cpu-max-mips', '-1'],
                        ['--clock', 'deterministic', '--cpu-max-mips', '100']):
            result = subprocess.run([binary, '--kernel', str(kernel), *options], capture_output=True, timeout=5)
            assert result.returncode == 2, result
        # An explicitly disabled limiter remains compatible with deterministic time.
        result = subprocess.run([binary, '--bios', str(bios), '--sound', 'sb16', '--audio', 'none',
            '--clock', 'deterministic', '--deterministic-step-ns', '1000', '--cpu-max-mips', '0',
            '--timeout-ms', '1000'], capture_output=True, timeout=5)
        assert result.returncode == 124 and b'SB16-DMA8-DMA16-OPL-ok\n' in result.stderr, result
    print('PC CPU pacing: interpreter/JIT calibration, realtime DMA8/DMA16/OPL and option checks passed')


if __name__ == '__main__':
    main()
