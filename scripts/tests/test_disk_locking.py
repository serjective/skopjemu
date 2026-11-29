#!/usr/bin/env python3
"""Probe actual image locks independently of Yugo, using disposable raw files."""
import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import select
import signal
import subprocess
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[2]
GUESTS = ROOT / 'build/guests'
SECTOR_BYTES = 512  # virtio-blk sector unit; the spin/fault guests never write it
TRANSITION_SECONDS = 5


def probe(path, exclusive, allowed):
    # This handle is independent of the emulator's descriptor. The OS provides
    # the expectation; no generated Skopjemu flags or lock helpers are reused.
    with path.open('rb') as image:
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(image, operation | fcntl.LOCK_NB)
        except BlockingIOError:
            assert not allowed, (path, 'unexpected conflict', exclusive)
        else:
            fcntl.flock(image, fcntl.LOCK_UN)
            assert allowed, (path, 'unexpected lock acquisition', exclusive)


class Driver:
    def __init__(self, executable, image, writable, backend='interp', failed=False,
                 guest='spin.elf', ephemeral=False, environment=None):
        command = [str(executable), backend, str(GUESTS / guest), str(image),
                   'ephemeral' if ephemeral else ('rw' if writable else 'ro')]
        if failed:
            command.append('failed')
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        bufsize=0, env=environment)

    def expect(self, expected):
        ready, _, _ = select.select([self.process.stdout], [], [], TRANSITION_SECONDS)
        assert ready, ('driver timed out', expected, self.process.poll())
        line = self.process.stdout.readline()
        assert line == expected + b'\n', (expected, line, self.process.poll())

    def command(self, command):
        self.process.stdin.write(command)
        self.expect(b'DONE')

    def finish(self, kill=False):
        if kill:
            self.process.kill()
        else:
            self.process.stdin.write(b'q')
        stdout, stderr = self.process.communicate(timeout=TRANSITION_SECONDS)
        assert self.process.returncode == (-signal.SIGKILL if kill else 0), (stdout, stderr)
        assert not stdout and not stderr, (stdout, stderr)


@contextmanager
def session(*args, **kwargs):
    driver = Driver(*args, **kwargs)
    try:
        driver.expect(b'READY')
        yield driver
        if driver.process.poll() is None:
            driver.finish()
    finally:
        if driver.process.poll() is None:
            driver.process.kill()
            driver.process.wait()
        for stream in (driver.process.stdin, driver.process.stdout, driver.process.stderr):
            stream.close()


def cli_open(binary, path, writable, conflict):
    # Unlike the stackless lifecycle fixtures, serial.elf needs the normal RAM
    # profile for its scratch accesses. Keep the CLI's default allocation.
    command = [str(binary), '--backend', 'interp', '--image', str(GUESTS / 'serial.elf'),
               '--disk', str(path), '--timeout-ms', '2000']
    if writable:
        command.append('--disk-writable')
    result = subprocess.run(command, input=b'', capture_output=True, timeout=TRANSITION_SECONDS)
    if conflict:
        assert not result.stdout, result
        assert result.returncode == 1 and b'conflicting file lock' in result.stderr, result
    else:
        # Guest output proves acquisition completed; a startup timeout could
        # otherwise hide a failure to acquire a compatible shared lock.
        assert result.returncode == 0 and result.stdout == b'Skopje 67\n', result
        assert not result.stderr, result


def reset_under_contention(driver, path):
    stopped = threading.Event()
    started = threading.Event()
    errors = []

    def contender():
        try:
            while not stopped.is_set():
                probe(path, exclusive=True, allowed=False)
                started.set()
                stopped.wait(0.001)  # 1 ms probe cadence, not a performance gate
        except BaseException as error:
            errors.append(error)
            started.set()

    thread = threading.Thread(target=contender)
    thread.start()
    try:
        assert started.wait(TRANSITION_SECONDS)
        for _ in range(8):
            driver.command(b'r')
    finally:
        stopped.set()
        thread.join(timeout=TRANSITION_SECONDS)
    assert not thread.is_alive()
    if errors:
        raise errors[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--driver', type=Path, required=True)
    args = parser.parse_args()
    binary, executable = args.binary.resolve(), args.driver.resolve()
    with tempfile.TemporaryDirectory(prefix='disk-locks-', dir=ROOT / 'build') as temporary:
        folder = Path(temporary)
        image = folder / 'disk.raw'
        original = bytes(index % 256 for index in range(8 * SECTOR_BYTES))
        image.write_bytes(original)
        symlink, hardlink = folder / 'symbolic.raw', folder / 'hard.raw'
        symlink.symlink_to(image.name)
        os.link(image, hardlink)
        (folder / 'sub').mkdir()
        aliases = (image, symlink, hardlink, folder / 'sub' / '..' / image.name)

        for writable in (False, True):
            with session(executable, image, writable) as driver:
                for alias in aliases:
                    cli_open(binary, alias, writable=False, conflict=writable)
                    cli_open(binary, alias, writable=True, conflict=True)
                driver.command(b'c')
                probe(image, exclusive=True, allowed=False)
                if not writable:
                    # Keep two readers alive at once, then drop one. The other's
                    # shared lock must still exclude a writer.
                    with session(executable, hardlink, writable=False):
                        probe(image, exclusive=False, allowed=True)
                        probe(image, exclusive=True, allowed=False)
                    probe(image, exclusive=True, allowed=False)
            probe(image, exclusive=True, allowed=True)

        # Locking must interoperate with cooperating host tools in both orders.
        for exclusive in (False, True):
            with image.open('rb') as holder:
                fcntl.flock(holder, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                cli_open(binary, hardlink, writable=False, conflict=exclusive)
                cli_open(binary, symlink, writable=True, conflict=True)

        for backend in ('interp', 'jit', 'hvf'):
            for writable in (False, True):
                with session(executable, image, writable, backend) as driver:
                    for command in (b'p', b'r', b'h', b'r', b'c'):
                        driver.command(command)
                        probe(image, exclusive=True, allowed=False)
                        probe(image, exclusive=False, allowed=not writable)
                    reset_under_contention(driver, hardlink)
                    # Lock ownership follows the opened inode, not a path lookup
                    # at reset. A replacement at the old name is a different file.
                    moved = folder / 'moved.raw'
                    image.rename(moved)
                    image.write_bytes(original)
                    try:
                        driver.command(b'r')
                        probe(moved, exclusive=True, allowed=False)
                        probe(image, exclusive=True, allowed=True)
                    finally:
                        image.unlink()
                        moved.rename(image)
                    driver.command(b's')
                    probe(image, exclusive=True, allowed=True)  # driver still alive
                with session(executable, image, writable, backend,
                             failed=True, guest='fault.elf') as driver:
                    # A restartable guest failure still owns its disk.
                    probe(image, exclusive=True, allowed=False)
                    driver.command(b'r')
                    probe(image, exclusive=True, allowed=False)
                    driver.command(b's')
                    probe(image, exclusive=True, allowed=True)

        with session(executable, image, writable=True) as driver:
            probe(image, exclusive=True, allowed=False)
            driver.finish(kill=True)
            probe(image, exclusive=True, allowed=True)  # no stale lockfile after death

        # Validation happens after acquisition. A failed open must release its
        # adopted descriptor even while the failed session object remains alive.
        invalid = folder / 'partial-sector.raw'
        invalid.write_bytes(b'invalid sector length')
        with session(executable, invalid, writable=True, failed=True):
            probe(invalid, exclusive=True, allowed=True)
        assert invalid.read_bytes() == b'invalid sector length'
        assert image.read_bytes() == hardlink.read_bytes() == original
    print('disk locking: shared/exclusive, aliases, host interoperability, reset, '
          'pause, halt, failure, descriptor ownership and exit cleanup PASS')


if __name__ == '__main__':
    main()
