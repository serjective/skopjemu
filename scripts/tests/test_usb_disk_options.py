#!/usr/bin/env python3
import argparse
import subprocess

parser = argparse.ArgumentParser()
parser.add_argument('--binary', required=True)
args = parser.parse_args()
base = ['--machine', 'virt-aarch64-v2', '--image', '/nonexistent/skopjemu-usb-disk-guest']


def run(options):
    return subprocess.run([args.binary, *options], capture_output=True, timeout=10)


for flags in (
    ['--cdrom-empty', '--cdrom-empty'],
    ['--cdrom-empty', '--cdrom', 'disc.iso'], ['--cdrom', 'disc.iso', '--cdrom-empty'],
    ['--machine', 'virt-aarch64-v1', '--cdrom-empty'],
    ['--usb-disk'], ['--usb-disk', 'a.raw', '--usb-disk', 'b.raw'],
    ['--usb-disk-writable'], ['--usb-disk-ephemeral'],
    ['--usb-disk', 'a.raw', '--usb-disk-writable', '--usb-disk-ephemeral'],
    ['--machine', 'virt-aarch64-v1', '--usb-disk', 'a.raw'],
):
    result = run(base + flags)
    assert result.returncode == 2 and result.stderr, result
for flags in ([], ['--usb-disk-writable'], ['--usb-disk-ephemeral']):
    # Valid option combinations reach the deliberately absent boot image.
    result = run(base + ['--usb-disk', 'usb.raw', '--disk', 'system.raw',
                         '--disk-writable', '--cdrom', 'disc.iso'] + flags)
    assert result.returncode == 1 and result.stderr, result
result = run(base + ['--cdrom-empty'])
assert result.returncode == 1, result  # valid empty drive reaches missing guest image
print('USB disk and optical CLI: explicit write policies, duplicate/conflicting options, v2 requirement, independent system disk and DVD')
