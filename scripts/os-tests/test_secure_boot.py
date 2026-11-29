#!/usr/bin/env python3
"""Verify real firmware authentication, durable policy and negative image/update cases."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_secure_boot_fixture import GLOBAL, IMAGE_SECURITY
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue, SHELL


def variable_path(name, guid=GLOBAL):
    return f'/sys/firmware/efi/efivars/{name}-{guid}'


def read_variable(guest, name, guid=GLOBAL):
    report = issue(guest, f'echo VAR_BEGIN; /bin/busybox base64 {variable_path(name, guid)}; echo VAR_END')
    match = re.search(rb'\r\nVAR_BEGIN\r\n(.*?)\r\nVAR_END\r\n', report, re.S)
    assert match, report
    data = base64.b64decode(re.sub(rb'\s', b'', match[1]), validate=True)
    assert len(data) >= 4
    return data[4:]  # efivarfs attributes precede the UEFI variable data


def update(guest, path, contents):
    encoded = base64.b64encode(contents).decode()
    issue(guest, ': > /tmp/auth-update.b64')
    # Keep each serial command comfortably below the 4096-byte host input queue.
    for offset in range(0, len(encoded), 400):
        issue(guest, f"printf '%s' '{encoded[offset:offset + 400]}' >> /tmp/auth-update.b64")
    report = issue(guest, f'/bin/busybox base64 -d /tmp/auth-update.b64 > /tmp/auth-update; cat /tmp/auth-update > {path}; echo UPDATE_RESULT:$?')
    status = re.search(rb'\r\nUPDATE_RESULT:(\d+)\r\n', report)
    assert status, report
    return int(status[1]), report


def save(guest, binary, label):
    (ROOT / 'build' / f'{binary.parent.name}-secure-boot-{label}.log').write_bytes(guest.stdout + guest.stderr)
    guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'fixture'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    template_digest = hashlib.sha256(args.variables_template.read_bytes()).digest()
    manifest = json.loads((args.fixture / 'manifest.json').read_text())
    for source in manifest['inputs'].values():
        assert hashlib.sha256(Path(source['path']).read_bytes()).hexdigest() == source['sha256']
    for name, digest in manifest['disks'].items():
        assert hashlib.sha256((args.fixture / (name + '.raw')).read_bytes()).hexdigest() == digest
    base_command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
                    '--firmware', str(args.firmware.resolve()), '--timeout-ms', '90000']
    with tempfile.TemporaryDirectory(prefix='secure-', dir=ROOT / 'build') as directory:
        directory = Path(directory)
        enrolled = directory / 'enrolled.fd'
        shutil.copyfile(args.variables_template, enrolled)
        # SetupMode is the real initial provisioning state. No custom-mode
        # override, patched authentication policy or Windows test signing is used.
        guest = Guest(base_command + ['--uefi-vars', str(enrolled), '--kernel', manifest['inputs']['kernel']['path'], '--initrd', manifest['inputs']['initrd']['path']])
        try:
            guest.expect(PROMPT, timeout=45)
            issue(guest, 'mount -t efivarfs none /sys/firmware/efi/efivars')
            assert read_variable(guest, 'SetupMode') == b'\1'
            assert read_variable(guest, 'SecureBoot') == b'\0'
            for name, guid, label in [('db', IMAGE_SECURITY, 'db'), ('dbx', IMAGE_SECURITY, 'dbx'), ('KEK', GLOBAL, 'kek'), ('PK', GLOBAL, 'pk')]:
                status, report = update(guest, variable_path(name, guid), (args.fixture / (label + '.auth')).read_bytes())
                assert status == 0, report
            assert read_variable(guest, 'SetupMode') == b'\0'
            guest.send(b'poweroff -f\n')
            guest.finish()
        finally:
            save(guest, args.binary, 'enrollment')
        # A fresh VM must authenticate the complete UKI (kernel+initrd+cmdline)
        # from PCI storage. It receives no direct kernel/initramfs shortcuts.
        guest = Guest(base_command + ['--uefi-vars', str(enrolled), '--disk', str((args.fixture / 'trusted.raw').resolve())])
        try:
            guest.expect(PROMPT, timeout=45)
            issue(guest, 'mount -t efivarfs none /sys/firmware/efi/efivars')
            assert read_variable(guest, 'SecureBoot') == b'\1'
            assert read_variable(guest, 'SetupMode') == b'\0'
            # efivarfs marks db immutable after enumeration; clear that filesystem guard
    # so writes reach SetVariable and firmware authentication.
            report = issue(guest, f'/bin/busybox chattr -i {variable_path("db", IMAGE_SECURITY)}; echo ATTR_RESULT:$?')
            assert b'\r\nATTR_RESULT:0\r\n' in report, report
            database = read_variable(guest, 'db', IMAGE_SECURITY)
            status, report = update(guest, variable_path('db', IMAGE_SECURITY), (args.fixture / 'db-update.auth').read_bytes())
            assert status == 0, report
            assert read_variable(guest, 'db', IMAGE_SECURITY) == database
            for label in ('db-unauthorized', 'db-update'):
                # First: valid signature from an unauthorized key. Second:
                # replay of an already accepted timestamp/signature, unchanged.
                status, report = update(guest, variable_path('db', IMAGE_SECURITY), (args.fixture / (label + '.auth')).read_bytes())
                assert status != 0, (label, report)
                assert read_variable(guest, 'db', IMAGE_SECURITY) == database
            guest.send(b'poweroff -f\n')
            guest.finish()
        finally:
            save(guest, args.binary, 'trusted')
        for name in ('unsigned', 'tampered', 'revoked'):
            variables = directory / (name + '.fd')
            shutil.copyfile(enrolled, variables)
            guest = Guest(base_command + ['--uefi-vars', str(variables), '--disk', str((args.fixture / (name + '.raw')).resolve())], tty=True)
            try:
                guest.expect(SHELL, timeout=45)
                assert b'SKOPJEMU_LINUX_READY' not in guest.stdout
                # EDK II's BDS reports EFI_ACCESS_DENIED for policy-rejected
                # disk images; require an attempted disk load, not just a shell.
                assert re.search(rb'BdsDxe: failed to load .*UEFI Misc Device.*: Access Denied', guest.stdout), guest.stdout[-3000:]
                guest.send(b'\x01x')
                guest.finish()
            finally:
                save(guest, args.binary, name)
        assert hashlib.sha256(args.variables_template.read_bytes()).digest() == template_digest
        print('Secure Boot: durable PK/KEK/db/dbx, signed disk-only Linux boot, authenticated update, replay/wrong-key rejection, unsigned/tampered/revoked image rejection')


if __name__ == '__main__':
    main()
