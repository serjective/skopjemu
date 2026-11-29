#!/usr/bin/env python3
"""Validate repeated SGI rendezvous and report timing without a host-speed gate."""
import argparse
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]
GUEST_TIMEOUT_MS = 30_000  # deadlock/cancellation bound, not a latency target
BARRIERS = 128  # independent expectation: 64 publication/check rounds, two barriers each


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--memory', action='store_true', help='also exercise Normal-memory atomics and broadcast TLBI')
    args = parser.parse_args()
    stem = 'smp_memory' if args.memory else 'smp_rendezvous'
    marker = b'M' if args.memory else b'R'
    barriers = 192 if args.memory else BARRIERS  # memory remapping adds one barrier per round
    results = []
    for cpus in (2, 4):
        command = [str(args.binary.resolve()), '--backend', 'hvf', '--machine', 'virt-aarch64-v2',
                   '--cpus', str(cpus), '--image', str(ROOT / f'build/guests/{stem}{cpus}.elf'),
                   '--timeout-ms', str(GUEST_TIMEOUT_MS)]
        completed = subprocess.run(command, input=b'', capture_output=True,
                                   timeout=GUEST_TIMEOUT_MS / 1000 + 5)
        assert completed.returncode == 0, (completed.returncode, completed.stdout, completed.stderr)
        assert not completed.stderr, completed.stderr
        match = re.fullmatch(marker + rb'([24]) ([0-9a-f]{16}) ([0-9a-f]{16}) ([0-9a-f]{16})\n', completed.stdout)
        assert match and int(match[1]) == cpus, completed.stdout
        assert int(match[4], 16) == barriers, completed.stdout
        ticks, frequency = int(match[2], 16), int(match[3], 16)
        assert ticks > 0 and frequency > 0, completed.stdout
        milliseconds = ticks * 1000 / frequency
        results.append(dict(cpus=cpus, barriers=barriers, ticks=ticks, frequency_hz=frequency,
                            elapsed_ms=milliseconds, ms_per_barrier=milliseconds / barriers))
        print(f'{cpus} CPUs: {stem}, {barriers} shared-publication barriers, '
              f'{milliseconds:.2f} ms total, {milliseconds / barriers:.3f} ms/barrier', flush=True)
    if args.output:
        args.output.write_text(json.dumps(results, indent=2) + '\n')


if __name__ == '__main__':
    main()
