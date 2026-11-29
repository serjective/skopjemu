#!/usr/bin/env python3
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'
FPCR_FZ = 1 << 24
FPSR_IOC = 1 << 0
FPSR_IXC = 1 << 4
FPSR_IDC = 1 << 7
SEEDED_STATUS = (1 << 27) | 2  # FPSR.QC | DZC
SEEDED_NZCV = 10 << 28  # N|C must remain unchanged.
SOURCE_HIGH = 0x0123456789abcdef
UPPER_WORD = 0xdeadbeef << 32  # Ignored W/S source bits remain architecturally live.
GUEST_STACK = 0x40000000 + 0x200000  # Guest physical RAM + 2 MiB; distinguishes SP from XZR.
CASES_PER_IMAGE = 400  # Six u64 results per case fit the 64 KiB serial queue.
ROUNDINGS = ('nearest', 'negative', 'positive', 'zero', 'away')
SUFFIXES = ('n', 'm', 'p', 'z', 'a')


def fields(precision):
    return (23, 127, 255) if precision == 32 else (52, 1023, 2047)


def increment(quotient, remainder, divisor, negative, mode):
    if not remainder:
        return False
    if mode == 'nearest':
        return remainder * 2 > divisor or (remainder * 2 == divisor and quotient % 2 != 0)
    if mode == 'away':
        return remainder * 2 >= divisor
    if mode == 'positive':
        return not negative
    if mode == 'negative':
        return negative
    return False


def from_integer(bits, width, signed, precision, fraction, control):
    fraction_bits, bias, _ = fields(precision)
    mask = (1 << width) - 1
    value = bits & mask
    negative = signed and bool(value & (1 << (width - 1)))
    magnitude = (-value) & mask if negative else value
    if magnitude == 0:
        return 0, SEEDED_STATUS
    top = magnitude.bit_length() - 1
    shift = max(0, top - fraction_bits)
    divisor = 1 << shift
    significand, remainder = divmod(magnitude, divisor)
    mode = ('nearest', 'positive', 'negative', 'zero')[(control >> 22) & 3]
    significand += int(increment(significand, remainder, divisor, negative, mode))
    if significand == 1 << (fraction_bits + 1):
        significand >>= 1
        top += 1
    elif top < fraction_bits:
        significand <<= fraction_bits - top
    exponent = top - fraction + bias
    # With W/X and fbits<=width, nonzero S/D outputs are normal and finite.
    sign = int(negative) << (precision - 1)
    result = sign | (exponent << fraction_bits) | (significand & ((1 << fraction_bits) - 1))
    return result, SEEDED_STATUS | (FPSR_IXC if remainder else 0)


def to_integer(bits, width, signed, precision, fraction, control, mode):
    fraction_bits, bias, exponent_mask = fields(precision)
    significand = bits & ((1 << fraction_bits) - 1)
    exponent = (bits >> fraction_bits) & exponent_mask
    negative = bool(bits & (1 << (precision - 1)))
    minimum = -(1 << (width - 1)) if signed else 0
    maximum = (1 << (width - int(signed))) - 1
    mask = (1 << width) - 1
    status = SEEDED_STATUS
    if exponent == exponent_mask:
        value = 0 if significand else minimum if negative else maximum
        return value & mask, status | FPSR_IOC
    if exponent == 0 and significand and control & FPCR_FZ:
        return 0, status | FPSR_IDC
    if exponent:
        significand |= 1 << fraction_bits
    scale = (exponent if exponent else 1) - bias - fraction_bits + fraction
    if scale >= 0:
        magnitude, remainder, divisor = significand << scale, 0, 1
    else:
        divisor = 1 << -scale
        magnitude, remainder = divmod(significand, divisor)
    magnitude += int(increment(magnitude, remainder, divisor, negative, mode))
    value = -magnitude if negative else magnitude
    if value < minimum or value > maximum:
        return max(minimum, min(maximum, value)) & mask, status | FPSR_IOC
    return value & mask, status | (FPSR_IXC if remainder else 0)


def integer_samples(width):
    sign = 1 << (width - 1)
    mask = (1 << width) - 1
    precision_boundary = 1 << (24 if width == 32 else 53)
    return (0, 1, 2, mask, sign, sign - 1, sign + 1, mask - 1,
            (1 << 24) + 1, precision_boundary - 1, precision_boundary, precision_boundary + 1)


def fp_samples(precision):
    fraction_bits, bias, exponent_mask = fields(precision)
    sign = 1 << (precision - 1)
    half = (bias - 1) << fraction_bits
    two_half = ((bias + 1) << fraction_bits) | (1 << (fraction_bits - 2))
    infinity = exponent_mask << fraction_bits
    return (0, sign, half, half | sign, two_half, two_half | sign,
            ((bias + 31) << fraction_bits) - 1, (bias + 31) << fraction_bits,
            ((bias + 63) << fraction_bits) | sign, (bias + 64) << fraction_bits,
            1, sign | 1, infinity, infinity | sign,
            infinity | (1 << (fraction_bits - 1)) | 0x42, infinity | 0x43)


def conversion_cases():
    matrix = []
    for precision, fp in ((32, 's'), (64, 'd')):
        for width, gp in ((32, 'w'), (64, 'x')):
            for signed in (False, True):
                integers = integer_samples(width)
                inputs = fp_samples(precision)

                def append(direction, bits, fraction, control, mode='zero'):
                    index = len(matrix)
                    fixed = f', #{fraction}' if fraction else ''
                    if direction == 'from':
                        source = 31 if index % 17 == 0 else 1
                        destination = (0, 1, 31)[index % 3]
                        source_name = f'{gp}zr' if source == 31 else f'{gp}1'
                        raw_input = bits | (UPPER_WORD if width == 32 else 0)
                        effective_input = 0 if source == 31 else raw_input
                        result, status = from_integer(effective_input, width, signed, precision, fraction, control)
                        opcode = 'scvtf' if signed else 'ucvtf'
                        instruction = f'{opcode} {fp}{destination}, {source_name}{fixed}'
                        expected = [result, 0, effective_input, GUEST_STACK, status, SEEDED_NZCV]
                    else:
                        source, destination = 1, (0, 1, 31)[index % 3]
                        raw_input = bits | (UPPER_WORD if precision == 32 else 0)
                        result, status = to_integer(bits, width, signed, precision, fraction, control, mode)
                        destination_name = f'{gp}zr' if destination == 31 else f'{gp}{destination}'
                        opcode = 'fcvt' + SUFFIXES[ROUNDINGS.index(mode)] + ('s' if signed else 'u')
                        instruction = f'{opcode} {destination_name}, {fp}1{fixed}'
                        expected = [0 if destination == 31 else result, raw_input, SOURCE_HIGH, GUEST_STACK, status, SEEDED_NZCV]
                    matrix.append(dict(instruction=instruction, direction=direction, source=source,
                                       destination=destination, input=raw_input, control=control, expected=expected))

                # Every legal fixed-point scale and current rounding mode, plus
                # rich unscaled/endpoint values under all FZ/DN combinations.
                for fraction in range(1, width + 1):
                    for mode in range(4):
                        append('from', integers[(fraction + mode) % len(integers)], fraction, mode << 22)
                for control in range(16):
                    for bits in integers:
                        append('from', bits, 0, control << 22)
                for fraction in (1, width):
                    for controls in range(4):
                        for index, bits in enumerate(integers):
                            append('from', bits, fraction, (controls << 24) | ((index % 4) << 22))
                for mode in ROUNDINGS:
                    for controls in range(4):
                        for index, bits in enumerate(inputs):
                            append('to', bits, 0, (controls << 24) | ((index % 4) << 22), mode)
                for fraction in range(1, width + 1):
                    for controls in range(4):
                        append('to', inputs[(fraction + controls) % len(inputs)], fraction, controls << 24)
                for fraction in (1, width):
                    for controls in range(4):
                        for bits in inputs:
                            append('to', bits, fraction, controls << 24)
    return matrix


def generate():
    OUT.mkdir(parents=True, exist_ok=True)
    matrix = conversion_cases()
    sources = []
    for start in range(0, len(matrix), CASES_PER_IMAGE):
        batch = matrix[start:start + CASES_PER_IMAGE]
        source = OUT / f'scalar_integer_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start',
                 '_start:', 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb',
                 f'movz x17, #{GUEST_STACK >> 16}, lsl #16', 'mov sp, x17']

        def constant(register, value):
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):  # Four 16-bit fields avoid literal-pool reach limits.
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for case in batch:
            for register, value in (('x1', case['input']), ('x4', SOURCE_HIGH), ('x5', case['control']),
                                    ('x6', SEEDED_STATUS), ('x7', SEEDED_NZCV)):
                constant(register, value)
            destination = case['destination']
            if case['direction'] == 'from':
                lines += [f'fmov d{destination}, x4', f'fmov v{destination}.d[1], x4']
            else:
                lines += ['fmov d1, x1', 'fmov v1.d[1], x4', 'mov x0, #-1', 'mov x1, #-1']
            lines += ['msr fpcr, x5', 'msr fpsr, x6', 'msr nzcv, x7', case['instruction']]
            if case['direction'] == 'from':
                gp_source = 'xzr' if case['source'] == 31 else 'x1'
                lines += [f'fmov x4, d{destination}', f'fmov x5, v{destination}.d[1]', f'mov x6, {gp_source}']
            else:
                gp_destination = 'xzr' if destination == 31 else f'x{destination}'
                lines += [f'mov x4, {gp_destination}', 'fmov x5, d1', 'fmov x6, v1.d[1]']
            lines += ['mov x7, sp', 'mrs x8, fpsr', 'mrs x12, nzcv', 'bl record']
        lines += ['off', 'record:']
        for register in ('x4', 'x5', 'x6', 'x7', 'x8', 'x12'):
            lines.append(f'mov x9, {register}')
            for _ in range(8):
                lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
        lines.append('ret')
        source.write_text('\n'.join(lines) + '\n')
        source.with_suffix('.json').write_text(json.dumps(batch, indent=2) + '\n')
        sources.append(source)
    return sources


if __name__ == '__main__':
    for path in generate():
        print(path)
