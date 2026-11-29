#!/usr/bin/env python3
"""Compile-only INS decoder budget reproduction; generated code has no INS semantics and must not execute."""
from pathlib import Path
import subprocess
import sys

# OUTS decoder whose size triggers the budget failure when INS labels are added.
BASELINE = 'eb38a44eda36fe13782f9ea2dc80ea05e0b26e8e'
output = Path(sys.argv[1]).resolve()
assert output.is_relative_to(Path('build').resolve()), 'Reproduction output must be under build/'
package = output/'x86'
package.mkdir(parents=True, exist_ok=True)
paths = subprocess.check_output(['git', 'ls-tree', '-r', '--name-only', BASELINE, '--', 'src/x86'], text=True).splitlines()
for source in paths:
    target = output/Path(source).relative_to('src')
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(subprocess.check_output(['git', 'show', f'{BASELINE}:{source}']))
decoder = package/'decode.yugo'
source = decoder.read_text()
old = 'case 0x6e, 0x6f: return decode_port_string(&decoder,opcode: opcode)'
assert source.count(old) == 1
# 6C/6D are INSB/INSW/INSD. Only case labels are relevant to this compile
# failure; the existing helper has output semantics, deliberately left intact.
decoder.write_text(source.replace(old, 'case 0x6c, 0x6d, 0x6e, 0x6f: return decode_port_string(&decoder,opcode: opcode)'))
(output/'root.yugo').write_text('''import x86
func main() {
    let bytes: [u8;1] = [0x6c] // Compile-only INSB decode; do not execute this probe.
    let _ = x86.decode(bytes[0..<1],mode: .long64)
}
''')
