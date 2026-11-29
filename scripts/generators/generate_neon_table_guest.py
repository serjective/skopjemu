#!/usr/bin/env python3
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / 'build/guests'
REGISTERS = (0, 1, 2, 3, 5, 6, 28, 29, 30, 31)
CASES_PER_IMAGE = 250  # 24 qwords per case: 48,000 bytes, below the 64 KiB UART queue.
FPSR_ALL = (1 << 27) | (1 << 7) | 0x1f  # QC, IDC and cumulative arithmetic flags.
NZCV_NC = 10 << 28
BOUNDARIES = (0, 15, 16, 31, 32, 47, 48, 63, 64, 127, 128, 255, 1, 14, 49, 62)


def case(kind, lanes, count, base, source, destination, sample, indices):
    # Odd register/lane strides distinguish payload bytes; 129 changes both
    # the sign bit and low bit between samples, without resembling a zero table.
    vectors = {register: [(register * 37 + lane * 19 + sample * 129) & 255 for lane in range(16)]
               for register in REGISTERS}
    vectors[source] = list(indices)
    values = {register: list(data) for register, data in vectors.items()}
    # Snapshot the complete table and previous destination before changing a lane.
    table_registers = [(base + index) % 32 for index in range(count)]
    table = [byte for register in table_registers for byte in values[register]]
    old = values[destination]
    output = list(old[:lanes]) if kind == 'tbx' else [0] * lanes
    for lane, index in enumerate(values[source][:lanes]):
        if index < len(table):
            output[lane] = table[index]
    values[destination] = output + [0] * (16 - lanes)
    dependent = [left ^ right for left, right in zip(values[destination], values[source])]
    status = FPSR_ALL if sample & 1 else 0
    expected = []
    for data in [*(values[register] for register in REGISTERS), dependent]:
        expected += [int.from_bytes(bytes(data[start:start + 8]), 'little') for start in (0, 8)]
    expected += [status, NZCV_NC]
    table_text = ', '.join(f'v{register}.16b' for register in table_registers)
    return dict(instruction=f'{kind} v{destination}.{lanes}b, {{{table_text}}}, v{source}.{lanes}b',
                destination=destination, source=source, vectors=vectors, control=(sample & 1) * (15 << 22),
                status=status, expected=expected)


def cases():
    result = []
    for kind in ('tbl', 'tbx'):
        for lanes in (8, 16):
            for count in range(1, 5):
                for base in (0, 28, 29, 30, 31):
                    last = (base + count - 1) % 32
                    for source in sorted({5, base, last}):
                        for destination in sorted({6, source, base, last}):
                            for sample in (0, 1):
                                indices = BOUNDARIES[sample * 8:] + BOUNDARIES[:sample * 8]
                                result.append(case(kind, lanes, count, base, source, destination, sample, indices))
                # Cover all unsigned byte indices for each architectural shape,
                # independently of the alias/boundary matrix above.
                for start in range(0, 256, lanes):
                    indices = [(start + lane) & 255 for lane in range(16)]
                    result.append(case(kind, lanes, count, 0, 5, 6, start // lanes, indices))
    return result


def generate():
    OUT.mkdir(parents=True, exist_ok=True)
    sources = []
    all_cases = cases()
    for start in range(0, len(all_cases), CASES_PER_IMAGE):
        batch = all_cases[start:start + CASES_PER_IMAGE]
        path = OUT / f'neon_table_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:',
                 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']

        def constant(register, value):
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for item in batch:
            for register, data in item['vectors'].items():
                constant('x4', int.from_bytes(bytes(data[:8]), 'little'))
                constant('x5', int.from_bytes(bytes(data[8:]), 'little'))
                lines += [f'fmov d{register}, x4', f'fmov v{register}.d[1], x5']
            constant('x4', item['control'])
            constant('x5', item['status'])
            constant('x6', NZCV_NC)
            lines += ['msr fpcr, x4', 'msr fpsr, x5', 'msr nzcv, x6', item['instruction'],
                      f'eor v27.16b, v{item["destination"]}.16b, v{item["source"]}.16b']
            for register in (*REGISTERS, 27):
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
