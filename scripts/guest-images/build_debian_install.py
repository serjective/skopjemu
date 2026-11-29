#!/usr/bin/env python3
"""Prepare a disposable Debian Arm64 installer VM; never mount or partition host disks.

The unmodified Debian installer performs the actual installation inside Skopjemu.
An appended preseed targets only the VM's /dev/vda and installs a key-only SSH
acceptance account. This builder refuses an existing output directory.
"""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
from build_linux_initramfs import entry

GIB = 1024 ** 3
DISK_BYTES = 16 * GIB  # sparse guest disk; real writes consume host space
READY_SERVICE = b'''[Unit]
Description=Skopjemu distribution acceptance identity
After=ssh.service network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/skopjemu-report
[Install]
WantedBy=multi-user.target
'''
READY_SCRIPT = b'''#!/bin/sh
exec >/dev/ttyAMA0 2>&1
echo SKOPJEMU_DISTRO_HOST_KEY_BEGIN
cat /etc/ssh/ssh_host_ed25519_key.pub
echo SKOPJEMU_DISTRO_HOST_KEY_END
cat /etc/os-release
uname -a
echo SKOPJEMU_DISTRO_READY
'''


def preseed():
    # Copy prepared files in late_command to avoid embedding shell-quoted keys
    # or multi-line systemd units in debconf's single-line value syntax.
    late = ' && '.join([
        'mkdir -p /target/home/skopje/.ssh /target/usr/local/sbin /target/etc/sudoers.d /target/etc/ssh/sshd_config.d',
        'cp /skopjemu/authorized_keys /target/home/skopje/.ssh/authorized_keys',
        'in-target chown -R skopje:skopje /home/skopje/.ssh',
        'in-target chmod 700 /home/skopje/.ssh',
        'in-target chmod 600 /home/skopje/.ssh/authorized_keys',
        'cp /skopjemu/sudoers /target/etc/sudoers.d/skopjemu-acceptance',
        'in-target chmod 440 /etc/sudoers.d/skopjemu-acceptance',
        'cp /skopjemu/sshd.conf /target/etc/ssh/sshd_config.d/skopjemu-acceptance.conf',
        'cp /skopjemu/report /target/usr/local/sbin/skopjemu-report',
        'cp /skopjemu/report.service /target/etc/systemd/system/skopjemu-report.service',
        'in-target systemctl enable skopjemu-report.service',
    ])
    # Official d-i trixie preseed schema. No installer/root shell replacement,
    # unsigned-package override, or firmware authentication bypass is involved.
    return f'''d-i debian-installer/locale string en_US.UTF-8
d-i keyboard-configuration/xkb-keymap select us
d-i netcfg/choose_interface select auto
d-i netcfg/get_hostname string skopjemu-debian
d-i netcfg/get_domain string local
d-i mirror/country string manual
d-i mirror/http/hostname string deb.debian.org
d-i mirror/http/directory string /debian
d-i mirror/http/proxy string
d-i passwd/root-login boolean false
d-i passwd/user-fullname string Skopjemu Acceptance
d-i passwd/username string skopje
d-i passwd/user-password-crypted password !
d-i clock-setup/utc boolean true
d-i time/zone string UTC
d-i clock-setup/ntp boolean false
d-i partman-auto/disk string /dev/vda
d-i partman-auto/method string regular
d-i partman-auto/choose_recipe select atomic
d-i partman-partitioning/confirm_write_new_label boolean true
d-i partman/choose_partition select finish
d-i partman/confirm boolean true
d-i partman/confirm_nooverwrite boolean true
d-i partman-lvm/device_remove_lvm boolean true
d-i partman-md/device_remove_md boolean true
d-i base-installer/install-recommends boolean false
tasksel tasksel/first multiselect standard, ssh-server
d-i pkgsel/include string openssh-server sudo
d-i pkgsel/upgrade select none
popularity-contest popularity-contest/participate boolean false
d-i grub-installer/only_debian boolean true
d-i grub-installer/force-efi-extra-removable boolean true
d-i debian-installer/add-kernel-opts string console=ttyAMA0,115200
d-i preseed/late_command string {late}
d-i finish-install/reboot_in_progress note
d-i debian-installer/exit/poweroff boolean true
'''.encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('kernel', 'initrd', 'variables-template', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output exists; choose a fresh private VM directory')
    if shutil.disk_usage(args.output.parent).free < 8 * GIB:
        parser.error('allow at least 8 GiB free for installer downloads and guest writes')
    original = args.initrd.read_bytes()
    archive = bytearray(gzip.decompress(original))
    if not archive.startswith(b'070701'):
        parser.error('expected a Debian gzip-compressed newc installer initramfs')
    previous = os.umask(0o077)
    try:
        args.output.mkdir(mode=0o700)
        output = args.output.resolve()
        identity = output / 'id_ed25519'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'skopjemu-distribution-acceptance', '-f', str(identity)], check=True)
        public = identity.with_suffix('.pub').read_bytes()
        config = preseed()
        (output / 'preseed.cfg').write_bytes(config)
        files = [
            ('preseed.cfg', stat.S_IFREG | 0o600, config),
            ('skopjemu', stat.S_IFDIR | 0o755, b''),
            ('skopjemu/authorized_keys', stat.S_IFREG | 0o600, public),
            ('skopjemu/sudoers', stat.S_IFREG | 0o440, b'skopje ALL=(ALL) NOPASSWD: ALL\n'),
            ('skopjemu/sshd.conf', stat.S_IFREG | 0o644, b'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n'),
            ('skopjemu/report', stat.S_IFREG | 0o755, READY_SCRIPT),
            ('skopjemu/report.service', stat.S_IFREG | 0o644, READY_SERVICE),
            ('TRAILER!!!', 0, b''),
        ]
        archive.extend(bytes(-len(archive) % 4))
        for inode, (name, mode, data) in enumerate(files, 1):
            archive.extend(entry(name, mode, data, inode=inode))
        (output / 'installer.cpio').write_bytes(archive)
        with (output / 'system.raw').open('xb') as disk:
            disk.truncate(DISK_BYTES)
        shutil.copyfile(args.variables_template, output / 'vars.fd')
        manifest = {'disk_bytes': DISK_BYTES, 'purpose': 'disposable Debian installation and key-only SSH acceptance',
                    'inputs': {name: {'path': str(getattr(args, name).resolve()), 'sha256': hashlib.sha256(getattr(args, name).read_bytes()).hexdigest()}
                               for name in ('kernel', 'initrd', 'variables_template')},
                    'installer_sha256': hashlib.sha256(archive).hexdigest()}
        (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        print(f'Disposable installer VM prepared: {output}')
    finally:
        os.umask(previous)


if __name__ == '__main__':
    main()
