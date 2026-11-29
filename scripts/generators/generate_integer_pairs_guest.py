#!/usr/bin/env python3
import json
from pathlib import Path
import struct

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'
BASE_OFFSET = 512  # leaves room for the most negative X-pair imm7 (-64 * 8)
SCRATCH_BYTES = 1280  # includes the largest positive displacement and both elements
SENTINEL = 0x5a  # detects writes outside either element, including W-store widening
MASK64 = (1 << 64) - 1
RECORD_BYTES = 5 * 8 + SCRATCH_BYTES  # X0, X7, base, SP, NZCV, then complete scratch
CASES_PER_GUEST = 24  # each UART result stays below the 64-KiB session queue


def cases():
    forms = []
    for mnemonic, width in (('ldpsw', 4), ('ldnp', 4), ('stnp', 4), ('ldnp', 8), ('stnp', 8)):
        prefix = 'x' if mnemonic == 'ldpsw' or width == 8 else 'w'
        modes = ('offset', 'pre', 'post') if mnemonic == 'ldpsw' else ('offset',)
        for base in ('x1', 'sp'):
            for mode in modes:
                # Signed imm7 endpoints and adjacent/zero element offsets.
                for units in (-64, -1, 0, 1, 63):
                    forms.append(dict(mnemonic=mnemonic, width=width, base=base, mode=mode,
                                      units=units, registers=[prefix + '0', prefix + '7']))
        # Either zero operand; duplicate store sources; legal destination/base
        # overlaps only without writeback. Unpredictable loads are excluded.
        registers = [[prefix + 'zr', prefix + '7'], [prefix + '0', prefix + 'zr']]
        registers += [[prefix + '0', prefix + '0']] if mnemonic == 'stnp' else [
            [prefix + '1', prefix + '7'], [prefix + '7', prefix + '1']]
        for operands in registers:
            forms.append(dict(mnemonic=mnemonic, width=width, base='x1', mode='offset',
                              units=0, registers=operands))
    # Boundary words in both positions; high source bits expose W truncation.
    samples = [(0x80000042, 0x7fffffed), (0, 0xffffffff),
               (0xffffffff, 0x80000000), (0x7fffffff, 1)]
    result = []
    for form in forms:
        for index, (low, high) in enumerate(samples):
            # NZCV occupies bits [31:28]; 0000/0101/1010/1111 exercise preservation.
            result.append(dict(form, first=low, second=high, nzcv=(index * 5) << 28))
    return result


def instruction(case):
    offset = case['units'] * case['width']
    address = f"[{case['base']}, #{offset}]"
    if case['mode'] == 'pre':
        address += '!'
    elif case['mode'] == 'post':
        address = f"[{case['base']}], #{offset}"
    return f"{case['mnemonic']} {', '.join(case['registers'])}, {address}"


def load_overwrites_base(case):
    return case['mnemonic'].startswith('ld') and any(reg[1:] == '1' for reg in case['registers'])


def expected(case):
    width = case['width']
    displacement = case['units'] * width
    target = BASE_OFFSET + (0 if case['mode'] == 'post' else displacement)
    memory = bytearray([SENTINEL] * SCRATCH_BYTES)
    operands = [case['first'], case['second']]
    # X transfers include nonzero upper words; LDPSW must ignore these and
    # extend each 32-bit sign independently, while W loads clear upper bits.
    if width == 8:
        operands = [operands[0] | (0x12345678 << 32), operands[1] | (0xfedcba98 << 32)]
    for lane, value in enumerate(operands):
        start = target + lane * width
        memory[start:start + width] = value.to_bytes(width, 'little')
    registers = {'0': 0xfedcba9880000042, '7': 0x12345678ffffffff}
    base = BASE_OFFSET
    stack = BASE_OFFSET
    for lane, reg in enumerate(case['registers']):
        number = reg[1:]
        if case['mnemonic'].startswith('ld'):
            value = operands[lane]
            if case['mnemonic'] == 'ldpsw' and value & (1 << 31):
                value |= MASK64 ^ ((1 << 32) - 1)
            if number != 'zr':
                registers[number] = value
        else:
            value = 0 if number == 'zr' else registers[number]
            start = target + lane * width
            memory[start:start + width] = (value & ((1 << (width * 8)) - 1)).to_bytes(width, 'little')
    if case['mode'] != 'offset':
        if case['base'] == 'sp':
            stack += displacement
        else:
            base += displacement
    if load_overwrites_base(case):
        base = registers['1']  # this field is the loaded integer, not an address
    return struct.pack('<5Q', registers['0'], registers['7'], base, stack, case['nzcv']) + memory


def source(selected, *, user):
    lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:']
    if user:
        lines += ['adrp x16, output', 'add x16, x16, :lo12:output']
    else:
        lines += ['uart_init']

    def constant(reg, value):
        lines.append(f'movz {reg}, #{value & 0xffff}')
        for shift in (16, 32, 48):
            lines.append(f'movk {reg}, #{(value >> shift) & 0xffff}, lsl #{shift}')

    for index, case in enumerate(selected):
        lines += ['adrp x6, scratch', 'add x6, x6, :lo12:scratch', 'mov x11, x6',
                  f'mov x12, #{SCRATCH_BYTES // 8}']
        constant('x9', int.from_bytes(bytes([SENTINEL]) * 8, 'little'))
        lines += [f'fill_{index}:', 'str x9, [x11], #8', 'subs x12, x12, #1', f'b.ne fill_{index}']
        target = BASE_OFFSET + (0 if case['mode'] == 'post' else case['units'] * case['width'])
        for lane, key in enumerate(('first', 'second')):
            value = case[key]
            if case['width'] == 8:
                value |= (0x12345678 if lane == 0 else 0xfedcba98) << 32
            constant('x9', value)
            reg = 'x9' if case['width'] == 8 else 'w9'
            lines.append(f'str {reg}, [x6, #{target + lane * case["width"]}]')
        lines += [f'add x1, x6, #{BASE_OFFSET}', 'mov sp, x1']
        constant('x0', 0xfedcba9880000042)
        constant('x7', 0x12345678ffffffff)
        constant('x4', case['nzcv'])
        lines += ['ldr w9, [x1]', 'msr NZCV, x4', f'case_{index}:', instruction(case), 'mrs x4, NZCV',
                  'mov x5, x1' if load_overwrites_base(case) else 'sub x5, x1, x6', 'bl record']
    if user:
        lines += ['adrp x0, output', 'add x0, x0, :lo12:output', 'sub x1, x16, x0',
                  'mov x8, #1', 'svc #0', 'mov x0, #0', 'mov x8, #0', 'svc #0']
    else:
        lines += ['off']
    lines += ['record:', 'mov x15, x30']
    for reg in ('x0', 'x7', 'x5'):
        lines += [f'mov x9, {reg}', 'bl record_word']
    lines += ['mov x9, sp', 'sub x9, x9, x6', 'bl record_word', 'mov x9, x4', 'bl record_word',
              'mov x11, x6', f'mov x12, #{SCRATCH_BYTES // 8}', 'dump:', 'ldr x9, [x11], #8',
              'bl record_word', 'subs x12, x12, #1', 'b.ne dump', 'ret x15', 'record_word:']
    if user:
        lines += ['str x9, [x16], #8']
    else:
        for _ in range(8):
            lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
    lines += ['ret', '.bss', '.balign 4096', f'scratch: .skip {SCRATCH_BYTES}']
    if user:
        lines += ['.balign 4096', f'output: .skip {len(selected) * RECORD_BYTES}']
    return '\n'.join(lines) + '\n'


def generate():
    OUT.mkdir(parents=True, exist_ok=True)
    matrix = cases()
    assert CASES_PER_GUEST * RECORD_BYTES < 65536
    assert len(matrix) * RECORD_BYTES < 1024 * 1024  # user ABI output limit
    paths = []
    for start in range(0, len(matrix), CASES_PER_GUEST):
        selected = matrix[start:start + CASES_PER_GUEST]
        # Small user images keep full-memory block comparisons bounded too;
        # their output buffers need not retain the complete matrix at once.
        for user in (False, True):
            prefix = 'user_pair_extensions' if user else 'integer_pairs'
            path = OUT / f'{prefix}_{start // CASES_PER_GUEST:02}.S'
            path.write_text(source(selected, user=user))
            path.with_suffix('.json').write_text(json.dumps(selected, indent=2) + '\n')
            paths.append(path)
    return paths


if __name__ == '__main__':
    for path in generate():
        print(path)
