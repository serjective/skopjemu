#!/usr/bin/env python3
"""HVF integer pairs, translated code/data, CPU ownership, reset and bus failure."""
import argparse
from pathlib import Path
import subprocess
from test_hvf_features import lifecycle

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    binary = parser.parse_args().binary.resolve()
    for cpus in (1, 4):
        lifecycle(binary, f'hvf_pair{cpus}.elf', b'P\n', cpus)
    failed = subprocess.run([
        str(binary), '--backend', 'hvf', '--image',
        str(ROOT / 'build/guests/hvf_pair_bus_failure.elf'), '--timeout-ms', '10000'],
        capture_output=True, timeout=15)
    # Entry+8 is the LDP, after MOV/ADD. Neither PC completion nor the following
    # UART output is allowed when the second device read fails.
    assert failed.returncode == 1 and not failed.stdout, failed
    assert b'unsupported GIC distributor register' in failed.stderr, failed
    assert b'Guest PC: 0x0000000040080008' in failed.stderr, failed
    print('HVF paired MMIO: W/X, pre/post-index, ZR/SP banks, TTBR0/1, SMP, reset, second-access failure PASS')


if __name__ == '__main__':
    main()
