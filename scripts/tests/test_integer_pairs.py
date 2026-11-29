#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import subprocess

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from generate_integer_pairs_guest import RECORD_BYTES, expected, instruction

ROOT = Path(__file__).resolve().parents[2]


def check(data, cases, context):
    assert len(data) == len(cases) * RECORD_BYTES, (context, len(data), len(cases) * RECORD_BYTES)
    for index, case in enumerate(cases):
        actual = data[index * RECORD_BYTES:(index + 1) * RECORD_BYTES]
        wanted = expected(case)
        if actual != wanted:
            offset = next(i for i, (a, b) in enumerate(zip(actual, wanted)) if a != b)
            raise AssertionError((context, index, instruction(case), 'byte', offset,
                                  'actual', actual[offset], 'expected', wanted[offset]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--user-binary', type=Path, required=True)
    args = parser.parse_args()
    guests = ROOT / 'build/guests'
    fixtures = sorted(guests.glob('integer_pairs_*.elf'))
    assert fixtures, 'rebuild guests before integer-pair acceptance'
    count = 0
    for image in fixtures:
        cases = json.loads(image.with_suffix('.json').read_text())
        hardware = None
        for backend in ('hvf', 'interp', 'jit'):
            command = [str(args.binary.resolve()), '--backend', backend, '--image', str(image), '--timeout-ms', '15000']
            if backend == 'jit':
                command += ['--jit-fallback', 'error']
            result = subprocess.run(command, input=b'', capture_output=True, timeout=20)
            context = (image.name, backend)
            assert result.returncode == 0 and not result.stderr, (context, result.returncode, result.stderr)
            check(result.stdout, cases, context)
            if hardware is None:
                hardware = result.stdout
            else:
                assert result.stdout == hardware, context
        count += len(cases)
        user_image = image.with_name(image.name.replace('integer_pairs_', 'user_pair_extensions_'))
        for comparison in ('--compare', '--compare-blocks'):
            result = subprocess.run([str(args.user_binary.resolve()), '--image', str(user_image), comparison,
                                     '--jit-fallback', 'error', '--jit-stats'],
                                    input=b'', capture_output=True, timeout=20)
            assert result.returncode == 0, (user_image.name, comparison, result.stderr)
            report = json.loads(result.stderr)
            assert report['status'] == 'exit' and report['fallback'] == 0, report
            if comparison == '--compare-blocks':
                assert report['native_memory'] > 0 and report['linked_blocks'] > 0, report
            check(result.stdout, cases, (user_image.name, comparison))
    print(f'{count} integer-pair cases match independent bytes and HVF in interpreter/strict JIT; both user comparison modes pass')


if __name__ == '__main__':
    main()
