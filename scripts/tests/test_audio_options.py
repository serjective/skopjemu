#!/usr/bin/env python3
"""Audio CLI validation without opening a host output or requiring a guest OS."""
import argparse
from pathlib import Path
import subprocess

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--binary', type=Path, required=True)
args = parser.parse_args()
binary = str(args.binary.resolve())


def run(options):
    return subprocess.run([binary, *options], input=b'', capture_output=True, timeout=10)


base = ['--machine', 'virt-aarch64-v2', '--kernel', '/nonexistent/skopjemu-audio-test-image']
for options in (['--audio'], ['--audio', 'capture'], ['--audio', 'none', '--audio', 'host'],
                ['--audio', 'host', '--backend', 'interp'], ['--audio-compat'],
                ['--audio', 'host', '--audio-compat', 'unknown'],
                ['--audio', 'host', '--audio-compat', 'windows', '--audio-compat', 'standard'],
                ['--audio-compat', 'windows'], ['--audio', 'none', '--audio-compat', 'standard']):
    result = run(base + options)
    assert result.returncode == 2 and result.stderr, result
result = run(['--kernel', '/nonexistent/skopjemu-audio-test-image', '--audio', 'host'])
assert result.returncode == 2 and b'v2' in result.stderr
for boot in (base, ['--machine', 'virt-aarch64-v2', '--firmware', '/nonexistent/audio-code',
                    '--uefi-vars', '/nonexistent/audio-vars']):
    # Passing option validation must reach input loading with implicit HVF.
    for compatibility in ([], ['--audio-compat', 'standard'], ['--audio-compat', 'windows']):
        result = run(boot + ['--audio', 'host'] + compatibility)
        assert result.returncode == 1 and b'--audio host requires' not in result.stderr, result
root = Path(__file__).resolve().parents[2]
result = run(['--backend', 'interp', '--image', str(root / 'build/guests/serial.elf'), '--audio', 'none'])
assert result.returncode == 0 and not result.stderr, result
print('audio CLI: defaults, compatibility, implicit HVF, invalid values, duplicates and profile constraints')
