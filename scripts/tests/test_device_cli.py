#!/usr/bin/env python3
"""Check --device at the process boundary, then through running guests.

Exit status 2 is a command-line error, 1 means validation passed and boot input
loading failed on the deliberately absent image, and 0 is help. Later checks
start guests: several disks reported by the monitor with their slots, file-lock
conflicts between disks, and the bare-metal virtio_block guest on every backend
with its disk given through --device, so the device record reaches the session.
"""
import argparse
from pathlib import Path
import re
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError

ROOT = Path(__file__).resolve().parents[2]
SECTOR_BYTES = 512  # virtio-blk protocol unit

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--binary', required=True)
args = parser.parse_args()
v2 = ['--machine', 'virt-aarch64-v2', '--image', '/nonexistent/skopjemu-device-cli-guest']


def run(options):
    return subprocess.run([args.binary, *options], input=b'', capture_output=True, timeout=10)


def listed_types(output):
    return {re.match(r'[a-z0-9-]+', line).group(0) for line in output.decode().splitlines() if not line.startswith('Values')}


# A located failure prints the reason, then the argument and a caret under the
# failing byte. "  --device " is 11 columns; "virtio-blk," is bytes 0..10,
# "file=disk.raw" 11..23, the comma 24, so "frmat" starts at byte 25.
result = run(v2 + ['--device', 'virtio-blk,file=disk.raw,frmat=qcow2'])
assert result.returncode == 2, result
lines = result.stderr.decode().splitlines()
assert lines[-3].startswith('unknown property'), result
assert lines[-2] == '  --device virtio-blk,file=disk.raw,frmat=qcow2', result
assert lines[-1] == ' ' * (11 + 25) + '^', result
assert not result.stdout, result

# Control bytes in the echoed argument are neutralized, never sent to the terminal.
result = run(v2 + ['--device', 'virtio-blk,\x1b[31m=x'])
assert result.returncode == 2 and b'\x1b' not in result.stderr and b'?[31m' in result.stderr, result

# The machine gate applies to v2-only types, located at the type name.
result = run(['--image', '/nonexistent/guest', '--device', 'nvme,file=a.raw'])
assert result.returncode == 2 and b'requires --machine virt-aarch64-v2' in result.stderr, result
assert result.stderr.decode().splitlines()[-1] == ' ' * 11 + '^', result

# Errors from flags and cross-option rules have no single argument to point at.
result = run(v2 + ['--disk-format', 'qcow2', '--device', 'virtio-blk,file=a.raw'])
assert result.returncode == 2 and b'--disk-format requires --disk' in result.stderr, result
assert b'^' not in result.stderr, result

for options in (
    ['--device'], ['--device', ''], ['--device', 'virtio-gpu'], ['--device', 'virtio-blk'],
    ['--device', 'virtio-blk,file=a,file=b'], ['--device', 'virtio-blk,file=a,slot=15', '--device', 'nvme,file=b,slot=15'],
    ['--device', 'virtio-blk,file=a,id=x', '--device', 'virtio-blk,file=b,id=x'], ['--device', 'virtio-blk,file=a,'], ['--device', 'virtio-net,backend=tap'],
    ['--device', 'guest-agent,exec=yes'], ['--share', 'a=/a', '--device', 'virtio-fs,tag=b,path=/b'],
):
    result = run(v2 + options)
    assert result.returncode == 2 and result.stderr, (options, result)

# Valid devices pass validation and reach the absent boot image, legacy flags too.
for options in (
    ['--device', 'virtio-blk,file=a,,b.raw,mode=persistent,format=raw', '--device', 'usb-cdrom',
     '--device', 'virtio-net,hostfwd=tcp::2222-:22', '--device', 'virtio-rng', '--device', 'virtio-balloon',
     '--device', 'virtio-fs,tag=t,path=/tmp', '--device', 'guest-agent,exec=off', '--device', 'clipboard'],
    ['--device', 'nvme,file=a.raw', '--device', 'usb-storage,file=b.raw,mode=ephemeral'],
    ['--disk', 'a.raw', '--disk-writable', '--usb-disk', 'b.raw', '--cdrom', 'c.iso', '--net', 'user'],
    # Disks repeat on v2: --disk and --device disks take slot 1, then 15 onwards.
    ['--device', 'virtio-blk,file=a', '--disk', 'b'], ['--device', 'virtio-blk,file=a', '--device', 'nvme,file=b,slot=31'],
):
    result = run(v2 + options)
    assert result.returncode == 1 and b'could not open guest image' in result.stderr, (options, result)

# A slot error points at the slot value: "virtio-blk,file=a,slot=" is 23 bytes.
result = run(v2 + ['--device', 'virtio-blk,file=a,slot=2'])
assert result.returncode == 2 and b'disk slot must be 1 or 15..31' in result.stderr, result
assert result.stderr.decode().splitlines()[-1] == ' ' * (11 + 23) + '^', result
# v1 has a single MMIO disk window; the second disk is the error.
result = run(['--image', '/nonexistent/guest', '--disk', 'a', '--device', 'virtio-blk,file=b'])
assert result.returncode == 2 and b'one disk slot' in result.stderr and b'^' in result.stderr, result

# Help goes to stdout and lists only the types the selected machine offers.
result = run(['--device', 'help'])
assert result.returncode == 0 and not result.stderr, result
v1_types = listed_types(result.stdout)
assert v1_types == {'virtio-blk', 'virtio-net', 'virtio-rng'}, v1_types
result = run(['--machine', 'virt-aarch64-v2', '--device', 'help'])
v2_types = listed_types(result.stdout)
assert result.returncode == 0 and len(v2_types) == 13 and {'nvme', 'tpm-crb', 'usb-net'} <= v2_types, v2_types
result = run(['--device', 'usb-audio,help'])
assert result.returncode == 0 and result.stdout.startswith(b'usb-audio[,output=host]'), result
result = run(['--help'])
assert result.returncode == 0 and b'--device TYPE[,KEY=VALUE]' in result.stdout, result



def until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, 'condition timed out'
        time.sleep(0.01)


# Several disks on a running v2 machine: the monitor reports each disk's id,
# controller, slot, path, write mode and format in command-line order.
with tempfile.TemporaryDirectory(prefix='device-disks-', dir=ROOT / 'build') as temporary:
    root = Path(temporary)
    for name in ('system.raw', 'data.raw', 'scratch.raw'):
        (root / name).write_bytes(bytes(64 * 1024))
    spin = ['--machine', 'virt-aarch64-v2', '--backend', 'interp', '--image', str(ROOT / 'build/guests/spin.elf')]
    monitor = root / 'monitor'
    process = subprocess.Popen([args.binary, *spin, '--monitor-dir', str(monitor),
                                '--device', f'virtio-blk,file={root / "system.raw"},mode=persistent',
                                '--disk', str(root / 'data.raw'),
                                '--device', f'nvme,file={root / "scratch.raw"},mode=ephemeral,format=raw,slot=31,id=scratch'],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        until(lambda: (monitor / 'control.sock').exists() or process.poll() is not None)
        assert process.poll() is None, process.stderr.read()
        with Client(monitor) as client:
            until(lambda: client.request({'command': 'status'})['state'] == 'running')
            disks = client.request({'command': 'status'})['disks']
            assert disks == [
                {'id': 'disk0', 'interface': 'virtio-blk', 'slot': 1, 'path': str(root / 'system.raw'), 'mode': 'rw', 'format': 'auto'},
                {'id': 'disk1', 'interface': 'virtio-blk', 'slot': 15, 'path': str(root / 'data.raw'), 'mode': 'ro', 'format': 'auto'},
                {'id': 'scratch', 'interface': 'nvme', 'slot': 31, 'path': str(root / 'scratch.raw'), 'mode': 'temp', 'format': 'raw'},
            ], disks
            client.request({'command': 'quit'})
        assert process.wait(timeout=10) == 0, process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()

    # One image may back several read-only disks, which share its file lock;
    # a writable attachment needs the image to itself.
    image = str(root / 'system.raw')
    result = subprocess.run([args.binary, *spin, '--timeout-ms', '200', '--device', f'virtio-blk,file={image}',
                             '--device', f'nvme,file={image},mode=ephemeral'],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    assert result.returncode == 124 and b'guest execution timed out' in result.stderr, result
    result = subprocess.run([args.binary, *spin, '--timeout-ms', '200', '--device', f'virtio-blk,file={image}',
                             '--device', f'nvme,file={image},mode=persistent'],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    assert result.returncode == 1 and b'conflicting file lock' in result.stderr, result

with tempfile.TemporaryDirectory(prefix='sk-nics-', dir='/tmp') as temporary:
    root = Path(temporary)
    spin = ['--machine', 'virt-aarch64-v2', '--backend', 'interp', '--image', str(ROOT / 'build/guests/spin.elf')]
    monitor = root / 'monitor'
    process = subprocess.Popen([args.binary, *spin, '--monitor-dir', str(monitor), '--net', 'user',
                                '--device', f'virtio-net,backend=dgram,local={root / "a.sock"},remote={root / "b.sock"},id=lan,mac=02:00:00:00:00:0a',
                                '--device', 'virtio-net,net=10.0.3.0/24,function=5',
                                '--device', 'usb-net,net=10.0.4.0/24'],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        until(lambda: (monitor / 'control.sock').exists() or process.poll() is not None)
        assert process.poll() is None, process.stderr.read()
        with Client(monitor) as client:
            until(lambda: client.request({'command': 'status'})['state'] == 'running')
            networks = client.request({'command': 'status'})['networks']
            summary = [(entry['id'], entry['slot'], entry['function'], entry['backend'], entry['mac']) for entry in networks]
            assert summary == [('net0', 2, 0, 'user', '02:53:4b:00:00:01'), ('lan', 2, 1, 'dgram', '02:00:00:00:00:0a'),
                               ('net1', 2, 5, 'user', '02:53:4b:00:00:06'),
                               ('usbnet0', 7, 0, 'user', '02:53:4b:00:00:09')], networks
            assert networks[-1]['transport'] == 'usb-ncm' and networks[-1]['usb_port'] == 6, networks
            # The network object describes the adapter a request names.
            status = client.request({'command': 'net.status', 'adapter': 'net1'})['network']
            assert status['user']['ipv4']['network'] == '10.0.3.0' and status['mac'] == '02:53:4b:00:00:06', status
            assert client.request({'command': 'status'})['network']['mac'] == '02:53:4b:00:00:01'
            for request, reason in (({'command': 'net.status', 'adapter': 'missing'}, 'no network adapter has this id'),
                                    ({'command': 'net.forward.add', 'rule': 'tcp::2222-:22', 'adapter': 'lan'}, 'requires --net user')):
                try:
                    client.request(request)
                except MonitorError as error:
                    assert reason in str(error), error
                else:
                    raise AssertionError(('accepted', request))
            # The cable of one adapter only.
            client.request({'command': 'net.link', 'mode': 'down', 'adapter': 'lan'})
            links = {entry['id']: entry['link_up'] for entry in client.request({'command': 'status'})['networks']}
            assert links == {'net0': True, 'lan': False, 'net1': True, 'usbnet0': True}, links
            # Host listeners are shared: a rule on net1 may not overlap net0's.
            client.request({'command': 'net.forward.add', 'rule': 'tcp:0.0.0.0:22222-:22'})
            try:
                client.request({'command': 'net.forward.add', 'rule': 'tcp::22222-:22', 'adapter': 'net1'})
            except MonitorError as error:
                assert 'another network adapter' in str(error), error
            else:
                raise AssertionError('accepted an overlapping listener on another adapter')
            client.request({'command': 'net.forward.add', 'rule': 'udp::22222-:53', 'adapter': 'net1'})
            counts = {entry['id']: entry['forward_count'] for entry in client.request({'command': 'status'})['networks']}
            assert counts == {'net0': 1, 'lan': 0, 'net1': 1, 'usbnet0': 0}, counts
            # The USB adapter uses the same listener conflict and cable controls.
            try:
                client.request({'command': 'net.forward.add', 'rule': 'tcp::22222-:22', 'adapter': 'usbnet0'})
            except MonitorError as error:
                assert 'another network adapter' in str(error), error
            else:
                raise AssertionError('accepted a USB listener overlapping a virtio adapter')
            client.request({'command': 'net.link', 'mode': 'down', 'adapter': 'usbnet0'})
            links = {entry['id']: entry['link_up'] for entry in client.request({'command': 'status'})['networks']}
            assert links == {'net0': True, 'lan': False, 'net1': True, 'usbnet0': False}, links
        # Without an adapter field, a network command addresses the first adapter.
        with Client(monitor) as first:
            assert first.request({'command': 'net.status'})['network']['mac'] == '02:53:4b:00:00:01'
            first.request({'command': 'quit'})
        assert process.wait(timeout=10) == 0, process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()

# The same guest and expectations as scripts/tests/test_virtio.py, with the disk given
# as --device. The comma in the file name is written as ",," on the command line.
with tempfile.TemporaryDirectory(prefix='device-cli-', dir=ROOT / 'build') as temporary:
    image = Path(temporary) / 'guest,disk.raw'
    sector = b'TEST' + bytes(i % 256 for i in range(SECTOR_BYTES - 4))
    original = sector + bytes(7 * SECTOR_BYTES)
    escaped = str(image).replace(',', ',,')
    for backend in ('interp', 'jit', 'hvf'):
        for mode in ('read-only', 'persistent', 'ephemeral'):
            image.write_bytes(original)
            result = subprocess.run([args.binary, '--backend', backend, '--image', str(ROOT / 'build/guests/virtio_block.elf'),
                                     '--device', f'virtio-blk,file={escaped},format=raw,mode={mode}', '--timeout-ms', '10000'],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
            assert result.returncode == 0 and result.stdout == b'VB\n' and not result.stderr, (backend, mode, result)
            # The guest copies sector 0 to sector 1; only persistent mode keeps that write.
            expected = sector * 2 + bytes(6 * SECTOR_BYTES) if mode == 'persistent' else original
            assert image.read_bytes() == expected, (backend, mode)
print('--device CLI: located errors, neutralized echo, machine gates, conflicts, valid devices, help, '
      'disk slots and ids in monitor status, disk lock conflicts, network adapters with per-adapter controls, and the virtio_block guest on every backend')
