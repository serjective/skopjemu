#!/usr/bin/env python3
from pathlib import Path
import shutil
import sys

output = Path(sys.argv[1]).resolve()
assert output.is_relative_to(Path('build').resolve()), 'Reproduction output must be under build/'
# Shadow only the cpu.x86 module; its nested jit/ module still loads from src/.
package = output/'cpu'/'x86'
shutil.copytree('src/cpu/x86', package, dirs_exist_ok=True, ignore=shutil.ignore_patterns('jit'))
p = package/'decode.yugo'
source = p.read_text()
start = source.index('func decode_debug_transfer(')
end = source.index('func decode_opcode(', start)
helper = source[start:end]
body = helper[helper.index('\n')+1:helper.rindex('    return .ok(())')]
body = ''.join('        '+line if line.strip() else line for line in body.splitlines(keepends=True))
body = body.replace('opcode ==', 'second ==')
source = source[:start]+source[end:]
call = '            return decode_debug_transfer(&decoder,bytes,opcode: second)\n'
assert source.count(call) == 1
p.write_text(source.replace(call, body))
(output/'root.yugo').write_text('''import cpu.x86
func main() {
    let bytes: [u8;3] = [0x0f,0x21,0xc0] // MOV RAX,DR0, fixed 64-bit transfer.
    let _ = x86.decode(bytes[0..<3],mode: .long64)
}
''')
