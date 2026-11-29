#!/usr/bin/env python3
"""Exercise a private full-distribution VM: EFI boot, SSH, persistence and reboot.

The VM directory must come from build_debian_install.py/build_ubuntu_guest.py.
This test intentionally updates its writable guest disk and private variables.
It never mounts a host disk or changes the user's SSH configuration.
"""
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import re
import socket
import time
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest
from test_forwarding import available_port
from test_linux_rootfs import ssh_command
from test_tpm_backend import Sidecar

READY = b'SKOPJEMU_DISTRO_READY'
BOOT_SECONDS = 180  # includes first-boot cloud-init for Ubuntu
SHUTDOWN_SECONDS = 60  # systemd must flush and unmount the installed root disk
PAYLOAD = bytes(range(256)) * 4096 + b'full distribution persistence\0\xff\n'
LOG_INTERVAL_SECONDS = 2
SSH_READY_SECONDS = 30  # DHCP/service activation may outlive the serial report
SSH_BANNER_BYTES = 255
SSH_PROBE_SECONDS = 5  # one connection must not consume the entire readiness window
SSH_COMMAND_SECONDS = 60  # full OS login/session setup and cold executables, including Debug
COMPUTE_IO_SECONDS = 90  # about 1 GiB hashed across four interleaved CPUs, plus durable disk I/O
SESSION_TIMEOUT_MS = 10 * 60 * 1000  # outer bound covers two EFI boots and the workload; stages have shorter limits


class RecordedGuest(Guest):
    def __init__(self, command, prefix):
        self.prefix = prefix
        self.last_log = 0
        super().__init__(command, tty=True)

    def save_logs(self):
        self.prefix.with_suffix('.log').write_bytes(self.stdout)
        self.prefix.with_suffix('.err').write_bytes(self.stderr)

    def pump(self, timeout=0.1):
        super().pump(timeout)
        now = time.monotonic()
        if now - self.last_log >= LOG_INTERVAL_SECONDS:
            self.save_logs()
            self.last_log = now


def identity(guest, start=0):
    guest.expect(READY, start=start, timeout=BOOT_SECONDS)
    report = bytes(guest.stdout[start:])
    match = re.search(rb'SKOPJEMU_DISTRO_HOST_KEY_BEGIN\r?\n(.*?)SKOPJEMU_DISTRO_HOST_KEY_END', report, re.S)
    assert match, report[-3000:]
    key = re.search(rb'^ssh-ed25519 ([A-Za-z0-9+/=]+)(?: |\r?$)', match[1], re.M)
    assert key, match[1]
    return b'ssh-ed25519 ' + key[1]


def wait_for_ssh(guest, port):
    # A host forwarding listener accepts before the guest has an address. Require
    # the guest's protocol banner, then authenticate with the pinned host key.
    # The serial report proves boot identity, not network-service readiness.
    deadline = time.monotonic() + SSH_READY_SECONDS
    last_error = None
    while time.monotonic() < deadline:
        guest.pump(0)
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with socket.create_connection(('127.0.0.1', port), timeout=min(SSH_PROBE_SECONDS, remaining)) as connection:
                banner = bytearray()
                while b'\n' not in banner and len(banner) < SSH_BANNER_BYTES:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    connection.settimeout(min(SSH_PROBE_SECONDS, remaining))
                    data = connection.recv(SSH_BANNER_BYTES - len(banner))
                    if not data:
                        break
                    banner.extend(data)
                if banner.startswith(b'SSH-2.0-'):
                    return
                last_error = f'unexpected SSH banner: {bytes(banner)!r}'
        except OSError as error:
            last_error = str(error)
        guest.pump(0.1)
    raise AssertionError(f'guest SSH did not become reachable: {last_error}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'vm'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--distribution', choices=('debian', 'ubuntu'), required=True)
    parser.add_argument('--swtpm', type=Path)
    args = parser.parse_args()
    work = args.vm.resolve()
    manifest = json.loads((work / 'manifest.json').read_text())
    assert 'acceptance' in manifest['purpose']
    inputs = {name: {'path': str(getattr(args, name).resolve()),
                     'sha256': hashlib.sha256(getattr(args, name).read_bytes()).hexdigest()}
              for name in ('binary', 'firmware')}
    lock = (work / 'vm.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    port = available_port()
    base = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--ram-mib', '4096', '--cpus', '4',
            '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(work / 'vars.fd'),
            '--disk', str(work / 'system.raw'), '--disk-writable', '--net', 'user',
            '--hostfwd', f'tcp::{port}-:22', '--rng', 'host', '--usb', '--timeout-ms', str(SESSION_TIMEOUT_MS)]
    if args.distribution == 'ubuntu':
        base += ['--cdrom', str(work / 'seed.iso')]
    engine = None
    if args.swtpm:
        (work / 'tpm').mkdir(mode=0o700, exist_ok=True)
        engine = Sidecar(args.swtpm, work / 'tpm')
        base += ['--tpm-swtpm', str(engine.data), '--tpm-control', str(engine.control)]
    known = work / 'known_hosts'
    report = []
    host_key = None
    digest = hashlib.sha256(PAYLOAD).hexdigest().encode()

    def ssh(command, **kwargs):
        kwargs.setdefault('timeout', SSH_COMMAND_SECONDS)
        return ssh_command(port, work / 'id_ed25519', known, command, user='skopje',
                           on_wait=lambda: guest.pump(0), **kwargs)

    def lifecycle(operation):
        result = ssh('sudo systemctl ' + operation, success=None)
        # OpenSSH uses 255 when shutdown closes the connection before an exit
        # status arrives. The caller must still prove the requested transition.
        assert result.returncode in (0, 255), (result.returncode, result.stderr)

    def check(guest, start=0):
        nonlocal host_key
        key = identity(guest, start)
        if host_key is None:
            host_key = key
        else:
            assert key == host_key, 'SSH host identity changed after reboot/relaunch'
        known.write_bytes(f'[127.0.0.1]:{port} '.encode() + key + b'\n')
        wait_for_ssh(guest, port)
        # No direct kernel/initrd is provided: GRUB and the installed distribution
        # must discover the GPT/ESP and load their own kernel and initramfs.
        command = (
            f'set -eu; . /etc/os-release; test "$ID" = {args.distribution}; '
            'test "$(nproc)" = 4; test "$(getconf LONG_BIT)" = 64; '
            'test -d /sys/firmware/efi; test -d /sys/bus/pci/devices/0000:00:07.0; '
            'test "$(basename "$(readlink /sys/bus/pci/devices/0000:00:07.0/driver)")" = xhci_hcd; '
            'test "$(findmnt -n -o FSTYPE /)" = ext4; '
            'uname -a; cat /etc/os-release; findmnt /; systemctl is-active ssh'
        )
        if engine:
            command += '; test -c /dev/tpm0; test -c /dev/tpmrm0; test "$(cat /sys/class/tpm/tpm0/tpm_version_major)" = 2'
        result = ssh(command)
        report.append(result.stdout.decode())
        return len(guest.stdout)

    try:
        for launch in range(2):
            prefix = work / f'{args.binary.parent.name}-{args.distribution}-{launch}'
            guest = RecordedGuest(base, prefix)
            try:
                check(guest)
                if launch == 0:
                    ssh('cat > /home/skopje/persistence.bin && sync', data=PAYLOAD)
                    assert ssh('sha256sum /home/skopje/persistence.bin').stdout.split()[0] == digest
                    # Keep all four CPUs runnable while storage interrupts and
                    # MMIO exits compete for scheduling. A trap-heavy CPU must
                    # not monopolize the interleaved backend's execution slice.
                    ssh('set -eu; pids=""; for cpu in 0 1 2 3; do '
                        'taskset -c "$cpu" sh -c \'i=0; while [ "$i" -lt 256 ]; do '
                        'sha256sum /home/skopje/persistence.bin >/dev/null; i=$((i+1)); done\' & '
                        'pids="$pids $!"; done; '
                        'dd if=/dev/zero of=/home/skopje/io-stress.bin bs=1M count=16 conv=fsync status=none; '
                        'for pid in $pids; do wait "$pid"; done; rm /home/skopje/io-stress.bin; sync',
                        timeout=COMPUTE_IO_SECONDS)
                    start = len(guest.stdout)
                    # SSH can close normally or lose its connection during reboot.
                    lifecycle('reboot')
                    guest.expect(b'reboot: Restarting system', start=start, timeout=SHUTDOWN_SECONDS)
                    check(guest, start)
                assert ssh('cat /home/skopje/persistence.bin').stdout == PAYLOAD
                start = len(guest.stdout)
                lifecycle('poweroff')
                guest.expect(b'reboot: Power down', start=start, timeout=SHUTDOWN_SECONDS)
                guest.finish()
                assert b'EXT4-fs error' not in guest.stdout, guest.stdout[-3000:]
                for failure in (b'soft lockup', b'hard LOCKUP', b'detected stalls on CPUs'):
                    assert failure not in guest.stdout, f'guest watchdog reported {failure!r}; inspect serial log'
            finally:
                guest.save_logs()
                guest.close()
        evidence = {'distribution': args.distribution, 'inputs': inputs, 'vm_manifest': manifest,
                    'passed': ['disk-only EFI boot', '4 CPUs', 'ext4 root', 'PCI xHCI', 'key-only SSH',
                               'four-CPU compute with storage I/O', 'guest reboot', 'process relaunch',
                               'byte-transparent transfer and persistence',
                               *(['TPM2 CRB'] if engine else [])], 'guest_reports': report}
        (work / (args.binary.parent.name + '-acceptance.json')).write_text(json.dumps(evidence, indent=2) + '\n')
        print(json.dumps(evidence))
    finally:
        if engine:
            engine.close()
        lock.close()


if __name__ == '__main__':
    main()
