#!/usr/bin/env python3
"""Shared configuration parsing on production Arm and PC entry points."""
import argparse
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arm', required=True)
    parser.add_argument('--pc', required=True)
    args = parser.parse_args()
    for binary in (args.arm, args.pc):
        for flags in (['--share', 'files=.'], ['--share-rw', 'out=a=b', '--share-uid', '4294967294'],
                      ['--share-profile', '--share', 'files=.'],
                      ['--share', 'a=.', '--share', 'b=.', '--share', 'c=.', '--share', 'd=.']):
            result = subprocess.run([binary, '--help', *flags], capture_output=True, timeout=10)
            assert result.returncode == 0, result.stderr
            assert b'--share' in result.stdout
        for flags in (['--share', '=missing'], ['--share', 'missing='],
                      ['--share', 'a=.', '--share-rw', 'a=.'], ['--share-uid', '-1'],
                      ['--share-gid', '4294967295'], ['--share', 'a' * 37 + '=.'],
                      sum((['--share', f'{i}=.'] for i in range(5)), [])):
            result = subprocess.run([binary, '--help', *flags], capture_output=True, timeout=10)
            assert result.returncode != 0, flags
    for flags in (['--machine', 'virt-aarch64-v1'],
                  ['--machine', 'virt-aarch64-v2', '--resume', 'absent']):
        result = subprocess.run([args.arm, '--kernel', 'absent', '--share', 'files=.', *flags],
                                capture_output=True, timeout=10)
        assert result.returncode != 0 and b'shared folders' in result.stderr, result.stderr
    print('virtio-fs Arm/PC CLI validation passed')


if __name__ == '__main__':
    main()
