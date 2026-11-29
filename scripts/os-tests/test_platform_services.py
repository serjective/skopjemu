#!/usr/bin/env python3
"""Inspect installed ACPI topology/debug and SMBIOS records inside real Linux."""
import argparse
from pathlib import Path
import re
import shutil
import struct
import tempfile
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue, table, read_guest_bytes


def records(blob):
    offset = 0
    result = {}
    handles = set()
    while offset < len(blob):
        kind, length, handle = struct.unpack_from('<BBH', blob, offset)
        assert length >= 4 and offset + length <= len(blob)
        assert handle not in handles, handle
        handles.add(handle)
        end = blob.index(b'\0\0', offset + length) + 2
        strings = blob[offset + length:end - 2].split(b'\0')
        result.setdefault(kind, []).append((blob[offset:offset + length], strings, handle))
        offset = end
        if kind == 127:
            break
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='platform-', dir=ROOT / 'build') as directory:
        variables = Path(directory) / 'vars.fd'
        shutil.copyfile(args.variables_template, variables)
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', '4',
                       '--ram-mib', '8192', '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables),
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                       '--display', 'headless', '--gpu', 'ramfb', '--usb', '--timeout-ms', '180000'])
        try:
            guest.expect(PROMPT, timeout=90)
            pptt = table(guest, 'PPTT')
            assert len(pptt) == 136 and pptt[8] == 2
            assert struct.unpack_from('<BBH4I', pptt, 36) == (0, 20, 0, 1, 0, 0, 0)
            for cpu in range(4):
                assert struct.unpack_from('<BBH4I', pptt, 56 + cpu * 20) == (0, 20, 0, 10, 36, cpu, 0)
            dbg2 = table(guest, 'DBG2')
            assert struct.unpack_from('<II', dbg2, 36) == (44, 1)
            assert struct.unpack_from('<HH', dbg2, 56) == (0x8000, 3)  # Serial / PL011
            assert struct.unpack_from('<BBBBQ', dbg2, 66) == (0, 32, 0, 3, 0x09000000)
            assert dbg2[82:] == b'\\_SB.COM0\0'
            entry = read_guest_bytes(guest, '/sys/firmware/dmi/tables/smbios_entry_point')
            assert entry[:5] == b'_SM3_' and sum(entry[:entry[6]]) % 256 == 0
            assert entry[7:10] == b'\x03\0\0'
            inventory = records(read_guest_bytes(guest, '/sys/firmware/dmi/tables/DMI'))
            assert {0, 1, 2, 3, 4, 16, 17, 19, 32} <= inventory.keys()
            system, strings, _ = inventory[1][0]
            assert strings[system[4] - 1] == b'Skopjemu'
            assert strings[system[5] - 1] == b'Skopjemu virt-aarch64-v2'
            processor = inventory[4][0][0]
            assert processor[35:38] == bytes((4, 4, 4))
            assert struct.unpack_from('<H', processor, 40) == (0x101,)
            memory = inventory[17][0][0]
            assert struct.unpack_from('<H', memory, 12) == (8192,)
            mapped = inventory[19][0][0]
            assert struct.unpack_from('<QQ', mapped, 15) == (0x40000000, 0x23fffffff)
            report = issue(guest, 'cat /sys/devices/system/cpu/online; for cpu in 0 1 2 3; do cat /sys/devices/system/cpu/cpu$cpu/topology/physical_package_id; done')
            # ACPI Linux uses the package node's table offset as its package ID,
            # not a dense zero-based socket number. All cores must share it.
            # USB enumeration can still print kernel messages between these
            # rows. Require the online range and exactly four package IDs,
            # without treating unrelated console lines as topology failures.
            assert re.search(rb'(?m)^0-3\r?$', report), report
            packages = re.findall(rb'(?m)^(\d+)\r?$', report)
            assert packages == [b'36'] * 4, report
            assert b'ACPI Error' not in guest.stdout and b'ACPI Exception' not in guest.stdout
            guest.send(b'poweroff -f\n')
            guest.finish()
            print('Linux: installed PPTT/DBG2 checksums and wiring, four CPU topology, SMBIOS3 inventory and 8 GiB physical range')
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-platform-services.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()


if __name__ == '__main__':
    main()
