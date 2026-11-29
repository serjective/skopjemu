#!/usr/bin/env python3
"""Independent bare-metal block driver on all backends, using disposable images."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SECTOR_BYTES = 512  # virtio-blk protocol unit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    with tempfile.TemporaryDirectory(prefix='virtio-', dir=ROOT / 'build') as temporary:
        image = Path(temporary) / 'disk.raw'
        sector = b'TEST' + bytes(i % 256 for i in range(SECTOR_BYTES - 4))
        original = sector + bytes(7 * SECTOR_BYTES)
        for backend in ('interp', 'jit', 'hvf'):
            for mode in ('ro', 'persistent', 'ephemeral'):
                image.write_bytes(original)
                command = [binary, '--backend', backend, '--image', str(ROOT / 'build/guests/virtio_block.elf'),
                           '--disk', str(image), '--timeout-ms', '10000']
                if mode == 'persistent':
                    command.append('--disk-writable')
                elif mode == 'ephemeral':
                    command.append('--disk-ephemeral')
                result = subprocess.run(command, capture_output=True, timeout=15)
                assert result.returncode == 0 and result.stdout == b'VB\n' and not result.stderr, result
                expected = sector * 2 + bytes(6 * SECTOR_BYTES) if mode == 'persistent' else original
                assert image.read_bytes() == expected, (backend, mode)
        # Opening must never create/truncate a missing or malformed image. Format
        # probing refuses an empty file before raw-size validation runs, so each
        # malformed size names its own reason.
        empty_disk = b'nonempty regular file'
        partial_sector = b'multiple of %d bytes' % SECTOR_BYTES
        for data, reason in ((b'', empty_disk), (b'x', partial_sector),
                             (bytes(SECTOR_BYTES + 1), partial_sector)):
            image.write_bytes(data)
            result = subprocess.run([binary, '--image', str(ROOT / 'build/guests/spin.elf'),
                                     '--disk', str(image), '--disk-writable'], capture_output=True, timeout=5)
            assert result.returncode == 1 and reason in result.stderr, result
            assert image.read_bytes() == data
        fifo = Path(temporary) / 'pipe'
        os.mkfifo(fifo)
        for nonregular in (Path(temporary), fifo):
            result = subprocess.run([binary, '--image', str(ROOT / 'build/guests/spin.elf'),
                                     '--disk', str(nonregular)], capture_output=True, timeout=5)
            assert result.returncode == 1 and b'regular file' in result.stderr, result
        missing = Path(temporary) / 'absent.raw'
        result = subprocess.run([binary, '--image', str(ROOT / 'build/guests/spin.elf'),
                                 '--disk', str(missing), '--disk-writable'], capture_output=True, timeout=5)
        assert result.returncode == 1 and not missing.exists(), result
        result = subprocess.run([binary, '--image', str(ROOT / 'build/guests/spin.elf'),
                                 '--disk-writable'], capture_output=True, timeout=5)
        assert result.returncode == 2 and b'requires --disk' in result.stderr, result
        for flags in (['--disk-ephemeral'], ['--disk-writable', '--disk-ephemeral'],
                      ['--disk-ephemeral', '--disk-writable']):
            result = subprocess.run([binary, '--image', str(ROOT / 'build/guests/spin.elf'),
                                     *flags], capture_output=True, timeout=5)
            assert result.returncode == 2 and not result.stdout, result
            assert (b'requires --disk' if len(flags) == 1 else b'mutually exclusive') in result.stderr, result
    print('virtio-block: interpreter/JIT/HVF read, persistent/ephemeral writes, read-only rejection, flush, IRQ ACK, reset and image validation')


if __name__ == '__main__':
    main()
