#!/usr/bin/env python3
import json
import random
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'


def generate():
    forms = []
    for reg in ('s', 'd'):
        for op in ('fmul', 'fdiv', 'fadd', 'fsub', 'fmax', 'fmin', 'fmaxnm', 'fminnm', 'fnmul'):
            forms.append(f'{op} {reg}0, {reg}1, {reg}2')
        for op in ('fmov', 'fabs', 'fneg', 'fsqrt', 'frintn', 'frintp', 'frintm', 'frintz', 'frinta', 'frintx', 'frinti'):
            forms.append(f'{op} {reg}0, {reg}1')
        for op in ('fmadd', 'fmsub', 'fnmadd', 'fnmsub'):
            forms.append(f'{op} {reg}0, {reg}1, {reg}2, {reg}3')
        for op in ('fcmp', 'fcmpe'):
            forms += [f'{op} {reg}1, {reg}2', f'{op} {reg}1, #0.0']
        forms += [f'fcsel {reg}0, {reg}1, {reg}2, gt', f'fccmp {reg}1, {reg}2, #5, eq', f'fccmpe {reg}1, {reg}2, #10, ne', f'fmov {reg}0, #1.5']
        for gp in ('w', 'x'):
            for op in ('fcvtns', 'fcvtnu', 'fcvtas', 'fcvtau', 'fcvtps', 'fcvtpu', 'fcvtms', 'fcvtmu', 'fcvtzs', 'fcvtzu'):
                forms.append(f'{op} {gp}0, {reg}1')
            for op in ('scvtf', 'ucvtf'):
                forms += [f'{op} {reg}0, {gp}1', f'{op} {reg}0, {gp}1, #17']
            forms += [f'fcvtzs {gp}0, {reg}1, #17', f'fcvtzu {gp}0, {reg}1, #17']
    forms += ['fcvt s0, d1', 'fcvt d0, s1', 'fcvt h0, s1', 'fcvt h0, d1', 'fcvt s0, h1', 'fcvt d0, h1',
              'fmov w0, s1', 'fmov x0, d1', 'fmov s0, w1', 'fmov d0, x1', 'fmov x0, v1.d[1]', 'fmov v0.d[1], x1']
    edges = [0, 0x8000000000000000, 0x3ff0000000000000, 0xbff0000000000000,
             0x7ff0000000000000, 0x7ff8000000000001, 0x7ff0000000000001,
             0x000fffffffffffff, 0x0010000000000000, 0x7fefffffffffffff]
    rng = random.Random(67)
    cases = []
    lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:', 'uart_init',
             'mov x17, #0x300000', 'msr cpacr_el1, x17', 'isb']  # CPACR_EL1.FPEN[21:20]=11

    def constant(register, value):
        lines.append(f'movz {register}, #{value & 65535}')
        for shift in (16, 32, 48):
            lines.append(f'movk {register}, #{(value >> shift) & 65535}, lsl #{shift}')

    for form in forms:
        # Eight settings select all rounding modes and both FZ/DN values over
        # successive forms, with deterministic random and exponent-boundary bits.
        for index in range(8):
            a = edges[(index + len(cases)) % len(edges)] if index < 4 else rng.getrandbits(64)
            b = edges[(index + 3) % len(edges)] if index < 4 else rng.getrandbits(64)
            c = edges[(index + 5) % len(edges)] if index < 4 else rng.getrandbits(64)
            if 's1' in form:
                single = [0, 0x80000000, 0x3f800000, 0xbf800000, 0x7f800000, 0x7fc12345, 0x7f812345, 1]
                a = single[index] if index < 6 else a & 0xffffffff
                b &= 0xffffffff
                c &= 0xffffffff
            # Include FPCR.AHP[26] for the baseline half conversions as well
            # as RMode[23:22], FZ[24], and DN[25].
            control = ((index + len(cases) // 8) % 32) << 22
            cases.append(dict(instruction=form, a=a, b=b, c=c, control=control, nzcv=index << 28))
            for reg, value in (('x0', 0), ('x1', a), ('x2', b), ('x3', c), ('x4', control)):
                constant(reg, value)
            lines += ['msr fpcr, x4', 'msr fpsr, xzr', 'fmov d1, x1', 'fmov d2, x2', 'fmov d3, x3',
                      'fmov d0, xzr', 'fmov v0.d[1], x1', 'fmov v1.d[1], x3']
            constant('x4', index << 28)
            lines += ['msr nzcv, x4', form, 'fmov x5, d0', 'fmov x6, v0.d[1]', 'mrs x7, fpsr', 'mrs x8, nzcv', 'bl record']
    lines += ['off', 'record:']
    for reg in ('x0', 'x5', 'x6', 'x7', 'x8'):
        lines.append(f'mov x9, {reg}')
        for _ in range(8):
            lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
    lines += ['ret']
    assert len(cases) * 40 < 65536  # five u64 results fit the bounded serial queue
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / 'fp.S').write_text('\n'.join(lines) + '\n')
    (OUT / 'fp-cases.json').write_text(json.dumps(cases, indent=2) + '\n')
    return OUT / 'fp.S'

if __name__ == '__main__':
    print(generate())
