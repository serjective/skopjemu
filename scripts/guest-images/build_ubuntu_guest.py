#!/usr/bin/env python3
"""Prepare a private Ubuntu cloud-image VM and a NoCloud configuration CD.

qemu-img is used only as an offline disk converter. Skopjemu runs the guest.
The caller supplies the downloaded image and its published SHA-256 identity.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import uuid
from build_debian_install import DISK_BYTES, GIB, READY_SCRIPT, READY_SERVICE


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('image', 'qemu-img', 'variables-template', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error('output exists; choose a fresh private VM directory')
    if shutil.disk_usage(args.output.parent).free < 8 * GIB:
        parser.error('allow at least 8 GiB free for conversion and guest writes')
    with args.image.open('rb') as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    if digest != args.sha256:
        parser.error('input image does not match the supplied SHA-256')
    converter = str(args.qemu_img.resolve())
    info = json.loads(subprocess.check_output([converter, 'info', '--output=json', str(args.image.resolve())]))
    if info['format'] != 'qcow2' or info['virtual-size'] > DISK_BYTES or 'backing-filename' in info:
        parser.error('expected a self-contained qcow2 disk no larger than 16 GiB')
    mask = os.umask(0o077)
    try:
        args.output.mkdir(mode=0o700)
        output = args.output.resolve()
        identity = output / 'id_ed25519'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'skopjemu-distribution-acceptance', '-f', str(identity)], check=True)
        public = identity.with_suffix('.pub').read_text().strip()
        seed = output / 'seed'
        seed.mkdir()
        # JSON is a YAML subset accepted by cloud-init. Avoid hand-quoting a key
        # or executable script into YAML's indentation/escape syntax.
        config = {
            'users': [{'name': 'skopje', 'groups': ['sudo'], 'shell': '/bin/bash',
                       'lock_passwd': True, 'sudo': ['ALL=(ALL) NOPASSWD:ALL'], 'ssh_authorized_keys': [public]}],
            'ssh_pwauth': False, 'disable_root': True,
            'write_files': [
                {'path': '/usr/local/sbin/skopjemu-report', 'permissions': '0755', 'content': READY_SCRIPT.decode()},
                {'path': '/etc/systemd/system/skopjemu-report.service', 'permissions': '0644', 'content': READY_SERVICE.decode()},
            ],
            'runcmd': [['systemctl', 'enable', '--now', 'skopjemu-report.service']],
        }
        (seed / 'user-data').write_text('#cloud-config\n' + json.dumps(config, indent=2) + '\n')
        (seed / 'meta-data').write_text(json.dumps({'instance-id': 'skopjemu-' + str(uuid.uuid4()), 'local-hostname': 'skopjemu-ubuntu'}) + '\n')
        network = {'version': 2, 'ethernets': {'virtio': {
            'match': {'macaddress': '02:53:4b:00:00:01'}, 'dhcp4': True, 'dhcp6': False}}}
        (seed / 'network-config').write_text(json.dumps(network) + '\n')
        subprocess.run(['hdiutil', 'makehybrid', '-iso', '-joliet', '-default-volume-name', 'cidata',
                        '-o', str(output / 'seed.iso'), str(seed)], check=True, stdout=subprocess.DEVNULL)
        disk = output / 'system.raw'
        subprocess.run([converter, 'convert', '-f', 'qcow2', '-O', 'raw', str(args.image.resolve()), str(disk)], check=True)
        subprocess.run([converter, 'resize', '-f', 'raw', str(disk), str(DISK_BYTES)], check=True, stdout=subprocess.DEVNULL)
        shutil.copyfile(args.variables_template, output / 'vars.fd')
        manifest = {'purpose': 'private Ubuntu cloud-image boot and key-only SSH acceptance',
                    'image': {'path': str(args.image.resolve()), 'sha256': digest}, 'disk_bytes': DISK_BYTES,
                    'variables_template': {'path': str(args.variables_template.resolve()),
                                           'sha256': hashlib.sha256(args.variables_template.read_bytes()).hexdigest()},
                    'converter': subprocess.check_output([converter, '--version'], text=True).strip()}
        (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        print(f'Private Ubuntu VM prepared: {output}')
    finally:
        os.umask(mask)


if __name__ == '__main__':
    main()
