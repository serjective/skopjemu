#!/usr/bin/env python3
"""Measure packed-string IR growth through an isolated private-package test extension."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
RECORD = struct.Struct('<5Q')  # Metadata, initial flag nodes, instruction nodes, reservation, IR capacity.
EXPECTED_CASES = 12288  # Three mode/REX.W combinations * 2^4 choices * all 256 immediates.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--modules', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    binary = output / 'probe'
    with tempfile.TemporaryDirectory(prefix='package-', dir=output) as temporary:
        package_root = Path(temporary)
        # The copy shadows only cpu.x86.jit. Its cpu/x86 directory holds no files,
        # so module search passes over it and still loads cpu.x86 from src/.
        package = package_root / 'cpu' / 'x86' / 'jit'
        shutil.copytree(ROOT / 'src/cpu/x86/jit', package)
        shutil.copyfile(ROOT / 'tests/repros/x86_string_ir/probe.yugo', package / 'string_ir_probe.yugo')
        command = [str(args.compiler.resolve()), '--borrow-check=on', '--validation-cache=off', '-O0',
                   '-I', str(package_root), '-I', str(ROOT / 'src'), '-I', str(args.modules.resolve()),
                   '-o', str(binary), str(ROOT / 'tests/repros/x86_string_ir/main.yugo')]
        with (output / 'build.log').open('wb') as log:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
    with (output / 'counts.bin').open('wb') as capture:
        subprocess.run([str(binary)], stdout=capture, check=True)
    data = (output / 'counts.bin').read_bytes()
    if len(data) != EXPECTED_CASES * RECORD.size:
        raise AssertionError(f'incomplete IR measurements: {len(data)} bytes')
    maxima = {}
    granularity_maxima = {}
    for metadata, initial, nodes, reserved, capacity in RECORD.iter_unpack(data):
        if nodes == 0 or nodes > reserved or initial + reserved > capacity:
            raise AssertionError(dict(metadata=metadata, initial=initial, nodes=nodes, reserved=reserved, capacity=capacity))
        length_kind = 'explicit64' if metadata & 2 and metadata & 4 else ('explicit32' if metadata & 2 else 'implicit')
        aggregation = {0: 'equal_any', 4: 'ranges', 8: 'equal_each', 12: 'ordered'}[(metadata >> 8) & 0x0c]
        kind = aggregation + '_' + length_kind
        maxima[kind] = max(maxima.get(kind, 0), nodes)
        granularity = aggregation + ('_words' if metadata & (1 << 8) else '_bytes')
        granularity_maxima[granularity] = max(granularity_maxima.get(granularity, 0), nodes)
    summary = dict(cases=EXPECTED_CASES, maximum_instruction_nodes=maxima,
                   maximum_by_granularity=granularity_maxima,
                   compiler_sha256=hashlib.sha256(args.compiler.read_bytes()).hexdigest())
    (output / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
