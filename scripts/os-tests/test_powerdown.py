#!/usr/bin/env python3
"""Real ACPI button events, ignored requests, reset barriers and guest shutdown."""
import argparse
import fcntl
from pathlib import Path
import re
import shutil
import struct
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_uefi_disk import disk_image
from monitor import Client, MonitorError
from test_host_monitor import until
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue, read_guest_bytes, table

# Linux arm64 input_event has two 64-bit timeval fields, u16 type/code, s32 value.
INPUT_EVENT = struct.Struct('<qqHHi')
EV_KEY, KEY_POWER = 1, 116  # Linux input-event-codes.h; independent of AML/device code
MARKER = b'POWER_BUTTON_SHUTDOWN_DURABLE\n'


def fat_file(image, name):
    # UEFI GPT/MBR layout and FAT32 BPB offsets, decoded without builder constants.
    sector_size = 512
    mbr_partition_offset, mbr_first_lba_offset = 446, 8
    gpt_entries_lba, gpt_first_lba_offset = 2, 32
    bpb_sector_bytes, bpb_cluster_sectors = 11, 13
    bpb_reserved_sectors, bpb_fat_count = 14, 16
    bpb_fat_sectors, bpb_root_cluster = 36, 44
    directory_entry_bytes = 32
    directory_cluster_high, directory_cluster_low, directory_file_bytes = 20, 26, 28
    protective_lba = struct.unpack_from('<I', image, mbr_partition_offset + mbr_first_lba_offset)[0]
    assert protective_lba == 1  # the protective MBR partition is not the ESP
    esp_first_lba = struct.unpack_from('<Q', image, gpt_entries_lba * sector_size + gpt_first_lba_offset)[0]
    base = esp_first_lba * sector_size
    sector_bytes = struct.unpack_from('<H', image, base + bpb_sector_bytes)[0]
    cluster_bytes = sector_bytes * image[base + bpb_cluster_sectors]
    reserved = struct.unpack_from('<H', image, base + bpb_reserved_sectors)[0]
    fat_count = image[base + bpb_fat_count]
    fat_sectors = struct.unpack_from('<I', image, base + bpb_fat_sectors)[0]
    root_cluster = struct.unpack_from('<I', image, base + bpb_root_cluster)[0]
    data_base = base + (reserved + fat_count * fat_sectors) * sector_bytes
    root = data_base + (root_cluster - 2) * cluster_bytes
    short_name_bytes = 11  # padded 8-byte basename followed by 3-byte extension
    for offset in range(root, root + cluster_bytes, directory_entry_bytes):
        if image[offset:offset + short_name_bytes] == name:
            high_cluster = struct.unpack_from('<H', image, offset + directory_cluster_high)[0]
            low_cluster = struct.unpack_from('<H', image, offset + directory_cluster_low)[0]
            first = (high_cluster << 16) | low_cluster
            length = struct.unpack_from('<I', image, offset + directory_file_bytes)[0]
            assert length <= cluster_bytes  # this acceptance writes one small file
            start = data_base + (first - 2) * cluster_bytes
            return image[start:start + length]
    raise AssertionError('shutdown marker absent from persisted FAT directory')


def unavailable(client):
    try:
        client.request({'command': 'powerdown'})
    except MonitorError:
        return
    raise AssertionError('paused VM accepted a power-button request')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='power-', dir=ROOT / 'build') as directory:
        root = Path(directory)
        variables = root / 'vars.fd'
        shutil.copyfile(args.variables_template, variables)
        disk = root / 'disk.raw'
        # FAT fixture only: direct EFI-stub Linux boot supplies the real kernel.
        disk.write_bytes(disk_image(b'not an EFI executable'))
        monitor = root / 'monitor'
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', '4',
                       '--ram-mib', '512', '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables),
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()),
                       '--disk', str(disk), '--disk-writable', '--monitor-dir', str(monitor),
                       '--timeout-ms', '180000'])
        try:
            guest.expect(PROMPT, timeout=90)
            # Independently inspect installed tables as well as exercising AML.
            fadt = table(guest, 'FACP')
            assert struct.unpack_from('<I', fadt, 112)[0] == (1 << 20) | (1 << 4)
            dsdt = table(guest, 'DSDT')
            assert b'PNP0C0C\0' in dsdt and b'ACPI0013\0' in dsdt
            assert bytes.fromhex('8906000101270000007900') in dsdt  # IRQ-only _CRS: level/high GSIV39, EndTag
            (ROOT / 'build' / f'{args.binary.parent.name}-powerdown-dsdt.aml').write_bytes(dsdt)
            report = issue(guest, 'cat /sys/class/input/event0/device/name; cat /proc/interrupts')
            assert b'Power Button' in report, report
            irq_line, = [line for line in report.splitlines() if re.search(rb'GICv3\s+39\s+Level', line)]
            irq = int(irq_line.split(b':')[0])
            issue(guest, f'echo 2 >/proc/irq/{irq}/smp_affinity')  # route to CPU1, not the boot PE
            with Client(monitor) as client:
                status = client.request({'command': 'status'})
                assert status['powerdown']['supported'] and status['powerdown']['phase'] == 'idle'
                client.request({'command': 'pause'})
                unavailable(client)
                client.request({'command': 'resume'})
                # No shutdown daemon runs in this shell fixture. Read a complete
                # key-down/SYN/key-up/SYN sequence to verify the actual OS event.
                issue(guest, '/bin/busybox dd if=/dev/input/event0 of=/tmp/button.events bs=24 count=4 2>/tmp/button.log &')
                issue(guest, 'while ! test -e /tmp/button.events; do sleep 0.01; done')
                assert client.request({'command': 'powerdown'})['completed']
                until(lambda: client.request({'command': 'status'})['powerdown']['phase'] == 'acknowledged')
                issue(guest, 'wait')
                events = read_guest_bytes(guest, '/tmp/button.events')
                assert len(events) == 4 * INPUT_EVENT.size, events
                keys = [(kind, code, value) for _, _, kind, code, value in INPUT_EVENT.iter_unpack(events) if kind == EV_KEY]
                assert keys == [(EV_KEY, KEY_POWER, 1), (EV_KEY, KEY_POWER, 0)], keys
                report = issue(guest, 'cat /proc/interrupts')
                irq_line, = [line for line in report.splitlines() if re.search(rb'GICv3\s+39\s+Level', line)]
                assert int(irq_line.split()[2]) > 0, irq_line  # CPU1 count
                assert client.request({'command': 'status'})['state'] == 'running'
                start = len(guest.stdout)
                client.request({'command': 'reset'})
                guest.expect(b'SKOPJEMU_LINUX_READY', start=start, timeout=90)
                guest.expect(PROMPT, start=start)
                status = client.request({'command': 'status'})
                assert status['powerdown']['phase'] == 'cancelled' and status['powerdown']['generation'] == 1
                # Install a minimal guest shutdown policy. This is real userspace
                # handling KEY_POWER, followed by filesystem sync/unmount and
                # PSCI SYSTEM_OFF, not a host-forced stop or a logind claim.
                report = issue(guest, '/bin/busybox mkdir -p /mnt; mount -t vfat /dev/vda1 /mnt && echo MOUNT_OK')
                assert b'\r\nMOUNT_OK\r\n' in report, report
                handler = ('/bin/busybox dd if=/dev/input/event0 of=/tmp/shutdown.events bs=24 count=4 2>/tmp/shutdown.log; '
                           f'echo {MARKER.decode().strip()} >/mnt/DURABLE.TXT; '
                           '/bin/busybox sync; /bin/busybox umount /mnt && poweroff -f')
                issue(guest, f"sh -c '{handler}' &")
                issue(guest, 'while ! test -e /tmp/shutdown.events; do sleep 0.01; done')
                assert client.request({'command': 'status'})['state'] == 'running'
                with Client(monitor) as observer:
                    assert client.request({'command': 'powerdown'})['completed']
                    deadline = time.monotonic() + 10
                    while True:
                        event = observer.receive(deadline)
                        data = event.get('data', {})
                        if data.get('state') == 'stopped':
                            assert data['powerdown']['phase'] == 'shutdown', event
                            assert data['powerdown']['generation'] == 2, event
                            break
                guest.finish()
            assert b'reboot: Power down' in guest.stdout
            assert b'ACPI Error' not in guest.stdout and b'ACPI Exception' not in guest.stdout
            assert fat_file(disk.read_bytes(), b'DURABLE TXT') == MARKER
            for image in (disk, variables):
                with image.open('rb') as probe:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert not (monitor / 'control.sock').exists()
            print('Power button: installed ACPI, CPU1 IRQ, KEY_POWER, ignored press, pause/reset, guest filesystem flush, shutdown event and released image locks')
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-powerdown.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()


if __name__ == '__main__':
    main()
