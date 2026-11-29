#!/usr/bin/env python3
"""Provision a private VM variable store with owner keys and pinned Microsoft trust.

The explicitly selected microsoft-compatible policy trusts 2011/2023 Windows
and third-party UEFI CAs, with Microsoft's architecture-specific image-hash dbx.
It intentionally excludes optional 2011-CA/SVN revocations that invalidate older
installation media. This is a compatibility policy, not the strictest policy.
No host keys, firmware, or trust settings are changed. Keep the output private.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
from urllib.parse import quote
import uuid

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_secure_boot_fixture import (GLOBAL, IMAGE_SECURITY, authenticate,
                                      signature_lists, run)
from build_uefi_disk import unified_kernel, disk_image
from test_linux import Guest, PROMPT
from test_uefi import issue
from test_secure_boot import read_variable, update, variable_path

COMMIT = 'daa32713651f2ffe97b18df5aaf93ffe238aa464'
REPOSITORY = 'https://github.com/microsoft/secureboot_objects'
SHA256_SIGNATURE = uuid.UUID('c1c41626-504c-4092-aca9-41f936934328')  # EFI_CERT_SHA256_GUID
MICROSOFT_OWNER = uuid.UUID('77fa9abd-0359-4d32-bd60-28f4e78f784b')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def hash_revocations(document, architecture):
    hashes = []
    for entry in document['images'][architecture]:
        if entry['hashType'] != 'SHA256':
            raise ValueError('unsupported revocation hash type')
        value = bytes.fromhex(entry['authenticodeHash'])
        if len(value) != 32:
            raise ValueError('invalid SHA-256 revocation')
        if value not in hashes:
            hashes.append(value)
    if not hashes:
        raise ValueError('empty revocation policy')
    # EFI_SIGNATURE_LIST header28, then signature-owner GUID16 + digest32.
    size = 16 + 32
    return (SHA256_SIGNATURE.bytes_le + struct.pack('<III', 28 + size * len(hashes), 0, size)
            + b''.join(MICROSOFT_OWNER.bytes_le + value for value in hashes))


def fetch_sources(output):
    sources = json.loads(Path(__file__).with_name('secure_boot_sources.json').read_text())
    for name, source in sources.items():
        url = f'https://raw.githubusercontent.com/microsoft/secureboot_objects/{COMMIT}/{quote(source["path"])}'
        # Use the host curl trust store; Python installations may have a distinct
        # CA bundle. TLS verification stays enabled, plus pinned content hashes.
        run(['curl', '--fail', '--location', '--silent', '--show-error', '--max-time', '60',
             url, '--output', output / name])
        if digest(output / name) != source['sha256']:
            raise ValueError(f'pinned Microsoft object hash mismatch: {name}')
    return sources


def make_policy(args, output):
    sources = fetch_sources(output)
    for role in ('pk', 'kek', 'db'):
        run([args.openssl, 'req', '-new', '-x509', '-newkey', 'rsa:2048', '-sha256', '-nodes', '-days', '3650',
             '-subj', f'/CN=Skopjemu VM owner {role}/', '-keyout', output / (role + '.key'), '-out', output / (role + '.pem')])
        run([args.openssl, 'x509', '-in', output / (role + '.pem'), '-outform', 'DER', '-out', output / (role + '.der')])
    cert = lambda name: (output / (name + '.der')).read_bytes()
    owner = uuid.uuid4()
    certificates = lambda names: signature_lists([cert(name) for name in names], owner=owner)
    lists = {
        'PK': certificates(['pk']),
        'KEK': certificates(['kek', 'microsoft-kek-2023']),
        'db': certificates(['db', 'windows-2011', 'windows-2023', 'uefi-2011', 'uefi-2023']),
        'dbx': hash_revocations(json.loads((output / 'dbx.json').read_text()), 'aarch64'),
    }
    now = datetime.now(timezone.utc).replace(microsecond=0)
    for name, data in lists.items():
        guid = GLOBAL if name in ('PK', 'KEK') else IMAGE_SECURITY
        signer = 'pk' if name in ('PK', 'KEK') else 'kek'
        authenticate(args.openssl, output, name, guid, data, signer, now, name.lower())
    # A complete, owner-signed UKI verifies the durable User Mode policy after
    # reboot. Its initrd/cmdline are authenticated too; no direct boot bypass.
    unsigned = output / 'owner-unsigned.efi'
    unsigned.write_bytes(unified_kernel(args.stub.read_bytes(), args.kernel.read_bytes(), args.initrd.read_bytes()))
    run([args.osslsigncode.resolve(), 'sign', '-certs', output / 'db.pem', '-key', output / 'db.key',
         '-h', 'sha256', '-in', unsigned, '-out', output / 'owner.efi'])
    (output / 'owner.raw').write_bytes(disk_image((output / 'owner.efi').read_bytes()))
    # Also retain an unsigned disk for an actual policy rejection check.
    (output / 'unsigned.raw').write_bytes(disk_image(unsigned.read_bytes()))
    return lists, {
        'policy': args.policy, 'signature_owner': str(owner), 'architecture': 'aarch64', 'timestamp_utc': now.isoformat(),
        'microsoft_repository': REPOSITORY, 'microsoft_commit': COMMIT, 'sources': sources,
        'excluded_optional_revocations': ['Windows Production PCA 2011 certificate', 'Windows SVN records'],
        'owner_certificates': {role: digest(output / (role + '.der')) for role in ('pk', 'kek', 'db')},
        'variable_sha256': {name: hashlib.sha256(data).hexdigest() for name, data in lists.items()},
        'inputs': {name: {'path': str(getattr(args, name).resolve()), 'sha256': digest(getattr(args, name))}
                   for name in ('firmware', 'variables_template', 'kernel', 'initrd', 'stub')},
    }


def enroll(args, output, lists):
    variables = output / 'pending.fd'
    shutil.copyfile(args.variables_template, variables)
    command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
               '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables), '--timeout-ms', '180000']
    guest = Guest(command + ['--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve())])
    try:
        guest.expect(PROMPT, timeout=60)
        issue(guest, 'mount -t efivarfs none /sys/firmware/efi/efivars')
        assert read_variable(guest, 'SetupMode') == b'\1', 'requires a fresh Setup Mode template'
        assert read_variable(guest, 'SecureBoot') == b'\0'
        # PK must be last: installing it ends unauthenticated initial enrollment.
        for name in ('db', 'dbx', 'KEK', 'PK'):
            guid = GLOBAL if name in ('PK', 'KEK') else IMAGE_SECURITY
            status, report = update(guest, variable_path(name, guid), (output / (name.lower() + '.auth')).read_bytes())
            assert status == 0, report
            assert read_variable(guest, name, guid) == lists[name]
        assert read_variable(guest, 'SetupMode') == b'\0'
        guest.send(b'poweroff -f\n')
        guest.finish()
    finally:
        (output / 'enrollment.log').write_bytes(guest.stdout + guest.stderr)
        guest.close()
    guest = Guest(command + ['--disk', str(output / 'owner.raw')])
    try:
        guest.expect(PROMPT, timeout=60)
        issue(guest, 'mount -t efivarfs none /sys/firmware/efi/efivars')
        assert read_variable(guest, 'SecureBoot') == b'\1'
        assert read_variable(guest, 'SetupMode') == b'\0'
        for name, expected in lists.items():
            guid = GLOBAL if name in ('PK', 'KEK') else IMAGE_SECURITY
            assert read_variable(guest, name, guid) == expected
        # The bootstrap used virtio storage, while the eventual VM may use
        # NVMe or optical boot. Remove generated boot variables from this fresh
        # private store, avoiding a stale shell-first BootOrder after paths change.
        # These are ordinary boot-manager variables, not authentication policy.
        prefix = '/sys/firmware/efi/efivars/'
        report = issue(guest, f'cleanup=0; for path in {prefix}BootOrder-{GLOBAL} {prefix}Boot????-{GLOBAL}; do '
                       'if test -e "$path"; then /bin/busybox chattr -i "$path" && /bin/busybox rm "$path" || { cleanup=1; break; }; fi; done; echo CLEAN_BOOT:$cleanup')
        assert b'\r\nCLEAN_BOOT:0\r\n' in report, report
        guest.send(b'poweroff -f\n')
        guest.finish()
    finally:
        (output / 'verification.log').write_bytes(guest.stdout + guest.stderr)
        guest.close()
    # Test rejection on a clone so fallback boot-order changes cannot alter the
    # provisioned store. The original firmware template is never opened writable.
    rejected = output / 'negative.fd'
    shutil.copyfile(variables, rejected)
    negative_command = command.copy()
    negative_command[negative_command.index(str(variables))] = str(rejected)
    guest = Guest(negative_command + ['--disk', str(output / 'unsigned.raw')], tty=True)
    try:
        from test_uefi import SHELL
        import re
        guest.expect(SHELL, timeout=60)
        assert re.search(rb'BdsDxe: failed to load .*UEFI Misc Device.*: Access Denied', guest.stdout)
        assert b'SKOPJEMU_LINUX_READY' not in guest.stdout
        guest.send(b'\x01x')
        guest.finish()
    finally:
        (output / 'rejection.log').write_bytes(guest.stdout + guest.stderr)
        guest.close()
    rejected.unlink()
    variables.rename(output / 'vars.fd')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'kernel', 'initrd', 'stub', 'osslsigncode', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--policy', choices=['microsoft-compatible'], required=True,
                        help='explicit compatibility policy')
    parser.add_argument('--openssl', default='openssl')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output already exists; use a fresh private directory')
    previous_mask = os.umask(0o077)
    try:
        args.output.mkdir(parents=True, mode=0o700)
        output = args.output.resolve()
        lists, manifest = make_policy(args, output)
        # Leave a provenance manifest even if guest validation fails. Only vars.fd
        # together with verified=true constitutes a completed provisioning result.
        manifest['verified'] = False
        (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        enroll(args, output, lists)
        assert digest(args.variables_template) == manifest['inputs']['variables_template']['sha256']
        manifest.update(verified=True, variables_sha256=digest(output / 'vars.fd'))
        (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        print(f'Provisioned {output / "vars.fd"}: SecureBoot=1, SetupMode=0; unsigned disk rejected.')
        print('Keep owner keys private and backed up; copy vars.fd for each VM. Compatibility policy retains 2011 CAs.')
    finally:
        os.umask(previous_mask)


if __name__ == '__main__':
    main()
