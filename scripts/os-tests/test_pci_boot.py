#!/usr/bin/env python3
"""Exercise firmware disk boot and Linux ACPI/DT PCI enumeration on v2."""
import argparse
import hashlib
from pathlib import Path
import re
import shutil
import struct
import tempfile
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue as serial_issue, table

BOOT_SECONDS = 90


def issue(guest, command):
    # printk can insert a timestamped message between a shell result and its
    # newline, especially after reset. Remove only those complete messages for
    # structured assertions; retain the original stream in guest.stdout/logs.
    # CPU counts and other shell values still require their exact expected text.
    report = serial_issue(guest, command)
    return re.sub(rb'\[\s*\d+\.\d+\] [^\r\n]*\r?\n', b'', report)


def devices(guest, acpi, cpus):
    online = issue(guest, 'cat /sys/devices/system/cpu/online')
    expected_online = '0' if cpus == 1 else f'0-{cpus - 1}'
    assert f'\r\n{expected_online}\r\n'.encode() in online, online
    report = issue(guest, 'ls /sys/bus/pci/devices; ls /dev/vda*; cat /proc/interrupts')
    for slot in range(1, 7):
        assert f'0000:00:0{slot}.0'.encode() in report, report
        assert f'ITS-PCI-MSIX-0000:00:0{slot}.0'.encode() in report, report
    # The second network adapter is function 1 of slot 2: firmware and Linux
    # find it only through the multi-function Header Type bit.
    assert b'0000:00:02.1' in report and b'ITS-PCI-MSIX-0000:00:02.1' in report, report
    assert b'/dev/vda' in report, report
    assert b'ACPI Error' not in guest.stdout and b'ACPI Exception' not in guest.stdout
    report = issue(guest, 'test -e /sys/class/net/eth0 && test -e /sys/class/net/eth1 && test -e /sys/class/drm/card0 && test -e /sys/class/input/event0 && echo PCI_DEVICES_OK; /bin/busybox head -c 32 /dev/hwrng | /bin/busybox od -An -tx1')
    assert b'\r\nPCI_DEVICES_OK\r\n' in report, report
    # ACPI's power button can occupy event0. Check the virtio devices by name
    # so its presence cannot hide missing keyboard/pointer enumeration.
    inputs = issue(guest, 'cat /sys/class/input/input*/name')
    for name in (b'Skopjemu keyboard', b'Skopjemu pointer'):
        assert b'\r\n' + name + b'\r\n' in inputs, inputs
    assert re.search(rb'(?:[0-9a-f]{2} ){15}[0-9a-f]{2}', report), report
    report = issue(guest, '/bin/busybox udhcpc -i eth0 -s /etc/udhcpc.script -q -n -t 3 -T 1 && /bin/busybox ping -c 1 -W 2 10.0.2.2')
    assert b'1 packets received' in report, report
    if acpi:
        mcfg = table(guest, 'MCFG')
        assert len(mcfg) == 60 and struct.unpack_from('<QHBBI', mcfg, 44) == (0x3f000000, 0, 0, 15, 0)
        table(guest, 'DSDT')  # installed AML table checksum, independently read
        iort = table(guest, 'IORT')
        assert struct.unpack_from('<II', iort, 36) == (2, 48)
        # ITS node at 48 (24 bytes), PCI root at 72 (36-byte header + mapping).
        assert struct.unpack_from('<II', iort, 64) == (1, 0)  # ITS count, MADT ID
        assert struct.unpack_from('<5I', iort, 108) == (0, 4095, 0, 48, 0)
        madt = table(guest, 'APIC')
        affinities = []
        its_addresses = []
        offset = 44  # standard header plus MADT fixed fields
        while offset < len(madt):
            kind, length = struct.unpack_from('BB', madt, offset)
            assert length >= 2 and offset + length <= len(madt)
            if kind == 11:  # GICC: UID at +8, MPIDR at +68
                uid = struct.unpack_from('<I', madt, offset + 8)[0]
                affinity = struct.unpack_from('<Q', madt, offset + 68)[0]
                assert uid == affinity
                affinities.append(affinity)
            if kind == 15:  # GIC ITS: identifier + base address + reserved
                assert struct.unpack_from('<I', madt, offset + 4)[0] == 0
                its_addresses.append(struct.unpack_from('<Q', madt, offset + 8)[0])
            offset += length
        assert affinities == list(range(cpus)), affinities
        assert its_addresses == [0x08080000]
        gtdt = table(guest, 'GTDT')
        assert struct.unpack_from('<4I', gtdt, 56) == (30, 4, 27, 4)
    else:
        report = issue(guest, 'test -d /sys/firmware/devicetree/base/pcie@3f000000 && echo PCI_DT_OK')
        assert b'\r\nPCI_DT_OK\r\n' in report, report


def irq_affinity(guest, cpus):
    def rng_interrupt():
        report = issue(guest, 'cat /proc/interrupts')
        for line in report.splitlines():
            # Match by PCI address: Linux numbers virtio devices in probe
            # order, which a second network function at 00:02.1 shifts.
            if b'ITS-PCI-MSIX-0000:00:03.0' in line and re.search(rb'virtio\d+-input', line):
                fields = line.split()
                return int(fields[0].rstrip(b':')), [int(n) for n in fields[1:1 + cpus]]
        raise AssertionError(report)

    irq, _ = rng_interrupt()
    for cpu in (0, 1):
        report = issue(guest, f'echo {1 << cpu:x} >/proc/irq/{irq}/smp_affinity; cat /proc/irq/{irq}/effective_affinity_list')
        assert f'\r\n{cpu}\r\n'.encode() in report, report
        _, before = rng_interrupt()
        issue(guest, '/bin/busybox head -c 4096 /dev/hwrng >/dev/null')
        _, after = rng_interrupt()
        assert after[cpu] > before[cpu], (cpu, before, after)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--disk-image', type=Path, required=True)
    parser.add_argument('--firmware', type=Path)
    parser.add_argument('--variables-template', type=Path)
    parser.add_argument('--kernel', type=Path)
    parser.add_argument('--initrd', type=Path)
    parser.add_argument('--ram-mib', type=int, default=512)
    parser.add_argument('--cpus', type=int, default=1)
    args = parser.parse_args()
    acpi = args.firmware is not None
    if acpi and args.variables_template is None:
        parser.error('--firmware requires --variables-template')
    if not acpi and (args.kernel is None or args.initrd is None):
        parser.error('DT boot requires --kernel and --initrd')
    before = hashlib.sha256(args.disk_image.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix='pci-', dir=ROOT / 'build') as temporary:
        temporary = Path(temporary)
        disk = temporary / 'disk.raw'
        shutil.copyfile(args.disk_image, disk)
        command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--disk', str(disk),
                   '--disk-writable', '--rng', 'host', '--net', 'user', '--device', 'virtio-net,net=10.0.3.0/24',
                   '--display', 'headless',
                   '--ram-mib', str(args.ram_mib),
                   '--cpus', str(args.cpus),
                   '--timeout-ms', '240000']
        if acpi:
            variables = temporary / 'vars.fd'
            shutil.copyfile(args.variables_template, variables)
            # No --kernel/--initrd: every guest boot byte comes through PCI disk.
            command += ['--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables)]
        else:
            command += ['--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve())]
        for reopen in range(2):
            guest = Guest(command, tty=True)
            try:
                guest.expect(PROMPT, timeout=BOOT_SECONDS)
                memory = issue(guest, 'cat /proc/meminfo')
                available_kib = int(re.search(rb'MemTotal:\s+(\d+) kB', memory).group(1))
                # Kernel, page metadata and firmware reserve part of installed
                # RAM. Detect truncation at 4 GiB without assuming exact overhead.
                assert args.ram_mib * 1024 * 0.85 < available_kib < args.ram_mib * 1024, memory
                if acpi:
                    assert b'skopjemu.disk_boot=1' in issue(guest, 'cat /proc/cmdline')
                    assert b'psci: probing for conduit method from ACPI' in guest.stdout
                devices(guest, acpi, args.cpus)
                if args.cpus > 1:
                    irq_affinity(guest, args.cpus)
                    # CPU hotplug exercises Linux's real IPI/CPU_OFF protocol,
                    # followed by a second CPU_ON using its parked startup entry.
                    report = issue(guest, 'echo 0 >/sys/devices/system/cpu/cpu1/online; cat /sys/devices/system/cpu/cpu1/online; echo 1 >/sys/devices/system/cpu/cpu1/online; cat /sys/devices/system/cpu/cpu1/online')
                    assert b'\r\n0\r\n' in report and b'\r\n1\r\n' in report, report
                    issue(guest, '/bin/busybox head -c 4096 /dev/hwrng >/dev/null')
                report = issue(guest, '/bin/busybox mkdir -p /tmp/esp; mount -t vfat /dev/vda1 /tmp/esp && /bin/busybox ls /tmp/esp/EFI/BOOT')
                assert b'BOOTAA64.EFI' in report, report
                if reopen:
                    assert b'\r\nPCI_PERSIST_OK\r\n' in issue(guest, 'cat /tmp/esp/proof')
                else:
                    issue(guest, 'echo PCI_PERSIST_OK >/tmp/esp/proof; /bin/busybox sync')
                issue(guest, '/bin/busybox umount /tmp/esp')
                if not reopen:
                    guest.send(b'\x01p')
                    guest.expect(b'Paused', diagnostic=True)
                    guest.send(b'\x01p')
                    guest.expect(b'Running', diagnostic=True)
                    start = len(guest.stdout)
                    guest.send(b'\x01r')
                    guest.expect(b'SKOPJEMU_LINUX_READY', start=start, timeout=BOOT_SECONDS)
                    guest.expect(PROMPT, start=start)
                    devices(guest, acpi, args.cpus)
                guest.send(b'poweroff -f\n')
                guest.finish()
            finally:
                label = 'acpi' if acpi else 'dt'
                (ROOT / 'build' / f'{args.binary.parent.name}-pci-{label}-{reopen}.log').write_bytes(guest.stdout + guest.stderr)
                guest.close()
    assert before == hashlib.sha256(args.disk_image.read_bytes()).hexdigest()
    print('PCI boot: enumeration (including a second network function), disk persistence, network, RNG, GPU/input, '
          'pause/reset/reopen, shutdown')


if __name__ == '__main__':
    main()
