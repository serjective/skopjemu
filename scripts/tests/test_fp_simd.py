#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import struct
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--group', choices=('all', 'baseline', 'neon', 'routing', 'shifts'), default='all',
                        help='split the growing hardware matrix into bounded serial CTest groups')
    args = parser.parse_args()
    guests = ROOT / 'build/guests'
    fixtures = [(guests / 'fp.elf', guests / 'fp-cases.json', '<QQQQQ')]
    comparisons = sorted(guests.glob('scalar_compare_*.elf'))
    assert comparisons, 'rebuild guests before scalar FP comparison acceptance'
    # Unchanged V1 low/high, unchanged V2 low, cumulative FPSR, and final NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<QQQQQ') for path in comparisons]
    fused = sorted(guests.glob('scalar_fused_*.elf'))
    assert fused, 'rebuild guests before fused FP acceptance'
    # V0/V1/V2/V3/V31 low/high halves, cumulative FPSR, and unchanged NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<12Q') for path in fused]
    rounding = sorted(guests.glob('scalar_round_*.elf'))
    assert rounding, 'rebuild guests before integral rounding acceptance'
    # Destination and source low/high halves, cumulative FPSR, unchanged NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<6Q') for path in rounding]
    conversions = sorted(guests.glob('scalar_integer_*.elf'))
    assert conversions, 'rebuild guests before GP/FP conversion acceptance'
    # Direction-specific result/source pieces, unchanged SP, FPSR and NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<6Q') for path in conversions]
    precision = sorted(guests.glob('scalar_precision_*.elf'))
    assert precision, 'rebuild guests before H/S/D precision conversion acceptance'
    # Destination and source low/high halves, cumulative FPSR, unchanged NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<6Q') for path in precision]
    neon = sorted(guests.glob('neon_block_*.elf'))
    assert neon, 'rebuild guests before mixed NEON block acceptance'
    # Destination, V1/V2/V3/V31, dependent V30, then cumulative FPSR and NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<14Q') for path in neon]
    routing = sorted(guests.glob('neon_route_*.elf'))
    assert routing, 'rebuild guests before NEON lane-routing acceptance'
    # V0/V1/V2/V31, X0/X1/X2/SP, FPSR/NZCV, then dependent V30.
    fixtures += [(path, path.with_suffix('.json'), '<16Q') for path in routing]
    tables = sorted(guests.glob('neon_table_*.elf'))
    assert tables, 'rebuild guests before NEON table-lookup acceptance'
    # Ten table/index/destination registers, dependent V27, FPSR and NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<24Q') for path in tables]
    shifts = sorted(guests.glob('neon_shift_*.elf'))
    assert shifts, 'rebuild guests before NEON shift acceptance'
    # V0/V1/V2/V31, dependent V30, cumulative FPSR and unchanged NZCV.
    fixtures += [(path, path.with_suffix('.json'), '<12Q') for path in shifts]
    fixtures += [(path, path.with_suffix('.json'), '<QQQQ') for path in sorted(guests.glob('simd_*.elf'))]
    # X1 writeback, V31/V0..V3, and all 256 bytes of the scratch buffer.
    fixtures += [(path, path.with_suffix('.json'), '<43Q') for path in sorted(guests.glob('vector_memory_*.elf'))]
    if args.group == 'shifts':
        fixtures = [fixture for fixture in fixtures if fixture[0].stem.startswith('neon_shift_')]
    elif args.group == 'routing':
        fixtures = [fixture for fixture in fixtures if fixture[0].stem.startswith(('neon_route_', 'neon_table_'))]
    elif args.group == 'neon':
        fixtures = [fixture for fixture in fixtures if fixture[0].stem.startswith('neon_block_')]
    elif args.group != 'all':
        fixtures = [fixture for fixture in fixtures if not fixture[0].stem.startswith('neon_')]
    assert len(fixtures) > 1, 'rebuild guests before FP/SIMD acceptance'
    count = 0
    for image, manifest, record in fixtures:
        cases = json.loads(manifest.read_text())
        outputs = {}
        for backend in ('hvf', 'interp', 'jit'):
            command = [str(args.binary.resolve()), '--backend', backend, '--image', str(image), '--timeout-ms', '30000']
            if backend == 'jit':
                command += ['--jit-fallback', 'error']
            result = subprocess.run(command, input=b'', capture_output=True, timeout=40)
            index = len(result.stdout) // struct.calcsize(record)
            assert result.returncode == 0 and not result.stderr, (image.name, backend, index, cases[min(index, len(cases)-1)], result.stderr)
            assert len(result.stdout) == len(cases) * struct.calcsize(record), (image.name, backend, len(result.stdout))
            outputs[backend] = list(struct.iter_unpack(record, result.stdout))
            for index, actual in enumerate(outputs[backend]):
                # Scalar comparison/rounding/conversion fixtures have independent integer
                # models: HVF is checked against them, not assumed infallible.
                if 'expected' in cases[index]:
                    expected = tuple(cases[index]['expected'])
                    assert actual == expected, (image.name, backend, index, cases[index], tuple(map(hex, actual)), tuple(map(hex, expected)))
        for backend in ('interp', 'jit'):
            for index, (actual, expected) in enumerate(zip(outputs[backend], outputs['hvf'])):
                assert actual == expected, (image.name, backend, index, cases[index], tuple(map(hex, actual)), tuple(map(hex, expected)))
        count += len(cases)
    print(f'{count} FP/SIMD cases match HVF for interpreter and strict JIT')


if __name__ == '__main__':
    main()
