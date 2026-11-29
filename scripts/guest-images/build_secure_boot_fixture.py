#!/usr/bin/env python3
"""Create private Secure Boot acceptance keys, authenticated updates and signed UKIs.

These local keys are for an isolated test VM. They do not enable Windows test
signing, change host trust, or enroll keys into the host firmware. Inputs remain
unchanged. provision_secure_boot.py supplies per-VM owner keys and Microsoft trust.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import uuid
from build_uefi_disk import unified_kernel, disk_image

GLOBAL = uuid.UUID('8be4df61-93ca-11d2-aa0d-00e098032b8c')
IMAGE_SECURITY = uuid.UUID('d719b2cb-3d3a-4596-a3bc-dad00e67656f')
X509 = uuid.UUID('a5c059a1-94e4-4aa7-87b5-ab155c2bf072')  # EFI_CERT_X509_GUID
PKCS7 = uuid.UUID('4aafd29d-68df-49ee-8aa9-347d375665a7')  # EFI_CERT_TYPE_PKCS7_GUID
OWNER = uuid.UUID('a760f086-2eb1-4112-81a2-4a220dd98c40')  # fixture signature-owner identity
AUTH_ATTRIBUTES = 1 | 2 | 4 | 0x20  # NV, boot-service, runtime, time-based authenticated write
WIN_CERT_REVISION = 0x0200
WIN_CERT_EFI_GUID = 0x0EF1


def timestamp(when):
    return struct.pack('<H6BIh2B', when.year, when.month, when.day, when.hour, when.minute, when.second, 0, 0, 0, 0, 0)


def signature_lists(certificates, owner=OWNER):
    result = b''
    for certificate in certificates:
        signature = owner.bytes_le + certificate
        # EFI_SIGNATURE_LIST: type GUID, total bytes, optional header bytes,
        # per-signature bytes. One X.509 certificate per list (sizes may differ).
        result += X509.bytes_le + struct.pack('<III', 28 + len(signature), 0, len(signature)) + signature
    return result


def run(command):
    subprocess.run([str(x) for x in command], check=True, stdout=subprocess.DEVNULL)


def authenticate(openssl, output, name, guid, contents, signer, when, label):
    time = timestamp(when)
    # The variable name is UTF16LE without a terminating NUL. Signed content
    # includes name/GUID/attributes/time/data, not just the signature list.
    payload = name.encode('utf-16le') + guid.bytes_le + struct.pack('<I', AUTH_ATTRIBUTES) + time + contents
    source = output / (label + '.payload')
    signature = output / (label + '.p7')
    source.write_bytes(payload)
    run([openssl, 'cms', '-sign', '-binary', '-noattr', '-nosmimecap', '-md', 'sha256',
         '-signer', output / (signer + '.pem'), '-inkey', output / (signer + '.key'),
         '-in', source, '-outform', 'DER', '-out', signature])
    signed = signature.read_bytes()
    # WIN_CERTIFICATE_UEFI_GUID length includes its24byte header and PKCS7 bytes,
    # but excludes EFI_TIME and the actual signature-list variable contents.
    auth = time + struct.pack('<IHH', 24 + len(signed), WIN_CERT_REVISION, WIN_CERT_EFI_GUID) + PKCS7.bytes_le + signed + contents
    (output / (label + '.auth')).write_bytes(struct.pack('<I', AUTH_ATTRIBUTES) + auth)  # efivarfs prefixes attributes
    source.unlink()
    signature.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('stub', 'kernel', 'initrd', 'osslsigncode', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--openssl', default='openssl')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output exists; choose a fresh private fixture directory')
    previous_mask = os.umask(0o077)
    try:
        args.output.mkdir(parents=True, mode=0o700)
        output = args.output.resolve()
        # Distinct policy keys let negative tests use a valid signature from an
        # unauthorized signer, instead of only feeding a broken ASN.1 packet.
        for role in ('pk', 'kek', 'db', 'revoked'):
            run([args.openssl, 'req', '-new', '-x509', '-newkey', 'rsa:2048', '-sha256', '-nodes', '-days', '3650',
                 '-subj', f'/CN=Skopjemu acceptance {role}/', '-keyout', output / (role + '.key'), '-out', output / (role + '.pem')])
            run([args.openssl, 'x509', '-in', output / (role + '.pem'), '-outform', 'DER', '-out', output / (role + '.der')])
        now = datetime.now(timezone.utc).replace(microsecond=0)
        lists = {name: signature_lists([(output / (name + '.der')).read_bytes()]) for name in ('pk', 'kek', 'db', 'revoked')}
        database = lists['db'] + lists['revoked']  # revoked signer is trusted in db but denied by dbx
        for name, guid, contents, signer, label in [
            ('db', IMAGE_SECURITY, database, 'kek', 'db'),
            ('dbx', IMAGE_SECURITY, lists['revoked'], 'kek', 'dbx'),
            ('KEK', GLOBAL, lists['kek'], 'pk', 'kek'),
            ('PK', GLOBAL, lists['pk'], 'pk', 'pk'),
        ]:
            authenticate(args.openssl, output, name, guid, contents, signer, now, label)
        authenticate(args.openssl, output, 'db', IMAGE_SECURITY, database, 'kek', now + timedelta(seconds=1), 'db-update')
        authenticate(args.openssl, output, 'db', IMAGE_SECURITY, database, 'revoked', now + timedelta(seconds=2), 'db-unauthorized')
        uki = unified_kernel(args.stub.read_bytes(), args.kernel.read_bytes(), args.initrd.read_bytes())
        (output / 'unsigned.efi').write_bytes(uki)
        for role, name in [('db', 'trusted'), ('revoked', 'revoked')]:
            run([args.osslsigncode.resolve(), 'sign', '-certs', output / (role + '.pem'), '-key', output / (role + '.key'),
                 '-h', 'sha256', '-in', output / 'unsigned.efi', '-out', output / (name + '.efi')])
        tampered = bytearray((output / 'trusted.efi').read_bytes())
        pe, = struct.unpack_from('<I', tampered, 60)
        optional_bytes, = struct.unpack_from('<H', tampered, pe + 20)
        section_table = pe + 24 + optional_bytes
        raw, = struct.unpack_from('<I', tampered, section_table + 20)
        tampered[raw] ^= 1  # a hashed section byte; certificate table remains structurally valid
        (output / 'tampered.efi').write_bytes(tampered)
        for name in ('unsigned', 'trusted', 'revoked', 'tampered'):
            (output / (name + '.raw')).write_bytes(disk_image((output / (name + '.efi')).read_bytes()))
        manifest = {'purpose': 'isolated Secure Boot acceptance; private keys are not production defaults',
                    'timestamp_utc': now.isoformat(),
                    'inputs': {name: {'path': str(getattr(args, name).resolve()), 'sha256': hashlib.sha256(getattr(args, name).read_bytes()).hexdigest()} for name in ('stub', 'kernel', 'initrd')},
                    'public_certificates': {role: hashlib.sha256((output / (role + '.der')).read_bytes()).hexdigest() for role in ('pk', 'kek', 'db', 'revoked')},
                    'disks': {name: hashlib.sha256((output / (name + '.raw')).read_bytes()).hexdigest() for name in ('unsigned', 'trusted', 'revoked', 'tampered')}}
        (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        print(f'Private acceptance fixture ready: {output}')
    finally:
        os.umask(previous_mask)


if __name__ == '__main__':
    main()
