#!/usr/bin/env python3
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / 'build/guests'
SEEDED_STATUS = (1 << 27) | 2  # FPSR.QC | DZC: unrelated cumulative status.
SEEDED_NZCV = 10 << 28  # N|C must survive every conversion.
SOURCE_HIGH = 0x0123456789abcdef
CASES_PER_IMAGE = 400  # Six u64 results per case fit the 64 KiB serial queue.


def samples(width):
    if width == 16:
        # Zero, subnormal edges, normals, maximum IEEE finite, infinity/NaNs.
        # Under AHP, exponent 31 instead represents finite values up to 131008.
        positive = [0, 1, 0x3ff, 0x400, 0x401, 0x3555, 0x3800, 0x3bff,
                    0x3c00, 0x3c01, 0x4000, 0x7bfe, 0x7bff, 0x7c00,
                    0x7c01, 0x7dff, 0x7e00, 0x7e42, 0x7ffe, 0x7fff]
    elif width == 32:
        positive = [0, 1, 0x007fffff, 0x00800000,  # Zero and S subnormal boundaries.
                    0x33000000, 0x33800000,  # 2^-25 (halfway to H min subnormal), 2^-24.
                    0x387fffff, 0x38800000,  # Immediately below/at H minimum normal.
                    0x3f800000, 0x3f801000,  # One and halfway to next H value.
                    0x477fe000, 0x477ff000, 0x47800000,  # 65504, 65520, 65536.
                    0x47ffe000, 0x47fff000, 0x48000000,  # AHP max, overflow tie, 2^17.
                    0x7f7fffff, 0x7f800000, 0x7f800042, 0x7fc00043]  # Max finite, inf, s/qNaN.
    else:
        positive = [0, 1, 0x000fffffffffffff, 0x0010000000000000,
                    0x3690000000000000, 0x36a0000000000000,  # 2^-150 and 2^-149.
                    0x380fffffffffffff, 0x3810000000000000,  # Below/at S min normal.
                    0x3e60000000000000, 0x3e70000000000000,  # 2^-25 and 2^-24.
                    0x3ff0000000000000, 0x3ff0000010000000,  # One, S halfway at one.
                    0x3ff0020000000000,  # H halfway at one: 1 + 2^-11.
                    0x40effe0000000000, 0x40fffe0000000000,  # H/AHP overflow ties.
                    0x47f0000000000000,  # 2^128: S overflow.
                    0x7fefffffffffffff, 0x7ff0000000000000,
                    0x7ff0000000000042, 0x7ff8000000000043]  # Max finite, inf, s/qNaN.
    assert len(positive) == 20
    return [value | sign for value in positive for sign in (0, 1 << (width - 1))]


def generate():
    matrix = []
    for source_width, source_register in ((16, 'h'), (32, 's'), (64, 'd')):
        for target_width, target_register in ((16, 'h'), (32, 's'), (64, 'd')):
            if source_width == target_width:
                continue
            for control in range(32):  # FPCR.RMode[23:22], FZ[24], DN[25], AHP[26].
                for index, bits in enumerate(samples(source_width)):
                    destination = (0, 1, 31)[index % 3]
                    # Poison unused source bits; conversion must ignore them.
                    source = bits | ({16: 0xdeadbeef12340000, 32: 0xdeadbeef00000000, 64: 0}[source_width])
                    matrix.append(dict(instruction=f'fcvt {target_register}{destination}, {source_register}1',
                                       destination=destination, source=source, control=control << 22))
    OUT.mkdir(parents=True, exist_ok=True)
    sources = []
    for start in range(0, len(matrix), CASES_PER_IMAGE):
        batch = matrix[start:start + CASES_PER_IMAGE]
        source = OUT / f'scalar_precision_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start',
                 '_start:', 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']  # FPEN=11.

        def constant(register, value):
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):  # Four 16-bit fields avoid literal-pool limits.
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for case in batch:
            destination = case['destination']
            constant('x4', SOURCE_HIGH)
            lines += [f'fmov d{destination}, x4', f'fmov v{destination}.d[1], x4']
            constant('x5', case['source'])
            # Use baseline D bit transfers, avoiding optional FP16 arithmetic.
            lines += ['fmov d1, x5', 'fmov v1.d[1], x4']
            for register, value in (('x4', case['control']), ('x5', SEEDED_STATUS), ('x6', SEEDED_NZCV)):
                constant(register, value)
            lines += ['msr fpcr, x4', 'msr fpsr, x5', 'msr nzcv, x6', case['instruction'],
                      f'fmov x4, d{destination}', f'fmov x5, v{destination}.d[1]',
                      'fmov x6, d1', 'fmov x7, v1.d[1]', 'mrs x8, fpsr', 'mrs x12, nzcv', 'bl record']
        lines += ['off', 'record:']
        for register in ('x4', 'x5', 'x6', 'x7', 'x8', 'x12'):
            lines.append(f'mov x9, {register}')
            for _ in range(8):  # Little-endian u64 records.
                lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
        lines.append('ret')
        source.write_text('\n'.join(lines) + '\n')
        source.with_suffix('.json').write_text(json.dumps(batch, indent=2) + '\n')
        sources.append(source)
    return sources


if __name__ == '__main__':
    for path in generate():
        print(path)
