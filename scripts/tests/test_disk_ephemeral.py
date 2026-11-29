#!/usr/bin/env python3
"""Ephemeral disk ownership, permissions, startup failure and cleanup acceptance."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from test_disk_locking import ROOT, GUESTS, TRANSITION_SECONDS, cli_open, probe, reset_under_contention, session

# Bare-metal I/O must finish well before the outer process deadline, allowing
# slow Debug execution to report the guest timeout instead of hanging the suite.
GUEST_TIMEOUT_MS = 10000
GUEST_PROCESS_TIMEOUT_SECONDS = 15


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--driver', type=Path, required=True)
    args = parser.parse_args()
    binary, driver = args.binary.resolve(), args.driver.resolve()
    with tempfile.TemporaryDirectory(prefix='ephemeral-', dir=ROOT / 'build') as temporary:
        folder = Path(temporary)
        scratch = folder / 'scratch'
        scratch.mkdir(mode=0o700)  # private directory required by the temp-file API
        environment = {**os.environ, 'TMPDIR': str(scratch)}
        image = folder / 'base.raw'
        original = b'TEST' + bytes(index % 251 for index in range(4096 - 4))
        image.write_bytes(original)
        image.chmod(0o444)  # guest writes must succeed even when base writes cannot
        alias = folder / 'alias.raw'
        os.link(image, alias)
        for backend in ('interp', 'jit', 'hvf'):
            result = subprocess.run([str(binary), '--backend', backend, '--image',
                                     str(GUESTS / 'virtio_block.elf'), '--disk', str(image),
                                     '--disk-ephemeral', '--timeout-ms', str(GUEST_TIMEOUT_MS)],
                                    env=environment, capture_output=True, timeout=GUEST_PROCESS_TIMEOUT_SECONDS)
            assert result.returncode == 0 and result.stdout == b'VB\n' and not result.stderr, result
            assert image.read_bytes() == original and not list(scratch.iterdir())
            # The same-process conflict probe opens read-write; let it reach the
            # lock syscall instead of failing first on Unix mode permissions.
            image.chmod(0o600)
            with session(driver, image, writable=False, backend=backend, ephemeral=True,
                         environment=environment) as first:
                with session(driver, alias, writable=False, ephemeral=True,
                             environment=environment):
                    # Two temporary writers may share a read-only base with an
                    # ordinary reader. A persistent writer must still conflict.
                    cli_open(binary, alias, writable=False, conflict=False)
                    probe(image, exclusive=True, allowed=False)
                    for command in (b'p', b'r', b'h', b'r', b'c'):
                        first.command(command)
                        assert not list(scratch.iterdir()), 'overlay name survived startup'
                        probe(image, exclusive=False, allowed=True)
                        probe(image, exclusive=True, allowed=False)
                    reset_under_contention(first, alias)
                    first.command(b's')
                    probe(image, exclusive=True, allowed=False)  # second still owns base
                probe(image, exclusive=True, allowed=True)
            with session(driver, image, writable=False, backend=backend, ephemeral=True,
                         environment=environment, failed=True, guest='fault.elf') as failed:
                probe(image, exclusive=True, allowed=False)
                failed.command(b'r')
                failed.command(b's')
                probe(image, exclusive=True, allowed=True)
            with session(driver, image, writable=False, backend=backend, ephemeral=True,
                         environment=environment) as killed:
                assert not list(scratch.iterdir())
                killed.finish(kill=True)
                probe(image, exclusive=True, allowed=True)
            assert image.read_bytes() == original and not list(scratch.iterdir())
            image.chmod(0o444)

        # The lock is acquired first. A later scratch creation failure must drop
        # that lock while the failed session object and process are still alive.
        invalid_environment = {**os.environ, 'TMPDIR': str(folder / 'absent')}
        with session(driver, image, writable=False, ephemeral=True, failed=True,
                     environment=invalid_environment):
            probe(image, exclusive=True, allowed=True)
        result = subprocess.run([str(binary), '--image', str(GUESTS / 'spin.elf'),
                                 '--disk', str(image), '--disk-ephemeral'],
                                env=invalid_environment, capture_output=True, timeout=TRANSITION_SECONDS)
        assert result.returncode == 1 and b'overlay temporary directory' in result.stderr, result
        assert not result.stdout and image.read_bytes() == original
        # Check writable/exclusive conflicts using a writable base, so permission
        # errors cannot mask a missing lock (the read-only case above tests access).
        image.chmod(0o600)
        with session(driver, image, writable=False, ephemeral=True, environment=environment):
            cli_open(binary, alias, writable=True, conflict=True)
        with session(driver, image, writable=True):
            result = subprocess.run([str(binary), '--image', str(GUESTS / 'spin.elf'),
                                     '--disk', str(alias), '--disk-ephemeral'],
                                    env=environment, capture_output=True, timeout=TRANSITION_SECONDS)
            assert result.returncode == 1 and b'conflicting file lock' in result.stderr, result
        assert image.read_bytes() == original and not list(scratch.iterdir())
    print('ephemeral disk: read-only base, shared locks, lifecycle, anonymous scratch, '
          'startup failure and crash cleanup PASS')


if __name__ == '__main__':
    main()
