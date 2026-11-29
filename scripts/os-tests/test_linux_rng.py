#!/usr/bin/env python3
"""Linux virtio-rng discovery, bounded reads, coexistence and lifecycle checks."""
import argparse
import hashlib
from pathlib import Path
import re
import tempfile
import time

from test_linux import Guest, PROMPT, ROOT

SAMPLE_BYTES = 4096 # exercise repeated host completions and ring replenishment


def command(guest, text, marker, timeout=15):
    start = len(guest.stdout)
    guest.send(text.encode() + b'\n')
    guest.expect(marker, start=start, timeout=timeout)
    guest.expect(PROMPT, start=start, timeout=timeout)
    return bytes(guest.stdout[start:])


def sample(guest):
    # hwrng reads may return short. fullblock is essential to verify an exact
    # amount rather than only the number of successful read syscalls.
    report = command(guest, '/bin/busybox dd if=/dev/hwrng of=/tmp/random bs=256 count=16 iflag=fullblock && '
                     '/bin/busybox wc -c /tmp/random && /bin/busybox sha256sum /tmp/random && echo SAMPLE_OK',
                     b'\r\nSAMPLE_OK\r\n')
    assert re.search(rb'\r\n\s*4096 /tmp/random\r\n', report), report
    digest = re.search(rb'\r\n([0-9a-f]{64})  /tmp/random\r\n', report)
    assert digest, report
    value = digest.group(1)
    # Stuck-output smoke check, not a test of cryptographic quality.
    assert value != hashlib.sha256(bytes(SAMPLE_BYTES)).hexdigest().encode()
    return value


def pause(guest):
    start = len(guest.stderr)
    guest.send(b'\x01p')
    guest.expect(b'Paused', start=start, diagnostic=True, timeout=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    args = parser.parse_args()
    base = [str(args.binary.resolve()), '--kernel', str(args.kernel.resolve()), '--initrd',
            str(args.initrd.resolve()), '--timeout-ms', '60000']
    logs = bytearray()
    guest = Guest(base)
    try:
        guest.expect(PROMPT)
        command(guest, 'test ! -d /sys/bus/platform/devices/a000400.virtio_mmio && echo RNG_ABSENT', b'\r\nRNG_ABSENT\r\n')
        guest.send(b'poweroff -f\n')
        guest.finish()
        assert not guest.stderr, guest.stderr
    finally:
        logs.extend(guest.stdout)
        guest.close()
    with tempfile.TemporaryDirectory(prefix='linux-rng-', dir=ROOT / 'build') as temporary:
        disk = Path(temporary) / 'read-only.raw'
        disk.write_bytes(bytes(512)) # one virtio-blk sector, untouched by this test
        guest = Guest([*base, '--rng', 'host', '--net', 'user', '--disk', str(disk)], tty=True)
        try:
            guest.expect(PROMPT)
            report = command(guest, 'cat /sys/class/misc/hw_random/rng_current; '
                             'ls /sys/bus/platform/devices/a000400.virtio_mmio; '
                             'test -e /sys/class/net/eth0 && test -e /dev/vda && echo DEVICES_OK', b'\r\nDEVICES_OK\r\n')
            assert re.search(rb'\r\nvirtio_rng\.\d+\r\n', report), report
            samples = [sample(guest), sample(guest)]
            report = command(guest, 'cat /proc/interrupts; echo IRQ_DONE', b'\r\nIRQ_DONE\r\n')
            assert re.search(rb'\d+:\s+[1-9]\d*\s+GICv3\s+50\s+Level\s+virtio', report), report

            # Pause first, then queue a read. No guest output/completion is
            # possible until resume; pending serial input must survive pause.
            pause(guest)
            start = len(guest.stdout)
            guest.send(b'/bin/busybox dd if=/dev/hwrng of=/tmp/after-pause bs=256 count=4 iflag=fullblock && echo RESUMED_READ\n')
            deadline = time.monotonic() + 0.2
            while time.monotonic() < deadline:
                guest.pump(0.02)
            assert b'\r\nRESUMED_READ\r\n' not in guest.stdout[start:]
            guest.send(b'\x01p')
            guest.expect(b'\r\nRESUMED_READ\r\n', start=start)
            guest.expect(PROMPT, start=start)

            start = len(guest.stdout)
            # Continuous requests exercise cancellation while entropy is active.
            guest.send(b'echo RNG_ACTIVE; while :; do /bin/busybox dd if=/dev/hwrng of=/dev/null bs=256 count=64 2>/dev/null; done\n')
            guest.expect(b'\r\nRNG_ACTIVE\r\n', start=start)
            pause(guest)
            guest.send(b'\x01r')
            guest.expect(b'SKOPJEMU_LINUX_READY', start=start)
            guest.expect(PROMPT, start=start)
            samples.append(sample(guest))
            start = len(guest.stdout)
            guest.send(b'reboot -f\n')
            guest.expect(b'SKOPJEMU_LINUX_READY', start=start)
            guest.expect(PROMPT, start=start)
            samples.append(sample(guest))
            assert len(set(samples)) == len(samples), 'replayed entropy sample'
            guest.send(b'poweroff -f\n')
            guest.finish()
            assert b'failed' not in guest.stderr and b'truncated' not in guest.stderr, guest.stderr
            assert disk.read_bytes() == bytes(512)
        finally:
            logs.extend(guest.stdout)
            (ROOT / 'build' / f'{args.binary.parent.name}-linux-rng.log').write_bytes(logs)
            guest.close()
    print('Linux RNG: opt-in DTB, hwrng source, exact reads, INTID50, three-device coexistence, pause/resume, host/guest reset')


if __name__ == '__main__':
    main()
