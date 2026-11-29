#!/usr/bin/env python3
"""Independent bare entropy driver on interpreter/HVF and RNG CLI validation."""
import argparse
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
COMPLETION_BYTES = 256 # independently specified host-work bound


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    samples = []
    for backend in ('interp', 'jit', 'hvf'):
        result = subprocess.run([binary, '--backend', backend, '--image',
                                 str(ROOT / 'build/guests/virtio_rng.elf'), '--rng', 'host',
                                 '--timeout-ms', '10000'], capture_output=True, timeout=15)
        assert result.returncode == 0 and not result.stderr, (backend, result.returncode, result.stderr)
        assert len(result.stdout) == 1 + 2 * COMPLETION_BYTES + 3, (backend, len(result.stdout))
        assert result.stdout[:1] == b'R' and result.stdout[-3:] == b'OK\n', backend
        for index in range(2):
            start = 1 + index * COMPLETION_BYTES
            samples.append(result.stdout[start:start + COMPLETION_BYTES])
    # Smoke checks for stuck/replayed data, not statistical or cryptographic
    # certification. Exact device byte behavior is covered by an injected source.
    assert len(set(samples)) == len(samples)
    assert all(sample != bytes(COMPLETION_BYTES) for sample in samples)
    for options in (['--rng'], ['--rng', 'seeded'], ['--rng', 'host', '--rng', 'host']):
        result = subprocess.run([binary, *options], capture_output=True, timeout=3)
        assert result.returncode == 2, result.stderr
    print('virtio-rng: interpreter/HVF, split buffers, short completion, IRQ ACK, reset freshness, CLI errors')


if __name__ == '__main__':
    main()
