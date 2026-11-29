#!/usr/bin/env python3
import json
from pathlib import Path
import struct

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'
FPCR_FZ = 1 << 24  # Flush binary32/binary64 input subnormals to signed zero.
FPCR_DN = 1 << 25  # Default NaNs must not change comparison outcomes.
FPSR_IOC = 1 << 0
FPSR_IDC = 1 << 7
SEEDED_STATUS = (1 << 27) | (1 << 1)  # QC and DZC must survive each comparison.
SOURCE_HIGH = 0x0123456789abcdef  # Comparisons must preserve the entire source V register.
CASES_PER_IMAGE = 400  # Five u64 results per case stay below the 64 KiB serial queue.
CONDITIONS = ('eq', 'ne', 'hs', 'lo', 'mi', 'pl', 'vs', 'vc',
              'hi', 'ls', 'ge', 'lt', 'gt', 'le', 'al', 'nv')
CONDITION_TRUTH = (0xf0f0, 0x0f0f, 0xcccc, 0x3333, 0xff00, 0x00ff, 0xaaaa, 0x5555,
                   0x0c0c, 0xf3f3, 0xaa55, 0x55aa, 0x0a05, 0xf5fa, 0xffff, 0xffff)


def format_fields(width):
    fraction_bits = 23 if width == 32 else 52
    exponent_bits = 8 if width == 32 else 11
    sign = 1 << (width - 1)
    fraction = (1 << fraction_bits) - 1
    exponent = ((1 << exponent_bits) - 1) << fraction_bits
    quiet = 1 << (fraction_bits - 1)
    return sign, exponent, fraction, quiet


def samples(width):
    sign, exponent, fraction, quiet = format_fields(width)
    one = 0x3f800000 if width == 32 else 0x3ff0000000000000
    minimum_normal = fraction + 1
    maximum_finite = exponent - 1
    nan_payload = 0x42  # Nonzero fraction payload below the quiet/signaling bit.
    return dict(positive_zero=0, negative_zero=sign, one=one, negative_one=one | sign,
                infinity=exponent, negative_infinity=exponent | sign,
                subnormal=1, negative_subnormal=sign | 1,
                minimum_normal=minimum_normal, maximum_finite=maximum_finite,
                quiet_nan=exponent | quiet | nan_payload, signaling_nan=exponent | nan_payload)


def compare(width, left, right, control, signaling):
    sign, exponent, fraction, quiet = format_fields(width)
    status = SEEDED_STATUS
    values = []
    nan = False
    signal_nan = False
    for bits in (left, right):
        exponent_value = bits & exponent
        fraction_value = bits & fraction
        if exponent_value == 0 and fraction_value and control & FPCR_FZ:
            status |= FPSR_IDC
            bits &= sign
        if exponent_value == exponent and fraction_value:
            nan = True
            signal_nan |= not bool(bits & quiet)
        values.append(bits)
    if nan:
        if signaling or signal_nan:
            status |= FPSR_IOC
        return 3, status  # unordered: C|V
    encoding = '<f' if width == 32 else '<d'
    left_value, right_value = (struct.unpack(encoding, bits.to_bytes(width // 8, 'little'))[0]
                               for bits in values)
    # Conversion to Python binary64 preserves every binary32 value exactly.
    nzcv = 8 if left_value < right_value else 6 if left_value == right_value else 2
    return nzcv, status  # less: N; equal: Z|C; greater: C


def cases():
    for width, register in ((32, 's'), (64, 'd')):
        edges = samples(width)
        for signaling in (False, True):
            opcode = 'fcmpe' if signaling else 'fcmp'
            for control in (0, FPCR_FZ, FPCR_DN, FPCR_FZ | FPCR_DN):
                for left in edges.values():
                    for zero in (False, True):
                        # For #0.0, put an sNaN in the unused second source.
                        right_inputs = (edges['signaling_nan'],) if zero else edges.values()
                        for right in right_inputs:
                            form = f'{opcode} {register}1, ' + ('#0.0' if zero else f'{register}2')
                            flags, status = compare(width, left, 0 if zero else right, control, signaling)
                            yield dict(instruction=form, a=left, b=right, control=control, nzcv=0,
                                       expected=[left, SOURCE_HIGH, right, status, flags << 28])
            opcode = 'fccmpe' if signaling else 'fccmp'
            scenarios = ((edges['one'], 0, FPCR_FZ | FPCR_DN),
                         (edges['quiet_nan'], edges['one'], FPCR_DN),
                         (edges['signaling_nan'], edges['subnormal'], FPCR_FZ),
                         (edges['negative_zero'], 0, 0))
            for condition, name in enumerate(CONDITIONS):
                for input_flags in range(16):
                    otherwise = input_flags ^ 10  # Exercise every encoded false-path NZCV nibble.
                    for left, right, control in scenarios:
                        if CONDITION_TRUTH[condition] & (1 << input_flags):
                            flags, status = compare(width, left, right, control, signaling)
                        else:
                            flags, status = otherwise, SEEDED_STATUS
                        form = f'{opcode} {register}1, {register}2, #{otherwise}, {name}'
                        yield dict(instruction=form, a=left, b=right, control=control,
                                   nzcv=input_flags << 28,
                                   expected=[left, SOURCE_HIGH, right, status, flags << 28])


def generate():
    OUT.mkdir(parents=True, exist_ok=True)
    matrix = list(cases())
    sources = []
    for start in range(0, len(matrix), CASES_PER_IMAGE):
        batch = matrix[start:start + CASES_PER_IMAGE]
        source = OUT / f'scalar_compare_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start',
                 '_start:', 'uart_init',
                 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']  # FPEN[21:20]=11

        def constant(register, value):
            # Four 16-bit move-wide fields avoid literal-pool reach limits.
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for case in batch:
            for register, value in (('x1', case['a']), ('x2', case['b']), ('x3', SOURCE_HIGH),
                                    ('x4', case['control']), ('x5', SEEDED_STATUS)):
                constant(register, value)
            lines += ['msr fpcr, x4', 'msr fpsr, x5', 'fmov d1, x1', 'fmov d2, x2',
                      'fmov v1.d[1], x3']
            constant('x4', case['nzcv'])
            lines += ['msr nzcv, x4', case['instruction'], 'fmov x5, d1', 'fmov x6, v1.d[1]',
                      'fmov x7, d2', 'mrs x8, fpsr', 'mrs x4, nzcv', 'bl record']
        lines += ['off', 'record:']
        for register in ('x5', 'x6', 'x7', 'x8', 'x4'):
            lines.append(f'mov x9, {register}')
            for _ in range(8):  # Little-endian u64 serial record.
                lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
        lines.append('ret')
        source.write_text('\n'.join(lines) + '\n')
        source.with_suffix('.json').write_text(json.dumps(batch, indent=2) + '\n')
        sources.append(source)
    return sources


if __name__ == '__main__':
    for path in generate():
        print(path)
