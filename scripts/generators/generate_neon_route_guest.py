#!/usr/bin/env python3
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / 'build/guests'
CASES_PER_IMAGE = 350  # Sixteen u64 values per case stay below the 64 KiB serial queue.
FPSR_ALL = (1 << 27) | (1 << 7) | 0x1f  # QC, IDC and the five cumulative arithmetic flags.
NZCV_NC = 10 << 28
STACK = 0x40200000  # Guest physical RAM; GP register 31 must not read or write SP.


def forms():
    result = []

    def add(text, kind, bits, lanes, index=0, source_lane=0, gp_source=False, gp_dest=False, signed=False, gp_bits=64):
        result.append(dict(instruction=text, kind=kind, bits=bits, lanes=lanes, index=index,
                           source_lane=source_lane, gp_source=gp_source, gp_dest=gp_dest, signed=signed, gp_bits=gp_bits))

    for bits, suffix in ((8, 'b'), (16, 'h'), (32, 's'), (64, 'd')):
        count = 128 // bits
        for lane in range(count):
            add(f'dup {suffix}0, v1.{suffix}[{lane}]', 'dup', bits, 1, lane)
            for total in (64, 128):
                lanes = total // bits
                if lanes > 1:
                    add(f'dup v0.{lanes}{suffix}, v1.{suffix}[{lane}]', 'dup', bits, lanes, lane)
            for source_lane in range(count):
                add(f'ins v0.{suffix}[{lane}], v1.{suffix}[{source_lane}]', 'ins', bits, count, lane, source_lane)
            gp = 'x' if bits == 64 else 'w'
            add(f'ins v0.{suffix}[{lane}], {gp}1', 'ins', bits, count, lane, gp_source=True)
            add(f'umov {gp}0, v1.{suffix}[{lane}]', 'dup', bits, 1, lane, gp_dest=True, gp_bits=64 if bits == 64 else 32)
            for width in (32, 64):
                if bits < width and bits <= 32:
                    gp = 'x' if width == 64 else 'w'
                    add(f'smov {gp}0, v1.{suffix}[{lane}]', 'dup', bits, 1, lane, gp_dest=True, signed=True, gp_bits=width)
        for total in (64, 128):
            lanes = total // bits
            if lanes <= 1:
                continue
            gp = 'x' if bits == 64 else 'w'
            add(f'dup v0.{lanes}{suffix}, {gp}1', 'dup', bits, lanes, gp_source=True)
            for kind in ('zip', 'uzp', 'trn'):
                for half in (0, 1):
                    add(f'{kind}{half + 1} v0.{lanes}{suffix}, v1.{lanes}{suffix}, v2.{lanes}{suffix}', kind, bits, lanes, half)
    for lanes in (8, 16):
        for offset in range(lanes):
            add(f'ext v0.{lanes}b, v1.{lanes}b, v2.{lanes}b, #{offset}', 'ext', 8, lanes, offset)
    return result


def expected(form, destination, vectors, registers, status):
    values = {register: list(data) for register, data in zip((0, 1, 2, 31), vectors)}
    gps = dict(zip((0, 1, 2), registers))
    size = form['bits'] // 8
    lanes = form['lanes']
    source = list((0 if form.get('zero_source') else gps[1]).to_bytes(8, 'little')) + [0] * 8 if form['gp_source'] else values[1]
    left = [source[index:index + size] for index in range(0, 16, size)]
    right = [values[2][index:index + size] for index in range(0, 16, size)]
    kind = form['kind']
    index = form['index']
    if kind == 'dup':
        selected = left[0 if form['gp_source'] else index]
        output = selected * lanes
    elif kind == 'ins':
        output = list(values[destination])
        output[index * size:(index + 1) * size] = left[0 if form['gp_source'] else form['source_lane']]
    elif kind == 'ext':
        output = (source[:lanes] + values[2][:lanes])[index:index + lanes]
    else:
        if kind == 'zip':
            selected = [item for pair in zip(left[index * lanes // 2:(index + 1) * lanes // 2], right[index * lanes // 2:(index + 1) * lanes // 2]) for item in pair]
        elif kind == 'uzp':
            selected = (left[:lanes] + right[:lanes])[index::2]
        elif kind == 'trn':
            selected = [item for pair in zip(left[:lanes][index::2], right[:lanes][index::2]) for item in pair]
        else:
            raise ValueError(f'unknown routing operation: {kind}')
        output = [byte for lane in selected for byte in lane]
    if form['gp_dest']:
        value = int.from_bytes(output, 'little', signed=form['signed']) & ((1 << form['gp_bits']) - 1)
        if destination != 31:
            gps[destination] = value
    else:
        values[destination] = output + [0] * (16 - len(output))
    dependent = [a ^ b for a, b in zip(values[0], values[31])]
    record = []
    for register in (0, 1, 2, 31):
        record += [int.from_bytes(bytes(values[register][start:start + 8]), 'little') for start in (0, 8)]
    record += [gps[0], gps[1], gps[2], STACK, status, NZCV_NC]
    record += [int.from_bytes(bytes(dependent[start:start + 8]), 'little') for start in (0, 8)]
    return record


def generate():
    cases = []
    for original in forms():
        variants = [original]
        if original['gp_source']:
            zero = dict(original, zero_source=True)
            zero['instruction'] = zero['instruction'][:-2] + ('xzr' if original['bits'] == 64 else 'wzr')
            variants.append(zero)
        for form in variants:
            for destination in (0, 1, 2, 31):
                for sample in range(2):
                    vectors = [[(register * 37 + lane * 19 + sample * 129) & 255 for lane in range(16)] for register in (0, 1, 2, 31)]
                    registers = [0x123456789abcdef0, 0xfedcba988000ff81 ^ (sample * 0x13579bdf2468ace0), 0x8877665544332211]
                    instruction = form['instruction'].replace('0', str(destination), 1)
                    if form['gp_dest'] and destination == 31:
                        instruction = instruction.replace('x31,', 'xzr,').replace('w31,', 'wzr,')
                    # Detect both newly raised flags and accidentally cleared sticky flags.
                    status = sample * FPSR_ALL
                    cases.append(dict(instruction=instruction, vectors=vectors, registers=registers,
                                      control=(sample * 15) << 22, status=status,
                                      expected=expected(form, destination, vectors, registers, status)))
    OUT.mkdir(parents=True, exist_ok=True)
    sources = []
    for start in range(0, len(cases), CASES_PER_IMAGE):
        batch = cases[start:start + CASES_PER_IMAGE]
        path = OUT / f'neon_route_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:',
                 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']

        def constant(register, value):
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for case in batch:
            for register, data in zip((0, 1, 2, 31), case['vectors']):
                constant('x4', int.from_bytes(bytes(data[:8]), 'little'))
                constant('x5', int.from_bytes(bytes(data[8:]), 'little'))
                lines += [f'fmov d{register}, x4', f'fmov v{register}.d[1], x5']
            for register, value in zip(('x0', 'x1', 'x2'), case['registers']):
                constant(register, value)
            constant('x7', STACK)
            constant('x4', case['control'])
            constant('x5', case['status'])
            constant('x6', NZCV_NC)
            lines += ['mov sp, x7', 'msr fpcr, x4', 'msr fpsr, x5', 'msr nzcv, x6', case['instruction'], 'eor v30.16b, v0.16b, v31.16b']
            for register in (0, 1, 2, 31):
                lines += [f'fmov x4, d{register}', f'fmov x5, v{register}.d[1]', 'bl record']
            lines += ['mov x4, x0', 'mov x5, x1', 'bl record', 'mov x4, x2', 'mov x5, sp', 'bl record',
                      'mrs x4, fpsr', 'mrs x5, nzcv', 'bl record', 'fmov x4, d30', 'fmov x5, v30.d[1]', 'bl record']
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
