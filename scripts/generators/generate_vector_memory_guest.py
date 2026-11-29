#!/usr/bin/env python3
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'


def forms():
    result = []
    for reg, width in (('b', 1), ('h', 2), ('s', 4), ('d', 8), ('q', 16)):
        for op in ('ldr', 'str'):
            # With stage 1 disabled, data accesses use Device attributes and
            # retain element alignment even when SCTLR_EL1.A is clear.
            for address in ('[x1]', f'[x1, #{width*2}]', '[x1], #16', f'[x1, #-{width}]!',
                            '[x1, x2]', '[x1, w2, sxtw]', '[x1, x2, lsl #0]'):
                result.append(f'{op} {reg}0, {address}')
            result.append(f'{"ldur" if op == "ldr" else "stur"} {reg}0, [x1, #-{width}]')
        if width >= 4:
            result.append(f'ldr {reg}0, literal')
            for op in ('ldp', 'stp', 'ldnp', 'stnp'):
                for address in (('[x1]', f'[x1, #-{width}]') if 'np' in op else ('[x1]', '[x1], #32', f'[x1, #-{width}]!')):
                    result.append(f'{op} {reg}0, {reg}31, {address}')
    for arrangement in ('8b', '16b', '4h', '8h', '2s', '4s', '1d', '2d'):
        register_bytes = int(arrangement[:-1]) * {'b': 1, 'h': 2, 's': 4, 'd': 8}[arrangement[-1]]
        for count in range(1, 5):
            registers = ', '.join(f'v{(31+i)%32}.{arrangement}' for i in range(count))
            for op in ('ld1', 'st1'):
                for post in ('', f', #{count*register_bytes}', ', x2'):
                    result.append(f'{op} {{{registers}}}, [x1]{post}')
            if count > 1 and arrangement != '1d':
                for op in ('ld', 'st'):
                    result.append(f'{op}{count} {{{registers}}}, [x1], #{count*register_bytes}')
        for count in range(1, 5):
            registers = ', '.join(f'v{(31+i)%32}.{arrangement}' for i in range(count))
            element_bytes = {'b': 1, 'h': 2, 's': 4, 'd': 8}[arrangement[-1]]
            result.append(f'ld{count}r {{{registers}}}, [x1], #{count*element_bytes}')
    for lane_type, width in (('b', 1), ('h', 2), ('s', 4), ('d', 8)):
        for count in range(1, 5):
            registers = ', '.join(f'v{(31+i)%32}.{lane_type}' for i in range(count))
            for lane in (0, 16 // width - 1):
                for op in ('ld', 'st'):
                    for post in ('', f', #{count*width}', ', x2'):
                        result.append(f'{op}{count} {{{registers}}}[{lane}], [x1]{post}')
    return result


def generate():
    OUT.mkdir(parents=True, exist_ok=True)
    instructions = forms()
    paths = []
    for batch in range((len(instructions) + 99) // 100):
        selected = instructions[batch*100:(batch+1)*100]
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:', 'uart_init',
                 'mov x17, #0x300000', 'msr cpacr_el1, x17', 'isb']

        def constant(reg, value):
            lines.append(f'movz {reg}, #{value & 65535}')
            for shift in (16, 32, 48):
                lines.append(f'movk {reg}, #{(value >> shift) & 65535}, lsl #{shift}')

        for form in selected:
            lines += ['adrp x6, scratch', 'add x6, x6, :lo12:scratch']
            for offset in range(0, 256, 8):
                # Every byte differs, exposing interleaving and byte order.
                constant('x3', int.from_bytes(bytes(range(offset, offset+8)), 'little'))
                lines.append(f'str x3, [x6, #{offset}]')
            for index, reg in enumerate((31, 0, 1, 2, 3, 4)):
                constant('x3', 0xfedcba9876543210 ^ (index * 0x0101010101010101))
                constant('x4', 0x0123456789abcdef ^ (index * 0x0101010101010101))
                lines += [f'fmov d{reg}, x3', f'fmov v{reg}.d[1], x4']
            lines += ['add x1, x6, #64', 'mov x2, #16', form, 'bl record']
        # record uses BL, so preserve its incoming return address in X15.
        lines += ['off', 'record:', 'mov x15, x30', 'mov x9, x1', 'bl byte_record']
        for reg in (31, 0, 1, 2, 3):
            lines += [f'fmov x9, d{reg}', 'bl byte_record', f'fmov x9, v{reg}.d[1]', 'bl byte_record']
        lines += ['adrp x11, scratch', 'add x11, x11, :lo12:scratch']
        for offset in range(0, 256, 8):
            lines += [f'ldr x9, [x11, #{offset}]', 'bl byte_record']
        lines += ['ret x15', 'byte_record:']
        for _ in range(8):
            lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
        lines += ['ret', '.balign 16', 'literal:', '.quad 0x0706050403020100, 0x0f0e0d0c0b0a0908',
                  '.section .data,"aw"', '.balign 16', 'scratch:', '.skip 256']
        path = OUT / f'vector_memory_{batch:02}.S'
        path.write_text('\n'.join(lines) + '\n')
        path.with_suffix('.json').write_text(json.dumps(selected) + '\n')
        paths.append(path)
    return paths


if __name__ == '__main__':
    for path in generate():
        print(path)
