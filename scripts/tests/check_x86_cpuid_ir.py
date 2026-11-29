#!/usr/bin/env python3
"""Check CPUID's native IR reservation with an isolated private-package extension."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
RECORD = struct.Struct('<4Q')  # Initial flags, instruction nodes, reservation, capacity.
EXPECTED_CASES = 12  # Two code modes * absent/disabled/enabled OSXSAVE controls * two prefix lengths.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--modules', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    binary = output/'probe'
    with tempfile.TemporaryDirectory(prefix='package-', dir=output) as temporary:
        package_root = Path(temporary)
        # The copy shadows only cpu.x86.jit. Its cpu/x86 directory holds no files,
        # so module search passes over it and still loads cpu.x86 from src/.
        package = package_root/'cpu'/'x86'/'jit'
        shutil.copytree(ROOT/'src/cpu/x86/jit', package)
        shutil.copyfile(ROOT/'tests/repros/x86_cpuid_ir/probe.yugo', package/'cpuid_ir_probe.yugo')
        command = [str(args.compiler.resolve()), '--borrow-check=on', '--validation-cache=off', '-O0',
                   '-I', str(package_root), '-I', str(ROOT/'src'), '-I', str(args.modules.resolve()),
                   '-o', str(binary), str(ROOT/'tests/repros/x86_cpuid_ir/main.yugo')]
        with (output/'build.log').open('wb') as log:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
    data = subprocess.check_output([str(binary)])
    (output/'counts.bin').write_bytes(data)
    assert len(data) == EXPECTED_CASES*RECORD.size, len(data)
    rows = list(RECORD.iter_unpack(data))
    for initial, nodes, reserved, capacity in rows:
        assert 0 < nodes <= reserved and initial+reserved <= capacity, (initial, nodes, reserved, capacity)
    summary = dict(cases=len(rows), maximum_instruction_nodes=max(row[1] for row in rows),
                   compiler_sha256=hashlib.sha256(args.compiler.read_bytes()).hexdigest())
    (output/'summary.json').write_text(json.dumps(summary, indent=2)+'\n')
    print(json.dumps(summary))


if __name__ == '__main__':
    main()
