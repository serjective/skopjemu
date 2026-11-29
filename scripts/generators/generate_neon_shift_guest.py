#!/usr/bin/env python3
import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / 'build/guests'
CASES_PER_IMAGE = 500  # Twelve qwords per case: 48,000 bytes, below the UART queue.
FPSR_QC = 1 << 27
FPSR_DZC = 1 << 1
FPSR_ALL = FPSR_QC | (1 << 7) | 0x1f
NZCV_NC = 10 << 28
MASK64 = (1 << 64) - 1


def forms():
    result = []
    variable = ('sshl', 'ushl', 'srshl', 'urshl', 'sqshl', 'uqshl', 'sqrshl', 'uqrshl')
    immediate = ('sshr', 'ushr', 'srshr', 'urshr', 'ssra', 'usra', 'srsra', 'ursra',
                 'sri', 'shl', 'sli', 'sqshl', 'uqshl', 'sqshlu')
    for register_counts, operations in ((True, variable), (False, immediate)):
        for operation in operations:
            saturating = operation in ('sqshl', 'uqshl', 'sqrshl', 'uqrshl', 'sqshlu')
            signed = operation.startswith('s') and operation not in ('shl', 'sli', 'sri')
            rounded = operation in ('srshl', 'urshl', 'sqrshl', 'uqrshl', 'srshr', 'urshr', 'srsra', 'ursra')
            left = operation in ('shl', 'sli', 'sqshl', 'uqshl', 'sqshlu')
            for bits, suffix in ((8, 'b'), (16, 'h'), (32, 's'), (64, 'd')):
                shapes = [(64 // bits, False)] if bits < 64 else []
                shapes.append((128 // bits, False))
                if saturating or bits == 64:
                    shapes.append((1, True))
                for lanes, scalar in shapes:
                    def operand(register):
                        return f'{suffix}{register}' if scalar else f'v{register}.{lanes}{suffix}'
                    template = f'{operation} {operand(0)}, {operand(1)}, '
                    template += operand(2) if register_counts else '#{amount}'
                    first = 0 if left or register_counts else 1
                    last = 0 if register_counts else (bits - 1 if left else bits)
                    result.append(dict(template=template, operation=operation, bits=bits, lanes=lanes,
                                       variable=register_counts, signed=signed, rounded=rounded,
                                       saturating=saturating, unsigned_output=operation == 'sqshlu',
                                       left=left, first=first, last=last))
    return result


def lane_result(form, value, count, previous):
    bits = form['bits']
    mask = (1 << bits) - 1
    if form['variable']:
        amount = count & 255
        if amount >= 128:
            amount -= 256
    else:
        amount = count if form['left'] else -count
    if form['operation'] == 'sli':
        return ((previous & ((1 << count) - 1)) | (value << count)) & mask, False
    if form['operation'] == 'sri':
        retained = mask ^ ((1 << (bits - count)) - 1)
        return (previous & retained) | (value >> count), False
    numeric = value - (1 << bits) if form['signed'] and value & (1 << (bits - 1)) else value
    if amount >= 0:
        shifted = numeric << amount
    else:
        divisor_bits = -amount
        rounded = numeric + (1 << (divisor_bits - 1)) if form['rounded'] else numeric
        shifted = rounded >> divisor_bits
    saturated = False
    if form['saturating']:
        signed_output = form['signed'] and not form['unsigned_output']
        lower = -(1 << (bits - 1)) if signed_output else 0
        upper = (1 << (bits - 1)) - 1 if signed_output else mask
        saturated = shifted < lower or shifted > upper
        shifted = min(max(shifted, lower), upper)
    if form['operation'] in ('ssra', 'usra', 'srsra', 'ursra'):
        shifted += previous
    return shifted & mask, saturated


def make_case(form, amount, destination, sample):
    bits = form['bits']
    mask = (1 << bits) - 1
    sign = 1 << (bits - 1)
    # Zero, extrema and rounding ties. Inactive lanes are poisoned too, so scalar
    # and 64-bit operations cannot accidentally raise QC from a discarded lane.
    payloads = (0, 1, mask, sign, sign - 1, sign + 1, 3, mask - 2)
    counts = (-128, -65, -64, -bits - 1, -bits, -bits + 1, -1, 0, 1,
              bits - 2, bits - 1, bits, bits + 1, 63, 64, 127)
    values = {}
    for register in (0, 1, 2, 31):
        lanes = []
        for lane in range(128 // bits):
            value = payloads[(sample + lane + register) % len(payloads)]
            if register == 2 and form['variable']:
                # Only the signed low byte controls the shift. All upper count
                # bits deliberately disagree with sign extension of that byte.
                upper_count_bits = mask & ~255 if sample & 1 == 0 else 0
                value = upper_count_bits | (counts[(sample + lane) % len(counts)] & 255)
            lanes.append(value)
        values[register] = lanes
    packed = {register: sum(value << (lane * bits) for lane, value in enumerate(lanes)) for register, lanes in values.items()}
    initial = {register: [value & MASK64, value >> 64] for register, value in packed.items()}
    status = (0, FPSR_DZC, FPSR_ALL)[sample % 3]
    output = 0
    for lane in range(form['lanes']):
        count = values[2][lane] if form['variable'] else amount
        value, saturated = lane_result(form, values[1][lane], count, values[destination][lane])
        output |= value << (lane * bits)
        if saturated:
            status |= FPSR_QC
    packed[destination] = output
    dependent = packed[destination] ^ packed[31]
    expected = []
    for register in (0, 1, 2, 31):
        expected += [packed[register] & MASK64, packed[register] >> 64]
    expected += [dependent & MASK64, dependent >> 64, status, NZCV_NC]
    instruction = form['template'].format(amount=amount).replace('0', str(destination), 1)
    return dict(instruction=instruction, vectors=initial, destination=destination,
                control=(sample % 16) << 22, status=(0, FPSR_DZC, FPSR_ALL)[sample % 3], expected=expected)


def cases():
    result = []
    for form in forms():
        for amount in range(form['first'], form['last'] + 1):
            destinations = (0, 1, 2, 31) if form['variable'] else (0, 1, 31)
            samples = range(16) if form['variable'] else (0, 1)
            for destination in destinations:
                for sample in samples:
                    result.append(make_case(form, amount, destination, sample))
    return result


def generate():
    OUT.mkdir(parents=True, exist_ok=True)
    sources = []
    all_cases = cases()
    for start in range(0, len(all_cases), CASES_PER_IMAGE):
        batch = all_cases[start:start + CASES_PER_IMAGE]
        path = OUT / f'neon_shift_{start // CASES_PER_IMAGE:02d}.S'
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:',
                 'uart_init', 'mov x17, #(3 << 20)', 'msr cpacr_el1, x17', 'isb']

        def constant(register, value):
            lines.append(f'movz {register}, #{value & 0xffff}')
            for shift in (16, 32, 48):
                lines.append(f'movk {register}, #{(value >> shift) & 0xffff}, lsl #{shift}')

        for item in batch:
            for register, (low, high) in item['vectors'].items():
                constant('x4', low)
                constant('x5', high)
                lines += [f'fmov d{register}, x4', f'fmov v{register}.d[1], x5']
            for register, value in (('x4', item['control']), ('x5', item['status']), ('x6', NZCV_NC)):
                constant(register, value)
            lines += ['msr fpcr, x4', 'msr fpsr, x5', 'msr nzcv, x6', item['instruction'],
                      f'eor v30.16b, v{item["destination"]}.16b, v31.16b']
            for register in (0, 1, 2, 31, 30):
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
