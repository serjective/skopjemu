#!/usr/bin/env python3
"""Several disks on virt-aarch64-v2: Linux finds each at its PCI slot with its own image.

The disks mix both spellings: a read-only --device disk takes slot 1, a writable
--disk takes slot 15 (the first extra-disk slot), and an ephemeral --device disk
names slot 20 explicitly. Linux maps each PCI function to its block device in
sysfs, so the test reads the image contents through the slot, not the probe order.
Only disposable files under build/ are used.
"""
import argparse
import hashlib
from pathlib import Path
import re
import tempfile
from test_linux import Guest, PROMPT, ROOT

IMAGE_BYTES = 1024 * 1024
MARKER = b'SKOPJEMU_SLOT_WRITE'


def command(guest, text, expected):
    start = len(guest.stdout)
    guest.send(text.encode() + b'\n')
    guest.expect(expected, start=start, timeout=20)
    guest.expect(PROMPT, start=start, timeout=20)
    return bytes(guest.stdout[start:])


def block_device(guest, slot):
    function = f'0000:00:{slot:02x}.0'
    report = command(guest, f'ls /sys/bus/pci/devices/{function}/virtio*/block; echo LISTED', b'\r\nLISTED\r\n')
    # BusyBox ls may color names, so no word boundary precedes the name.
    names = re.findall(rb'(vd[a-z]+)', report)
    assert len(set(names)) == 1, (slot, report)
    return names[0].decode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    args = parser.parse_args()
    logs = bytearray()
    with tempfile.TemporaryDirectory(prefix='linux-disks-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        contents = {}
        for index, name in enumerate(('system.raw', 'data.raw', 'scratch.raw')):
            # Distinct patterns, so a disk in the wrong slot cannot match.
            data = name.encode() + bytes((offset * (index + 3)) % 251 for offset in range(IMAGE_BYTES - len(name)))
            (root / name).write_bytes(data)
            contents[name] = data
        command_line = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--kernel', str(args.kernel.resolve()),
                        '--initrd', str(args.initrd.resolve()), '--timeout-ms', '60000',
                        '--device', f'virtio-blk,file={root / "system.raw"}',
                        '--disk', str(root / 'data.raw'), '--disk-writable',
                        '--device', f'virtio-blk,file={root / "scratch.raw"},mode=ephemeral,slot=20,id=scratch']
        expected = {1: ('system.raw', '1'), 15: ('data.raw', '0'), 20: ('scratch.raw', '0')}
        guest = Guest(command_line)
        try:
            guest.expect(PROMPT)
            report = command(guest, 'ls /sys/bus/pci/devices; echo LISTED', b'\r\nLISTED\r\n')
            for slot in expected:
                assert f'0000:00:{slot:02x}.0'.encode() in report, (slot, report)
            names = {}
            for slot, (image, read_only) in expected.items():
                name = block_device(guest, slot)
                names[slot] = name
                digest = hashlib.sha256(contents[image]).hexdigest().encode()
                command(guest, f'/bin/busybox sha256sum /dev/{name}', digest)
                command(guest, f'cat /sys/block/{name}/ro', f'\r\n{read_only}\r\n'.encode())
            # The persistent disk keeps a guest write; the ephemeral one does not.
            for slot in (15, 20):
                command(guest, f'echo -n {MARKER.decode()} | /bin/busybox dd of=/dev/{names[slot]} conv=notrunc 2>/dev/null; '
                               '/bin/busybox sync; echo WROTE', b'\r\nWROTE\r\n')
            guest.send(b'poweroff -f\n')
            guest.finish()
            assert not guest.stderr, guest.stderr
        finally:
            logs.extend(guest.stdout)
            (ROOT / 'build' / f'{args.binary.parent.name}-linux-disks.log').write_bytes(logs)
            guest.close()
        assert (root / 'system.raw').read_bytes() == contents['system.raw']
        assert (root / 'data.raw').read_bytes() == MARKER + contents['data.raw'][len(MARKER):]
        assert (root / 'scratch.raw').read_bytes() == contents['scratch.raw']
    print('Linux disks: slots 1, 15 and 20 carry their own images; read-only, persistent and ephemeral modes hold')


if __name__ == '__main__':
    main()
