#!/usr/bin/env python3
"""Accept real EDK II boot, durable variables, and Linux EFI/ACPI discovery."""
import argparse
import base64
import hashlib
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile

from test_linux import Guest, PROMPT, ROOT

BOOT_SECONDS = 60
SESSION_MILLISECONDS = 180_000
SHELL = b"Shell>"
VARIABLE_GUID = "a4f17e31-9ac9-4269-9ab6-e207a7689d56"
VARIABLE = "SkopjemuAcceptance"
VALUE = b"SKOPJEMU_NV_42"
HEX_VALUE = VALUE.hex(" ").upper().encode()
ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def issue(guest, command, prompt=PROMPT):
    start = len(guest.stdout)
    guest.send(command.encode() + (b"\r" if prompt == SHELL else b"\n"))
    guest.expect(prompt, start=start)
    return ANSI.sub(b"", bytes(guest.stdout[start:]))


def save(guest, binary, label):
    (ROOT / "build" / f"{binary.parent.name}-uefi-{label}.log").write_bytes(guest.stdout + guest.stderr)
    guest.close()


def rejected(command, message):
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    assert result.returncode != 0 and message in result.stderr, (result.returncode, result.stderr)


def shell_test(command, args, variables, temporary):
    guest = Guest(command, tty=True)
    read = f"setvar {VARIABLE} -guid {VARIABLE_GUID}"
    try:
        guest.expect(SHELL, timeout=BOOT_SECONDS)
        assert b"UEFI" in issue(guest, "ver", SHELL)
        issue(guest, read + " -nv -bs -rt =" + VALUE.hex(), SHELL)
        assert HEX_VALUE in issue(guest, read, SHELL)
        # Test locks against a live VM without ever opening a second HVF VM.
        rejected(command, b"conflicting file lock")
        guest.send(b"\x01p")
        guest.expect(b"Paused", diagnostic=True)
        guest.send(b"\x01p")
        guest.expect(b"Running", diagnostic=True)
        start = len(guest.stdout)
        guest.send(b"reset -w\r")
        guest.expect(b"UEFI firmware", start=start, timeout=BOOT_SECONDS)
        guest.expect(SHELL, start=start, timeout=BOOT_SECONDS)
        assert HEX_VALUE in issue(guest, read, SHELL)
        start = len(guest.stdout)
        guest.send(b"\x01r")
        guest.expect(b"Reset requested", diagnostic=True)
        guest.expect(b"UEFI firmware", start=start, timeout=BOOT_SECONDS)
        guest.expect(SHELL, start=start, timeout=BOOT_SECONDS)
        assert HEX_VALUE in issue(guest, read, SHELL)
        guest.send(b"reset -s\r")
        guest.finish()
    finally:
        save(guest, args.binary, "shell")
    guest = Guest(command)
    try:
        guest.expect(SHELL, timeout=BOOT_SECONDS)
        assert HEX_VALUE in issue(guest, read, SHELL) # new process, fresh RAM and file owner
        guest.send(b"reset -s\r")
        guest.finish()
    finally:
        save(guest, args.binary, "shell-reopen")
    # A hard-link alias must fail before guest execution, leaving code intact.
    alias = temporary / "code-alias.fd"
    os.link(args.firmware, alias)
    alias_command = list(command)
    alias_command[alias_command.index("--uefi-vars") + 1] = str(alias)
    rejected(alias_command, b"conflicting file lock")
    short = temporary / "short.fd"
    short.write_bytes(b"\xff" * 4096)
    alias_command[alias_command.index("--uefi-vars") + 1] = str(short)
    rejected(alias_command, b"matching the flash bank size")
    rejected(command + ["--backend", "interp"], b"requires --backend hvf")
    rejected(command + ["--ram-mib", "64"], b"at least 128 MiB")
    assert variables.read_bytes() != args.variables_template.read_bytes()
    print("UEFI shell: commands, variables across guest/host reset and relaunch, pause, shutdown, image exclusion")


def read_guest_bytes(guest, path):
    # Temporarily quiet kernel console messages during an encoded transfer:
    # asynchronous device discovery can interrupt a base64 line after shell
    # readiness, especially with parallel CPUs. Keep the kernel ring buffer and
    # restore the original console level; never discard arbitrary encoded bytes.
    # Minimal initramfs fixtures expose BusyBox itself without a dmesg symlink.
    # Use a buffered read: ash's byte-at-a-time `read` returns failure after the
    # first digit from this proc sysctl. Its fields are separated by tabs.
    # Require quieting to succeed before transferring bytes, and check restore.
    report = issue(guest, "previous_level=$(/bin/busybox cut -f 1 /proc/sys/kernel/printk) && "
                   "/bin/busybox dmesg -n 1 && { "
                   f"echo BYTES_BEGIN; /bin/busybox base64 {path}; "
                   'echo BYTES_END; /bin/busybox dmesg -n "$previous_level"; '
                   "echo CONSOLE_RESTORE:$?; }")
    assert b"\r\nCONSOLE_RESTORE:0\r\n" in report, report
    match = re.search(rb"\r?\nBYTES_BEGIN\r?\n(.*?)\r?\nBYTES_END\r?\n", report, re.S)
    assert match, report
    return base64.b64decode(re.sub(rb"\s", b"", match[1]), validate=True)


def table(guest, name):
    data = read_guest_bytes(guest, f"/sys/firmware/acpi/tables/{name}")
    assert data[:4] == name.encode() and struct.unpack_from("<I", data, 4)[0] == len(data)
    assert sum(data) % 256 == 0, (name, data.hex())
    return data


def linux_test(command, args, temporary):
    disk = temporary / "disk.raw"
    disk.write_bytes(b"\0" * (8 * 1024 * 1024))
    command += ["--kernel", str(args.kernel.resolve()), "--initrd", str(args.initrd.resolve()),
                "--disk", str(disk), "--disk-writable", "--rng", "host", "--net", "user", "--display", "headless"]
    guest = Guest(command)
    try:
        guest.expect(PROMPT, timeout=BOOT_SECONDS)
        boot = bytes(guest.stdout)
        assert b"efi: EFI" in boot and b"psci: probing for conduit method from ACPI" in boot
        assert b"ACPI: Interpreter enabled" in boot and b"Remapping and enabling EFI services" in boot
        assert b"ACPI Error" not in boot and b"ACPI Exception" not in boot
        for name in ["FACP", "APIC", "GTDT", "SPCR", "DSDT"]:
            data = table(guest, name)
            (ROOT / "build" / f"{args.binary.parent.name}-uefi-{name}.bin").write_bytes(data)
            if name == "FACP":
                assert struct.unpack_from("<I", data, 112)[0] & (1 << 20) # HW_REDUCED_ACPI
                assert struct.unpack_from("<H", data, 129)[0] == 1 # PSCI, SMC conduit
            elif name == "GTDT":
                assert struct.unpack_from("<I", data, 64)[0] == 27 # virtual timer GSIV
                assert all(struct.unpack_from("<I", data, offset)[0] == 0 for offset in [48, 56, 72])
            elif name == "SPCR":
                assert struct.unpack_from("<Q", data, 44)[0] == 0x09000000
        report = issue(guest, "sleep 1; cat /proc/interrupts; test ! -e /sys/firmware/devicetree/base && echo ACPI_ONLY")
        assert b"\r\nACPI_ONLY\r\n" in report, report
        assert re.search(rb"\d+:\s+[1-9]\d*\s+GICv3\s+27\s+Level\s+arch_timer", report), report
        assert re.search(rb"\d+:\s+[1-9]\d*\s+GICv3\s+33\s+Level\s+uart-pl011", report), report
        # Exercise the ACPI-created virtio transport and persistent disk path.
        report = issue(guest, "echo ACPI_DISK_OK | /bin/busybox dd of=/dev/vda bs=512 conv=sync && /bin/busybox sync && /bin/busybox head -c 12 /dev/vda; echo")
        assert b"\r\nACPI_DISK_OK" in report, report
        report = issue(guest, "test -e /sys/class/net/eth0 && test -e /sys/class/drm/card0 && test -e /sys/class/input/event0 && echo ACPI_DEVICES_OK; /bin/busybox head -c 16 /dev/hwrng | /bin/busybox od -An -tx1")
        assert b"\r\nACPI_DEVICES_OK\r\n" in report, report
        assert re.search(rb"(?:[0-9a-f]{2} ){15}[0-9a-f]{2}", report), report
        runtime_path = f"/sys/firmware/efi/efivars/SkopjemuLinux-{VARIABLE_GUID}"
        # efivarfs prefixes payload with LE attributes: NV | BOOTSERVICE | RUNTIME.
        issue(guest, "mount -t efivarfs none /sys/firmware/efi/efivars")
        issue(guest, rf"printf '\007\000\000\000EFI_RUNTIME_PERSIST' > {runtime_path}")
        report = issue(guest, f"/bin/busybox tail -c +5 {runtime_path}; echo")
        assert b"\r\nEFI_RUNTIME_PERSIST\r\n" in report, report
        guest.send(b"poweroff -f\n")
        guest.finish()
        assert not guest.stderr, guest.stderr
    finally:
        save(guest, args.binary, "linux")
    assert disk.read_bytes().startswith(b"ACPI_DISK_OK\n")
    guest = Guest(command)
    try:
        guest.expect(PROMPT, timeout=BOOT_SECONDS)
        issue(guest, "mount -t efivarfs none /sys/firmware/efi/efivars")
        report = issue(guest, f"/bin/busybox tail -c +5 {runtime_path}; echo")
        assert b"\r\nEFI_RUNTIME_PERSIST\r\n" in report, report
        guest.send(b"poweroff -f\n")
        guest.finish()
    finally:
        save(guest, args.binary, "linux-reopen")
    print("UEFI Linux: EFI handoff, ACPI checksums/discovery, timer/serial, virtio disk/network/display/input/RNG, runtime-variable persistence, shutdown")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--firmware", type=Path, required=True)
    parser.add_argument("--variables-template", type=Path, required=True)
    parser.add_argument("--kernel", type=Path)
    parser.add_argument("--initrd", type=Path)
    args = parser.parse_args()
    if bool(args.kernel) != bool(args.initrd):
        parser.error("Linux acceptance requires both --kernel and --initrd")
    args.firmware = args.firmware.resolve()
    before = (digest(args.firmware), digest(args.variables_template))
    with tempfile.TemporaryDirectory(prefix="uefi-", dir=ROOT / "build") as temporary_name:
        temporary = Path(temporary_name)
        variables = temporary / "vars.fd"
        shutil.copyfile(args.variables_template, variables)
        command = [str(args.binary.resolve()), "--firmware", str(args.firmware),
                   "--uefi-vars", str(variables), "--timeout-ms", str(SESSION_MILLISECONDS)]
        if args.kernel:
            linux_test(command, args, temporary)
        else:
            shell_test(command, args, variables, temporary)
    assert before == (digest(args.firmware), digest(args.variables_template)), "input firmware/template was modified"


if __name__ == "__main__":
    main()
