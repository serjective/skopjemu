#!/usr/bin/env python3
"""Independent PSCI/SGI fixtures and CPU-count CLI validation."""
import argparse
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    for count in (2, 4):
        command = [binary, '--machine', 'virt-aarch64-v2', '--cpus', str(count),
                   '--backend', 'hvf', '--image', str(ROOT / f'build/guests/smp{count}.elf'),
                   '--timeout-ms', '10000']
        result = subprocess.run(command, input=b'', capture_output=True, timeout=15)
        assert result.returncode == 0 and result.stdout == f'S{count}\n'.encode() and not result.stderr, result
        command[command.index('--image') + 1] = str(ROOT / f'build/guests/smp_progress{count}.elf')
        result = subprocess.run(command, input=b'', capture_output=True, timeout=15)
        assert result.returncode == 0 and result.stdout == f'L{count}\n'.encode() and not result.stderr, result
    image = str(ROOT / 'build/guests/serial.elf')
    for options in (['--cpus', '0'], ['--cpus', '3'], ['--cpus', '5'],
                    ['--cpus', '2', '--backend', 'hvf'],
                    ['--cpus', '2', '--machine', 'virt-aarch64-v2', '--backend', 'interp']):
        result = subprocess.run([binary, '--image', image, *options], input=b'', capture_output=True, timeout=5)
        assert result.returncode == 2 and not result.stdout and result.stderr, result
    print('2/4 CPUs: startup, SGIs, primary/secondary CPU_OFF/restart, peer progress during repeated traps, cleanup; invalid options')


if __name__ == '__main__':
    main()
