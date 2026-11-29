#!/usr/bin/env python3
"""Real Linux virtio-fs tree, streaming, editor-save and concurrent-host workload.

Timings include guest CPU emulation and shell work; these are reproducible
workload measurements, not a host-filesystem throughput benchmark.
"""
import argparse
import hashlib
import json
import os
import resource
from pathlib import Path
import tempfile
import threading
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import ROOT
from test_shared_fs_linux import LoggedGuest, command, digest, PROMPT, BOOT_SECONDS
from monitor import Client
from shared_fs_profile import phase_delta

FILE_COUNT = 1024  # Below the device's 4096 live-inode bound, with room for lookups.
STREAM_MIB = 32
EXCHANGES = 16
# A thousand metadata operations through the PC JIT exceed the small smoke
# test's 90-second command bound. This is a workload deadline, not a speed gate.
WORKLOAD_SECONDS = 600


def workload(guest, export, timings, *, file_count=FILE_COUNT, stream_mib=STREAM_MIB,
             editor_saves=100, host_exchanges=EXCHANGES, client=None, profiles=None, tmpfs_control=False):
    def phase(name, text):
        print('Starting', name, flush=True)
        before = client.request({'command': 'fs.stats'}) if client else None
        started = time.monotonic()
        output = command(guest, text, timeout=WORKLOAD_SECONDS)
        timings[name] = time.monotonic() - started
        if client:
            after = client.request({'command': 'fs.stats'})
            profiles[name] = phase_delta(before, after)
        print(name, f'{timings[name]:.3f}s', flush=True)
        return output
    report = phase('tree_read_seconds', 'cd /tmp/files && /bin/busybox sha256sum -c manifest.sha256 >/tmp/tree-check && '
        '/bin/busybox wc -l /tmp/tree-check')
    assert str(file_count).encode() in report
    phase('archive_seconds', '/bin/busybox tar cf /tmp/tree.tar -C /tmp/files tree && mkdir /tmp/unpacked && '
        '/bin/busybox tar xf /tmp/tree.tar -C /tmp/unpacked && '
        'cd /tmp/unpacked && /bin/busybox sha256sum -c /tmp/files/manifest.sha256 >/tmp/archive-check')
    phase('stream_copy_seconds', 'cp /tmp/files/stream /tmp/files/stream-copy && sync')
    assert digest(export / 'stream-copy') == digest(export / 'stream')
    # An editor writes a temporary inode and renames over the current pathname.
    # An already-open fd must continue to refer to the old inode, not the path.
    phase('editor_save_seconds', '( echo original >/tmp/files/document; exec 3</tmp/files/document; '
        f'i=0; while [ "$i" -lt {editor_saves} ]; do echo "revision-$i" >/tmp/files/.document.tmp && '
        'mv /tmp/files/.document.tmp /tmp/files/document || exit 1; i=$((i+1)); done; '
        f'read old <&3; [ "$old" = original ] && [ "$(cat /tmp/files/document)" = revision-{editor_saves-1} ] ) && sync')
    assert (export / 'document').read_text() == f'revision-{editor_saves-1}\n'
    stopped = threading.Event()
    failures = []
    def host_writer():
        try:
            for index in range(host_exchanges):
                deadline = time.monotonic() + 60
                while not stopped.is_set():
                    try:
                        observed = (export / 'guest-sync').read_text()
                    except FileNotFoundError:
                        observed = ''
                    if observed == str(index) + '\n':
                        break
                    if time.monotonic() >= deadline:
                        raise AssertionError('guest/host handshake timed out')
                    stopped.wait(.01)
                if stopped.is_set():
                    return
                temporary = export / '.host-state.tmp'
                with temporary.open('wb') as stream:
                    stream.write(f'host-{index}\n'.encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(export / 'host-state')
        except BaseException as error:
            failures.append(error)
    thread = threading.Thread(target=host_writer)
    thread.start()
    try:
        phase('concurrent_edit_seconds', f'( i=0; while [ "$i" -lt {host_exchanges} ]; do echo "$i" >/tmp/files/guest-sync; '
            'tries=0; while [ "$(cat /tmp/files/host-state 2>/dev/null)" != "host-$i" ]; do '
            'tries=$((tries+1)); [ "$tries" -lt 200 ] || exit 1; /bin/busybox sleep 0.01; done; '
            'cat /tmp/files/host-state >>/tmp/files/observed; i=$((i+1)); done ) && sync')
    finally:
        stopped.set()
        thread.join(timeout=5)
    assert not thread.is_alive() and not failures, failures
    assert (export / 'observed').read_text() == ''.join(f'host-{index}\n' for index in range(host_exchanges))
    phase('tree_remove_seconds', 'rm -r /tmp/files/tree && sync')
    assert not (export / 'tree').exists()
    if tmpfs_control:
        # Same guest SHA computation and copy program with data already in RAM.
        # This is context for CPU/memory costs, not a subtraction-based estimate.
        command(guest, 'cp /tmp/files/manifest.sha256 /tmp/manifest && cp /tmp/files/stream /tmp/stream')
        phase('tmpfs_tree_read_seconds', 'cd /tmp/unpacked && /bin/busybox sha256sum -c /tmp/manifest >/tmp/local-check')
        phase('tmpfs_stream_copy_seconds', 'cp /tmp/stream /tmp/stream-copy && sync')
    timings['stream_copy_mib_per_second'] = stream_mib / timings['stream_copy_seconds']
    return timings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'fixture', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--backend', choices=('hvf', 'jit'), required=True)
    parser.add_argument('--profile', action='store_true', help='collect per-operation and backend-run timings')
    parser.add_argument('--tmpfs-control', action='store_true')
    parser.add_argument('--files', type=int, default=FILE_COUNT)
    parser.add_argument('--stream-mib', type=int, default=STREAM_MIB)
    parser.add_argument('--editor-saves', type=int, default=100)
    parser.add_argument('--host-exchanges', type=int, default=EXCHANGES)
    args = parser.parse_args()
    if not 1 <= args.files <= 2048 or not 1 <= args.stream_mib <= 64 or not 1 <= args.editor_saves <= 1000:
        parser.error('workload bounds: 1..2048 files, 1..64 MiB stream, 1..1000 editor saves')
    if not 1 <= args.host_exchanges <= 64:
        parser.error('--host-exchanges must be in 1..64')
    binary, fixture, output = args.binary.resolve(), args.fixture.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((fixture / 'manifest.json').read_text())
    arm = manifest['arch'] == 'arm64'
    assert arm == (args.backend == 'hvf')
    assert digest(fixture / 'kernel') == manifest['kernel_sha256']
    assert digest(fixture / 'init.cpio') == manifest['initrd_sha256']
    record = {'passed': False, 'binary_sha256': digest(binary), 'fixture': manifest,
              'backend': args.backend, 'files': args.files, 'stream_mib': args.stream_mib,
              'editor_saves': args.editor_saves, 'host_exchanges': args.host_exchanges,
              'profiling': args.profile, 'timings': {}, 'profiles': {}}
    (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    with tempfile.TemporaryDirectory(prefix='fs-workload-', dir=ROOT / 'build') as temporary:
        export = Path(temporary) / 'export'
        export.mkdir()
        entries = []
        for index in range(args.files):
            name = f'tree/dir-{index // 32:02d}/file-{index:04d}'
            path = export / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = f'independent payload {index}\n'.encode() * 64
            path.write_bytes(data)
            entries.append(hashlib.sha256(data).hexdigest() + '  ' + name + '\n')
        (export / 'manifest.sha256').write_text(''.join(entries))
        (export / 'stream').write_bytes(bytes(range(256)) * (args.stream_mib * 1024 * 1024 // 256))
        argv = [str(binary), '--kernel', str(fixture / 'kernel'), '--initrd', str(fixture / 'init.cpio'),
            '--backend', args.backend, '--ram-mib', '512', '--share-rw', f'files={export}',
            '--append', 'console=' + ('ttyAMA0' if arm else 'ttyS0,115200') + ' nokaslr', '--timeout-ms', '1800000']
        monitor = Path(temporary) / 'monitor'
        if args.profile:
            argv += ['--share-profile', '--monitor-dir', str(monitor)]
        if arm:
            argv += ['--machine', 'virt-aarch64-v2']
        cpu_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        guest = LoggedGuest(argv, output, 0)
        client = None
        try:
            guest.expect(PROMPT, timeout=BOOT_SECONDS)
            command(guest, 'mkdir /tmp/files && mount -t virtiofs files /tmp/files')
            if args.profile:
                client = Client(monitor)
            workload(guest, export, record['timings'], file_count=args.files, stream_mib=args.stream_mib,
                     editor_saves=args.editor_saves, host_exchanges=args.host_exchanges,
                     client=client, profiles=record['profiles'], tmpfs_control=args.tmpfs_control)
            command(guest, 'cd / && umount /tmp/files')
            if client:
                record['final_profile'] = client.request({'command': 'fs.stats'})
            guest.send(b'poweroff -f\n')
            guest.finish()
            assert guest.process.returncode == 0 and not guest.stderr, guest.stderr
            record['passed'] = True
        finally:
            if client:
                client.close()
            guest.close()
            cpu_after = resource.getrusage(resource.RUSAGE_CHILDREN)
            record['process_user_seconds'] = cpu_after.ru_utime - cpu_before.ru_utime
            record['process_system_seconds'] = cpu_after.ru_stime - cpu_before.ru_stime
            (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print(manifest['arch'], 'virtio-fs workload passed:', record['timings'], flush=True)


if __name__ == '__main__':
    main()
