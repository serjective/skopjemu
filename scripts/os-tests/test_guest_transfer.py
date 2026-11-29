#!/usr/bin/env python3
"""Single-file copies through the real pinned QGA, with lifecycle failures."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, command_request
from test_guest_agent import start_agent, await_status, control_fixture
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue

LIMIT = 64 * 1024 * 1024
TERMINAL = {'complete', 'failed', 'cancelled'}


def transfer_status(client):
    return client.request(command_request('guest transfer status'))['transfer']


def wait_transfer(guest, client, predicate=None, timeout=30):
    if predicate is None:
        predicate = lambda value: value['phase'] in TERMINAL and not value['host_busy']
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        guest.pump(.005)
        last = transfer_status(client)
        if predicate(last):
            return last
    raise AssertionError(('transfer did not reach expected state', last, bytes(guest.stderr)))


def begin(client, direction, host, guest_path):
    # Client mapping resolves only the host path. Guest spelling is preserved.
    paths = (str(host), guest_path) if direction == 'put' else (guest_path, str(host))
    command = 'guest ' + direction + ' ' + ' '.join(shlex.quote(path) for path in paths)
    assert client.request(command_request(command))['accepted']


def completed(guest, client, expected_bytes):
    status = wait_transfer(guest, client)
    assert status['phase'] == 'complete', status
    assert status['transferred_bytes'] == status['total_bytes'] == expected_bytes, status
    assert not status['destination_may_be_partial'] and not status['guest_close_unconfirmed'], status
    return status


def failed(guest, client):
    status = wait_transfer(guest, client)
    assert status['phase'] == 'failed', status
    return status


def roundtrip(guest, client, root, data, name):
    source, destination = root / (name + '-src'), root / (name + '-dst')
    source.write_bytes(data)
    guest_path = '/tmp/' + name
    begin(client, 'put', source, guest_path)
    completed(guest, client, len(data))
    digest = hashlib.sha256(data).hexdigest().encode()
    assert digest in issue(guest, '/bin/busybox sha256sum ' + shlex.quote(guest_path))
    begin(client, 'get', destination, guest_path)
    completed(guest, client, len(data))
    assert destination.read_bytes() == data
    assert destination.stat().st_mode & 0o777 == 0o600


def rejected(client, request):
    try:
        client.request(request)
    except MonitorError:
        return
    raise AssertionError(('accepted invalid transfer', request))


def run(args, cpus):
    with tempfile.TemporaryDirectory(prefix='gx-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        initrd = root / 'agent.cpio'
        initrd.write_bytes(args.initrd.read_bytes() + args.agent_initrd.read_bytes() + control_fixture())
        monitor = root / 'monitor'
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', str(cpus),
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(initrd), '--guest-agent',
                       '--monitor-dir', str(monitor), '--timeout-ms', '180000'])
        try:
            guest.expect(PROMPT, timeout=45)
            with Client(monitor) as client:
                await_status(guest, client, lambda s: s['driver_ready'])
                rejected(client, {'command': 'guest.put', 'path': str(root / 'missing'), 'guest_path': '/tmp/file'})
                start_agent(guest)
                await_status(guest, client, lambda s: s['ready'])
                for request in ({'command': 'guest.put'}, {'command': 'guest.get', 'path': '/tmp/host'},
                                {'command': 'guest.put', 'path': '/tmp/host', 'guest_path': 'relative'},
                                {'command': 'guest.put', 'path': '/tmp/host', 'guest_path': '/tmp/guest', 'mode': 'rw'},
                                {'command': 'guest.transfer.cancel', 'path': '/tmp/host'},
                                {'command': 'guest.transfer.status', 'guest_path': '/tmp/guest'},
                                {'command': 'status', 'guest_path': '/tmp/guest'}):
                    rejected(client, request)
                # Sizes independently cover padding, exact chunks, and EOF after
                # a full chunk; all byte values and nonperiodic larger data.
                for size in (0, 1, 2, 3, 4096, 4097, 256 * 1024 + 13):
                    data = hashlib.shake_256(f'transfer-{size}'.encode()).digest(size)
                    roundtrip(guest, client, root, data, f'file-{size}')
                roundtrip(guest, client, root, bytes(range(256)) * 19, 'μ "quote" space')

                source = root / 'source'
                source.write_bytes(b'new guest bytes')
                issue(guest, "printf 'old guest bytes and a long suffix' >/tmp/replace")
                begin(client, 'put', source, '/tmp/replace')
                completed(guest, client, source.stat().st_size)
                begin(client, 'get', root / 'replace', '/tmp/replace')
                completed(guest, client, source.stat().st_size)
                assert (root / 'replace').read_bytes() == source.read_bytes()

                # Local creation is exclusive, including symlink destinations.
                existing = root / 'existing'
                existing.write_bytes(b'preserved')
                alias = root / 'alias'
                alias.symlink_to(existing)
                dangling = root / 'dangling'
                missing_target = root / 'missing-target'
                dangling.symlink_to(missing_target)
                for destination in (existing, alias, dangling):
                    begin(client, 'get', destination, '/tmp/replace')
                    status = failed(guest, client)
                    assert not status['destination_may_be_partial'], status
                    assert existing.read_bytes() == b'preserved'
                    assert not missing_target.exists()
                for bad_source in (root / 'missing', root):
                    begin(client, 'put', bad_source, '/tmp/must-not-exist')
                    status = failed(guest, client)
                    assert not status['destination_may_be_partial'], status
                fifo = root / 'fifo'
                os.mkfifo(fifo)
                begin(client, 'put', fifo, '/tmp/must-not-exist')
                failed(guest, client)
                with (root / 'oversize').open('wb') as file:
                    file.truncate(LIMIT + 1)
                begin(client, 'put', root / 'oversize', '/tmp/must-not-exist')
                failed(guest, client)
                assert b'ABSENT' in issue(guest, 'test ! -e /tmp/must-not-exist && echo ABSENT')
                begin(client, 'put', source, '/missing-directory/file')
                failed(guest, client)
                begin(client, 'get', root / 'missing-guest', '/tmp/missing-guest')
                failed(guest, client)

                # Accepted work survives client disconnect; file data stays on
                # the emulator/agent path rather than depending on this client.
                with Client(monitor) as transient:
                    begin(transient, 'put', source, '/tmp/disconnected-client')
                completed(guest, client, source.stat().st_size)

                large = root / 'large'
                large.write_bytes(hashlib.shake_256(b'cancelled-copy').digest(8 * 1024 * 1024))
                begin(client, 'put', large, '/tmp/cancelled')
                wait_transfer(guest, client, lambda s: s['transferred_bytes'] >= 4096 and s['phase'] == 'pending')
                issue(guest, '/bin/busybox kill -STOP $(cat /tmp/agent.pid)')
                rejected(client, command_request('guest ping'))
                rejected(client, {'command': 'guest.put', 'path': str(source), 'guest_path': '/tmp/second'})
                client.request(command_request('guest transfer cancel'))
                issue(guest, '/bin/busybox kill -CONT $(cat /tmp/agent.pid)')
                status = wait_transfer(guest, client)
                assert status['phase'] == 'cancelled' and status['destination_may_be_partial'], status
                assert not status['guest_close_unconfirmed'], status
                assert 0 < status['transferred_bytes'] < large.stat().st_size, status
                begin(client, 'get', root / 'cancelled-prefix', '/tmp/cancelled')
                completed(guest, client, status['transferred_bytes'])
                assert (root / 'cancelled-prefix').read_bytes() == large.read_bytes()[:status['transferred_bytes']]

                # Cancellation while paused must finish logically within a host
                # deadline. No guessed handle is closed after reconnect/reset.
                begin(client, 'put', large, '/tmp/paused')
                wait_transfer(guest, client, lambda s: s['transferred_bytes'] >= 4096 and s['phase'] == 'pending')
                client.request({'command': 'pause'})
                client.request(command_request('guest transfer cancel'))
                status = failed(guest, client)
                assert status['guest_close_unconfirmed'] and status['destination_may_be_partial'], status
                rejected(client, {'command': 'guest.get', 'path': str(root / 'paused-out'), 'guest_path': '/tmp/replace'})
                client.request({'command': 'resume'})
                # Restart QGA explicitly to release a handle whose close could
                # not be confirmed; the emulator never replays an old handle.
                issue(guest, '/bin/busybox kill $(cat /tmp/agent.pid)')
                await_status(guest, client, lambda s: not s['connected'])
                start_agent(guest, blocked='guest-file-write')
                await_status(guest, client, lambda s: s['ready'])
                begin(client, 'put', source, '/tmp/disabled-command')
                status = failed(guest, client)
                assert not status['destination_may_be_partial'], status
                assert b'ABSENT' in issue(guest, 'test ! -e /tmp/disabled-command && echo ABSENT')
                issue(guest, '/bin/busybox kill $(cat /tmp/agent.pid)')
                await_status(guest, client, lambda s: not s['connected'])
                start_agent(guest)
                await_status(guest, client, lambda s: s['ready'])

                begin(client, 'put', large, '/tmp/reset')
                wait_transfer(guest, client, lambda s: s['transferred_bytes'] >= 4096 and s['phase'] == 'pending')
                start = len(guest.stdout)
                client.request({'command': 'reset'})
                guest.expect(b'SKOPJEMU_LINUX_READY', start=start, timeout=45)
                guest.expect(PROMPT, start=start, timeout=45)
                status = failed(guest, client)
                assert status['destination_may_be_partial'], status
                start_agent(guest)
                await_status(guest, client, lambda s: s['ready'])
                roundtrip(guest, client, root, b'fresh epoch', 'after-reset')
                guest.send(b'poweroff -f\n')
                guest.finish()
                assert guest.process.returncode == 0
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-guest-transfer-{cpus}.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()
    print(f'guest transfer {cpus} CPUs: binary copies, EOF/chunks, paths, errors, exclusive downloads, capabilities, cancellation, pause timeout, reset PASS', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'initrd', 'agent-initrd'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    for cpus in (1, 4):
        run(args, cpus)


if __name__ == '__main__':
    main()
