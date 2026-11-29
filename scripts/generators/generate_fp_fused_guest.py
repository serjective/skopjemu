#!/usr/bin/env python3
import json
from pathlib import Path
import random

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'
CASES_PER_IMAGE = 400  # Twelve u64 results per case fit the 64 KiB serial queue.
SEEDED_STATUS = (1 << 27) | 2  # FPSR.QC | DZC must survive numerical operations.
SEEDED_NZCV = 10 << 28  # N|C: fused instructions must leave integer flags unchanged.
SOURCE_HIGH = 0x0123456789abcdef  # Distinct live high lane; scalar destinations clear it.
DESTINATION_SEED = 0xfedcba9876543210
SINGLE_UPPER = 0xdeadbeef << 32  # S inputs ignore these preserved low-D upper bits.


def triples(width):
    fraction_bits = 23 if width == 32 else 52
    sign = 1 << (width - 1)
    infinity = 0x7f800000 if width == 32 else 0x7ff0000000000000
    one = 0x3f800000 if width == 32 else 0x3ff0000000000000
    two = 0x40000000 if width == 32 else 0x4000000000000000
    half = one - (1 << fraction_bits)
    minimum_normal = 1 << fraction_bits
    maximum_finite = infinity - 1
    quiet_nan = infinity | (1 << (fraction_bits - 1)) | 0x42
    signaling_nan = infinity | 0x43
    cases = [
        (one + 1, one - 2, one | sign),  # (1+epsilon)*(1-epsilon)-1 = -epsilon^2
        (one + 1, one + 1, half), (maximum_finite, two, maximum_finite | sign),
        (minimum_normal, half + 1, sign | 1), (1, one, 1),
        (0, one, 0), (sign, one, 0), (0, one, sign), (sign, one, sign),
        (infinity, 0, one), (0, infinity, quiet_nan), (infinity, 0, signaling_nan),
        (infinity, one, infinity | sign), (quiet_nan, one, two),
        (one, quiet_nan, two), (one, two, quiet_nan),
        (quiet_nan, signaling_nan, quiet_nan | sign),
        (signaling_nan, quiet_nan, signaling_nan | sign),
    ]
    rng = random.Random(67 + width)
    cases += [tuple(rng.getrandbits(width) for _ in range(3)) for _ in range(12)]
    return cases


def generate():
    matrix = []
    for width, register in ((32, 's'), (64, 'd')):
        for opcode in ('fmadd', 'fmsub', 'fnmadd', 'fnmsub'):
            for control in range(16):  # All RMode[23:22], FZ[24], DN[25] settings.
                for index, values in enumerate(triples(width)):
                    destination = (0, 1, 2, 3, 31)[index % 5]
                    inputs = [bits | (SINGLE_UPPER if width == 32 else 0) for bits in values]
                    form = f'{opcode} {register}{destination}, {register}1, {register}2, {register}3'
                    matrix.append(dict(instruction=form, inputs=inputs, control=control << 22))
    OUT.mkdir(parents=True, exist_ok=True)
    sources = []
    for start in range(0, len(matrix), CASES_PER_IMAGE):
        batch = matrix[start:start + CASES_PER_IMAGE]
        source = OUT / f'scalar_fused_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start',
                 '_start:', 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']  # FPEN=11

        def constant(register, value):
            # Four 16-bit move-wide fields avoid literal-pool reach limits.
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for case in batch:
            constant('x4', SOURCE_HIGH)
            constant('x5', DESTINATION_SEED)
            lines += ['fmov d0, x5', 'fmov d31, x5']
            for index, bits in enumerate(case['inputs'], 1):
                constant('x5', bits)
                lines.append(f'fmov d{index}, x5')
            for register in (0, 1, 2, 3, 31):
                lines.append(f'fmov v{register}.d[1], x4')
            for register, value in (('x4', case['control']), ('x5', SEEDED_STATUS), ('x6', SEEDED_NZCV)):
                constant(register, value)
            lines += ['msr fpcr, x4', 'msr fpsr, x5', 'msr nzcv, x6', case['instruction'], 'bl record']
        lines += ['off', 'record:']

        def emit_word():
            for _ in range(8):  # Little-endian u64 result.
                lines.extend(['strb w9, [x10]', 'lsr x9, x9, #8'])

        for register in (0, 1, 2, 3, 31):
            lines.append(f'fmov x9, d{register}')
            emit_word()
            lines.append(f'fmov x9, v{register}.d[1]')
            emit_word()
        for status in ('fpsr', 'nzcv'):
            lines.append(f'mrs x9, {status}')
            emit_word()
        lines.append('ret')
        source.write_text('\n'.join(lines) + '\n')
        source.with_suffix('.json').write_text(json.dumps(batch, indent=2) + '\n')
        sources.append(source)
    return sources


if __name__ == '__main__':
    for path in generate():
        print(path)
