#!/usr/bin/env python3
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / 'build/guests'
CASES_PER_IMAGE = 400  # Fourteen u64 values per case fit the 64 KiB serial queue.
FPSR_QC = 1 << 27
FPSR_DZC = 1 << 1
NZCV_NC = 10 << 28


def floating_forms():
    result = []
    for op in ('fmla', 'fmls', 'fabd', 'fcmeq', 'fcmge', 'fcmgt', 'facge', 'facgt', 'frecps', 'frsqrts'):
        result += [f'{op} v0.{shape}, v1.{shape}, v2.{shape}' for shape in ('2s', '4s', '2d')]
        if op not in ('fmla', 'fmls'):  # Scalar fused forms belong to the indexed encoding family.
            result += [f'{op} {shape}0, {shape}1, {shape}2' for shape in ('s', 'd')]
    return result


def indexed_forms():
    result = []
    for op in ('fmla', 'fmls', 'fmul', 'fmulx'):
        for shape in ('2s', '4s', '2d', 's', 'd'):
            kind = shape[-1]
            destination = f'v0.{shape}' if len(shape) == 2 else f'{shape}0'
            left = f'v1.{shape}' if len(shape) == 2 else f'{shape}1'
            for lane in range(4 if kind == 's' else 2):
                result.append(f'{op} {destination}, {left}, v31.{kind}[{lane}]')
    return result


def forms():
    result = []
    small = ('8b', '16b', '4h', '8h', '2s', '4s')
    for op in ('add', 'sub', 'sqadd', 'uqadd', 'sqsub', 'uqsub', 'cmeq', 'cmtst', 'cmgt', 'cmge', 'cmhi', 'cmhs'):
        result += [f'{op} v0.{shape}, v1.{shape}, v2.{shape}' for shape in (*small, '2d')]
    for op in ('mul', 'mla', 'mls', 'smax', 'smin', 'umax', 'umin'):
        result += [f'{op} v0.{shape}, v1.{shape}, v2.{shape}' for shape in small]
    for op in ('and', 'bic', 'orr', 'orn', 'eor', 'bsl', 'bit', 'bif'):
        result += [f'{op} v0.{shape}, v1.{shape}, v2.{shape}' for shape in ('8b', '16b')]
    for op in ('sqadd', 'uqadd', 'sqsub', 'uqsub'):
        result += [f'{op} {shape}0, {shape}1, {shape}2' for shape in ('b', 'h', 's', 'd')]
    for op in ('add', 'sub', 'cmeq', 'cmtst', 'cmgt', 'cmge', 'cmhi', 'cmhs'):
        result.append(f'{op} d0, d1, d2')
    for op in ('fadd', 'fsub', 'fmul', 'fmulx', 'fdiv', 'fmax', 'fmin', 'fmaxnm', 'fminnm'):
        result += [f'{op} v0.{shape}, v1.{shape}, v2.{shape}' for shape in ('2s', '4s', '2d')]
    return result + ['fmulx s0, s1, s2', 'fmulx d0, d1, d2'] + floating_forms() + indexed_forms()


def floating_triples(width):
    fraction = 23 if width == 32 else 52
    sign = 1 << (width - 1)
    one = 0x3f800000 if width == 32 else 0x3ff0000000000000
    infinity = 0x7f800000 if width == 32 else 0x7ff0000000000000
    maximum = infinity - 1
    quiet_nan = infinity | (1 << (fraction - 1)) | 0x42
    signaling_nan = infinity | 0x43
    return [
        (one + 1, one - 2, one | sign),  # Fused cancellation: -epsilon^2, not zero.
        (maximum, one + (1 << fraction), maximum | sign),  # Overflow before cancellation.
        (1 << fraction, one - (1 << fraction) + 1, sign | 1),  # Tiny rounding boundary.
        (0, infinity, one),  # Refinement steps define zero*infinity specially.
        (sign, one, 0),  # Negative zero under directed rounding.
        (quiet_nan, one, signaling_nan),  # Accumulator signaling-NaN priority.
        (signaling_nan, quiet_nan | sign, quiet_nan),
        (1, one, 0),  # Input subnormal flushing and IDC.
    ]


def generate():
    # Signed lane extrema, alternating selectors, infinities, sNaNs, subnormals,
    # and distinct upper halves expose aliasing and accidental scalar spills.
    patterns = [0x7f7f7f7f7f7f7f7f, 0x0101010101010101, 0x8080808080808080,
                0x5555aaaa3333cccc, 0x7f80004200000001, 0x7ff0000000000042,
                0x3ff0000000000000, 0x7f800000ff800000]
    cases = []
    for form in forms():
        for destination in (0, 1, 2, 31):
            for sample, control in enumerate((0, 1, 2, 15)):  # RMode/FZ/DN bits start at 22.
                instruction = form.replace('0', str(destination), 1)
                vectors = [[patterns[(sample + index) % 8], patterns[(sample + index + 3) % 8]]
                           for index in range(5)]  # V0/V1/V2/V3/V31.
                cases.append(dict(instruction=instruction, destination=destination, vectors=vectors,
                                  control=control << 22, status=FPSR_DZC | (FPSR_QC if sample & 1 else 0)))
    for form in floating_forms() + indexed_forms():
        width = 64 if '.2d' in form or form.split()[1].startswith('d') else 32
        triples = floating_triples(width)
        for control in range(16):  # Every RMode/FZ/DN combination.
            for sample, (left, right, accumulator) in enumerate(triples):
                destination = (0, 1, 2, 31)[sample % 4]
                low_lanes = (accumulator, left, right, 0, accumulator)
                next_left, next_right, next_accumulator = triples[(sample + 1) % len(triples)]
                high_lanes = (next_accumulator, next_left, next_right, 0, next_accumulator)
                vectors = []
                for low, high in zip(low_lanes, high_lanes):
                    if width == 32:
                        low |= low << 32
                        high |= high << 32
                    vectors.append([low, high])
                if '[' in form:
                    # Indexed operands read one lane of V31, even when the
                    # result is scalar or only 64 bits. Poison all other lanes
                    # with signaling NaNs to expose accidental full-vector work.
                    lane = int(form.split('[')[1].split(']')[0])
                    signaling_nan = 0x7f800043 if width == 32 else 0x7ff0000000000043
                    source = [signaling_nan] * (128 // width)
                    source[lane] = right
                    packed = sum(value << (index * width) for index, value in enumerate(source))
                    vectors[4] = [packed & ((1 << 64) - 1), packed >> 64]
                cases.append(dict(instruction=form.replace('0', str(destination), 1), destination=destination,
                                  vectors=vectors, control=control << 22, status=FPSR_DZC | FPSR_QC))
    OUT.mkdir(parents=True, exist_ok=True)
    sources = []
    for start in range(0, len(cases), CASES_PER_IMAGE):
        batch = cases[start:start + CASES_PER_IMAGE]
        path = OUT / f'neon_block_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start',
                 '_start:', 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']  # FPEN=11.

        def constant(register, value):
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):  # Avoid literal-pool reach limits.
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for case in batch:
            for register, (low, high) in zip((0, 1, 2, 3, 31), case['vectors']):
                constant('x4', low)
                constant('x5', high)
                lines += [f'fmov d{register}, x4', f'fmov v{register}.d[1], x5']
            for register, value in (('x4', case['control']), ('x5', case['status']), ('x6', NZCV_NC)):
                constant(register, value)
            destination = case['destination']
            lines += ['msr fpcr, x4', 'msr fpsr, x5', 'msr nzcv, x6', case['instruction'],
                      f'eor v30.16b, v{destination}.16b, v3.16b', 'add v30.2d, v30.2d, v31.2d']
            for register in (destination, 1, 2, 3, 31, 30):
                lines += [f'fmov x4, d{register}', f'fmov x5, v{register}.d[1]', 'bl record']
            lines += ['mrs x4, fpsr', 'mrs x5, nzcv', 'bl record']
        lines += ['off', 'record:']
        for register in ('x4', 'x5'):
            lines.append(f'mov x9, {register}')
            for _ in range(8):
                lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
        lines.append('ret')
        path.write_text('\n'.join(lines) + '\n')
        path.with_suffix('.json').write_text(json.dumps(batch, indent=2) + '\n')
        sources.append(path)
    return sources


if __name__ == '__main__':
    for path in generate():
        print(path)
