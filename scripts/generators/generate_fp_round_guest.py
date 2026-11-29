#!/usr/bin/env python3
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'
FPCR_FZ = 1 << 24
FPCR_DN = 1 << 25
FPSR_IOC = 1 << 0
FPSR_IXC = 1 << 4
FPSR_IDC = 1 << 7
SEEDED_STATUS = (1 << 27) | 2  # QC | DZC: cumulative unrelated status.
SEEDED_NZCV = 10 << 28  # N|C must remain unchanged.
SOURCE_HIGH = 0x0123456789abcdef
SINGLE_UPPER = 0xdeadbeef << 32  # Ignored S-input bits, preserved unless source aliases destination.
CASES_PER_IMAGE = 400  # Six u64 results per case fit the 64 KiB serial queue.
FORMS = ('frintn', 'frintp', 'frintm', 'frintz', 'frinta', 'frinti', 'frintx')


def fields(width):
    fraction_bits, exponent_bits = (23, 8) if width == 32 else (52, 11)
    bias = (1 << (exponent_bits - 1)) - 1
    return fraction_bits, bias, (1 << fraction_bits) - 1, (1 << exponent_bits) - 1


def samples(width):
    fraction_bits, bias, _, exponent_mask = fields(width)
    sign = 1 << (width - 1)
    half = (bias - 1) << fraction_bits
    one_half = (bias << fraction_bits) | (1 << (fraction_bits - 1))
    two_half = ((bias + 1) << fraction_bits) | (1 << (fraction_bits - 2))
    two_three_quarters = two_half | (1 << (fraction_bits - 3))
    integral_boundary = (bias + fraction_bits) << fraction_bits  # 2^23 or 2^52: spacing becomes one.
    infinity = exponent_mask << fraction_bits
    positive = [half - 1, half, half + 1, one_half, two_half, two_three_quarters,
                1, 1 << fraction_bits, infinity - 1,
                integral_boundary - 1, integral_boundary, integral_boundary + 1, infinity,
                infinity | (1 << (fraction_bits - 1)) | 0x42, infinity | 0x43]
    return [0, sign] + [value | negative for value in positive for negative in (0, sign)]


def rounded(width, bits, opcode, control):
    fraction_bits, bias, fraction_mask, exponent_mask = fields(width)
    sign = bits & (1 << (width - 1))
    exponent = (bits >> fraction_bits) & exponent_mask
    fraction = bits & fraction_mask
    quiet = 1 << (fraction_bits - 1)
    status = SEEDED_STATUS
    if exponent == exponent_mask:
        if fraction == 0:
            return bits, status  # Infinity remains infinity.
        if not fraction & quiet:
            status |= FPSR_IOC
        result = (exponent_mask << fraction_bits) | quiet if control & FPCR_DN else bits | quiet
        return result, status
    if exponent == 0:
        if fraction == 0:
            return bits, status  # Preserve either signed zero.
        if control & FPCR_FZ:
            return sign, status | FPSR_IDC
    scale = (exponent if exponent else 1) - bias - fraction_bits
    if scale >= 0:
        return bits, status  # Every representable value at this exponent is integral.
    significand = fraction | ((1 << fraction_bits) if exponent else 0)
    divisor = 1 << -scale
    integral, remainder = divmod(significand, divisor)
    mode = {'frintn': 'nearest', 'frintp': 'positive', 'frintm': 'negative',
            'frintz': 'zero', 'frinta': 'away'}.get(opcode)
    if mode is None:
        mode = ('nearest', 'positive', 'negative', 'zero')[(control >> 22) & 3]
    increment = False
    if remainder:
        if mode == 'nearest':
            increment = 2 * remainder > divisor or (2 * remainder == divisor and integral % 2 != 0)
        elif mode == 'away':
            increment = 2 * remainder >= divisor
        elif mode == 'positive':
            increment = not sign
        elif mode == 'negative':
            increment = bool(sign)
        if opcode == 'frintx':
            status |= FPSR_IXC
    integral += int(increment)
    if integral == 0:
        return sign, status
    # Rounded integers here fit the original significand exactly. Rebuild the
    # IEEE representation with its leading one removed; no second rounding.
    top = integral.bit_length() - 1
    fraction = (integral << (fraction_bits - top)) & fraction_mask
    return sign | ((top + bias) << fraction_bits) | fraction, status


def generate():
    matrix = []
    for width, register in ((32, 's'), (64, 'd')):
        for opcode in FORMS:
            for control in range(16):  # RMode[23:22], FZ[24], DN[25]
                for index, bits in enumerate(samples(width)):
                    destination = (0, 1, 31)[index % 3]
                    result, status = rounded(width, bits, opcode, control << 22)
                    source = bits | (SINGLE_UPPER if width == 32 else 0)
                    source_result = result if destination == 1 else source
                    source_high = 0 if destination == 1 else SOURCE_HIGH
                    form = f'{opcode} {register}{destination}, {register}1'
                    matrix.append(dict(instruction=form, destination=destination, source=source,
                                       control=control << 22,
                                       expected=[result, 0, source_result, source_high, status, SEEDED_NZCV]))
    OUT.mkdir(parents=True, exist_ok=True)
    sources = []
    for start in range(0, len(matrix), CASES_PER_IMAGE):
        batch = matrix[start:start + CASES_PER_IMAGE]
        source = OUT / f'scalar_round_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start',
                 '_start:', 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']  # FPEN=11

        def constant(register, value):
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):  # Four 16-bit fields avoid literal-pool limits.
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for case in batch:
            destination = case['destination']
            constant('x4', SOURCE_HIGH)
            lines += [f'fmov d{destination}, x4', f'fmov v{destination}.d[1], x4']
            constant('x5', case['source'])
            lines += ['fmov d1, x5', 'fmov v1.d[1], x4']
            for register, value in (('x4', case['control']), ('x5', SEEDED_STATUS), ('x6', SEEDED_NZCV)):
                constant(register, value)
            lines += ['msr fpcr, x4', 'msr fpsr, x5', 'msr nzcv, x6', case['instruction'],
                      f'fmov x4, d{destination}', f'fmov x5, v{destination}.d[1]',
                      'fmov x6, d1', 'fmov x7, v1.d[1]', 'mrs x8, fpsr', 'mrs x12, nzcv', 'bl record']
        lines += ['off', 'record:']
        for register in ('x4', 'x5', 'x6', 'x7', 'x8', 'x12'):
            lines.append(f'mov x9, {register}')
            for _ in range(8):  # Little-endian u64 results.
                lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
        lines.append('ret')
        source.write_text('\n'.join(lines) + '\n')
        source.with_suffix('.json').write_text(json.dumps(batch, indent=2) + '\n')
        sources.append(source)
    return sources


if __name__ == '__main__':
    for path in generate():
        print(path)
