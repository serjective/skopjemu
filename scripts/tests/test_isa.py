#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import struct
import subprocess

ROOT = Path(__file__).resolve().parents[2]
p = argparse.ArgumentParser()
p.add_argument('--binary', type=Path, required=True)
args = p.parse_args()
cases = json.loads((ROOT / 'build/guests/isa-cases.json').read_text())
RECORD_BYTES = 2 * 8  # result register and NZCV, both little-endian u64
outputs = {}
for backend in ('hvf', 'interp', 'jit'):
    result = subprocess.run([str(args.binary.resolve()), '--backend', backend,
        '--image', str(ROOT / 'build/guests/isa.elf'), '--timeout-ms', '15000'],
        input=b'', capture_output=True, timeout=20)
    index = len(result.stdout) // RECORD_BYTES
    assert result.returncode == 0 and not result.stderr, (backend, index, cases[min(index, len(cases)-1)], result.stderr)
    assert len(result.stdout) == len(cases) * RECORD_BYTES, (backend, len(result.stdout), len(cases)*RECORD_BYTES)
    outputs[backend] = list(struct.iter_unpack('<QQ', result.stdout))
for index, case in enumerate(cases):
    for backend in ('interp', 'jit'):
        assert outputs[backend][index] == outputs['hvf'][index], (backend, index, case, outputs[backend][index], outputs['hvf'][index])
summary = {'cases': len(cases), 'matched': True, 'seed': 67}
(ROOT / 'build' / (args.binary.parent.name+'-isa.json')).write_text(json.dumps(summary, indent=2)+'\n')
print(f"{len(cases)} scalar result/NZCV comparisons against HVF passed")
