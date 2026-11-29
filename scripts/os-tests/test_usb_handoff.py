#!/usr/bin/env python3
"""Verify Linux USB enumeration after UEFI and again after a guest reboot.

Use the matching Debian kernel/acceptance initrd from build_installer_shell.py.
Four CPUs and DMA addresses above 4 GiB exercise the installer platform. Direct
kernel-only USB tests do not cover firmware's earlier use of the same controller.
"""
import argparse
from pathlib import Path
import re
import shutil
import tempfile
import time
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue

BOOT_SECONDS = 90
USB_ENUMERATION_SECONDS = 10


def check(guest, start):
    guest.expect(PROMPT, start=start, timeout=BOOT_SECONDS)
    # This installer initrd loads HID but not evdev, so inputN sysfs devices are
    # the enumeration contract; /dev/input/eventN is not guaranteed to exist.
    # Input numbers also include the ACPI power button. Wait for both USB names,
    # not a particular inputN index. BusyBox rejects fractional sleep durations,
    # so poll from the host without outrunning asynchronous USB enumeration.
    names = (b'Skopjemu USB keyboard', b'Skopjemu USB pointer')
    deadline = time.monotonic() + USB_ENUMERATION_SECONDS
    while True:
        report = issue(guest, 'cat /sys/class/input/input*/name 2>/dev/null')
        if all(b'\r\n' + name + b'\r\n' in report for name in names):
            break
        assert time.monotonic() < deadline, report
        guest.pump(0.05)
    report = issue(guest, 'test -d /sys/firmware/efi && echo EFI_PRESENT; '
                   'cat /sys/devices/system/cpu/online; '
                   'cat /sys/class/input/input*/name; cat /proc/interrupts')
    assert b'\r\nEFI_PRESENT\r\n' in report and b'\r\n0-3\r\n' in report, report
    for name in names:
        assert b'\r\n' + name + b'\r\n' in report, report
    assert re.search(rb'ITS-PCI-MSIX-0000:00:07.0\s+0\s+Edge\s+xhci_hcd', report), report
    # Check the complete kernel log in the guest. Dumping it through emulated
    # PL011 can itself exceed issue()'s deadline in Debug, even after both boots
    # and USB enumeration have succeeded. Count matching lines so the echoed
    # command's pattern text cannot be mistaken for a kernel error.
    failure_patterns = 'Timeout while waiting|Command Aborted|Host System Error|HC died'
    report = issue(guest, "dmesg > /tmp/usb-boot.log && "
                   f"grep -Ec '{failure_patterns}' /tmp/usb-boot.log")
    assert re.search(rb'\r\n\s*0\r\n', report), report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='usb-handoff-', dir=ROOT / 'build') as temporary:
        variables = Path(temporary) / 'vars.fd'
        shutil.copyfile(args.variables_template, variables)
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', '4',
                       '--ram-mib', '4096', '--firmware', str(args.firmware.resolve()),
                       '--uefi-vars', str(variables), '--kernel', str(args.kernel.resolve()),
                       '--initrd', str(args.initrd.resolve()), '--append', 'console=ttyAMA0 acpi=force',
                       '--usb', '--net', 'user', '--rng', 'host', '--timeout-ms', '180000'])
        try:
            check(guest, 0)
            start = len(guest.stdout)
            guest.send(b'reboot -f\n')
            guest.expect(b'reboot: Restarting system', start=start)
            check(guest, start)
            guest.send(b'poweroff -f\n')
            guest.finish()
            assert not guest.stderr, guest.stderr
            print('UEFI to Debian USB handoff: keyboard/pointer, MSI-X, four CPUs, guest reboot')
        finally:
            prefix = ROOT / 'build' / (args.binary.parent.name + '-usb-handoff')
            prefix.with_suffix('.log').write_bytes(guest.stdout)
            prefix.with_suffix('.err').write_bytes(guest.stderr)
            guest.close()


if __name__ == '__main__':
    main()
