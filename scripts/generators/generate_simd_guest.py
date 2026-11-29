#!/usr/bin/env python3
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'build/guests'


def forms():
    result = []
    small = ('8b', '16b', '4h', '8h', '2s', '4s')
    all_lanes = (*small, '2d')
    for op in ('shadd', 'uhadd', 'srhadd', 'urhadd', 'shsub', 'uhsub', 'smax', 'umax', 'smin', 'umin',
               'sabd', 'uabd', 'saba', 'uaba', 'mla', 'mls', 'mul', 'smaxp', 'umaxp', 'sminp', 'uminp'):
        result += [f'{op} v0.{a}, v1.{a}, v2.{a}' for a in small]
    for op in ('sqadd', 'uqadd', 'sqsub', 'uqsub', 'cmgt', 'cmhi', 'cmge', 'cmhs', 'sshl', 'ushl',
               'sqshl', 'uqshl', 'srshl', 'urshl', 'sqrshl', 'uqrshl', 'add', 'sub', 'cmtst', 'cmeq', 'addp'):
        result += [f'{op} v0.{a}, v1.{a}, v2.{a}' for a in all_lanes]
    for op in ('and', 'bic', 'orr', 'orn', 'eor', 'bsl', 'bit', 'bif', 'pmul'):
        result += [f'{op} v0.{a}, v1.{a}, v2.{a}' for a in ('8b', '16b')]
    for op in ('sqdmulh', 'sqrdmulh'):
        result += [f'{op} v0.{a}, v1.{a}, v2.{a}' for a in ('4h', '8h', '2s', '4s')]
    for op in ('sqadd', 'uqadd', 'sqsub', 'uqsub', 'sqshl', 'uqshl', 'sqrshl', 'uqrshl'):
        result += [f'{op} {a}0, {a}1, {a}2' for a in ('b', 'h', 's', 'd')]
    for op in ('cmgt', 'cmhi', 'cmge', 'cmhs', 'sshl', 'ushl', 'srshl', 'urshl', 'add', 'sub', 'cmtst', 'cmeq'):
        result += [f'{op} d0, d1, d2']
    for op in ('sqdmulh', 'sqrdmulh'):
        result += [f'{op} {a}0, {a}1, {a}2' for a in ('h', 's')]
    for op in ('saddl', 'uaddl', 'ssubl', 'usubl', 'sabal', 'uabal', 'sabdl', 'uabdl',
               'smlal', 'umlal', 'smlsl', 'umlsl', 'smull', 'umull', 'sqdmlal', 'sqdmlsl', 'sqdmull', 'pmull'):
        for small_a, large_a in (('8b', '8h'), ('4h', '4s'), ('2s', '2d')):
            if op.startswith('sqd') and small_a == '8b' or op == 'pmull' and small_a != '8b':
                continue
            for high in (False, True):
                source = str(int(small_a[:-1]) * (2 if high else 1)) + small_a[-1]
                result.append(f'{op}{"2" if high else ""} v0.{large_a}, v1.{source}, v2.{source}')
    for op in ('saddw', 'uaddw', 'ssubw', 'usubw'):
        for narrow, wide in (('8b', '8h'), ('4h', '4s'), ('2s', '2d')):
            result += [f'{op} v0.{wide}, v1.{wide}, v2.{narrow}',
                       f'{op}2 v0.{wide}, v1.{wide}, v2.{int(narrow[:-1])*2}{narrow[-1]}']
    for op in ('addhn', 'raddhn', 'subhn', 'rsubhn'):
        for narrow, wide in (('8b', '8h'), ('4h', '4s'), ('2s', '2d')):
            result += [f'{op} v0.{narrow}, v1.{wide}, v2.{wide}',
                       f'{op}2 v0.{int(narrow[:-1])*2}{narrow[-1]}, v1.{wide}, v2.{wide}']
    for op in ('sqdmlal', 'sqdmlsl', 'sqdmull'):
        result += [f'{op} s0, h1, h2', f'{op} d0, s1, s2']
    for op in ('saddlp', 'uaddlp', 'sadalp', 'uadalp'):
        for narrow in small:
            next_size = {'b': 'h', 'h': 's', 's': 'd'}[narrow[-1]]
            result.append(f'{op} v0.{int(narrow[:-1])//2}{next_size}, v1.{narrow}')
    for op in ('suqadd', 'usqadd', 'sqabs', 'sqneg', 'abs', 'neg'):
        result += [f'{op} v0.{a}, v1.{a}' for a in all_lanes]
        result += [f'{op} {a}0, {a}1' for a in (('b', 'h', 's', 'd') if op not in ('abs', 'neg') else ('d',))]
    for op in ('cmgt', 'cmge', 'cmeq', 'cmle', 'cmlt'):
        result += [f'{op} v0.{a}, v1.{a}, #0' for a in all_lanes] + [f'{op} d0, d1, #0']
    for op in ('cls', 'clz'):
        result += [f'{op} v0.{a}, v1.{a}' for a in small]
    for op in ('cnt', 'not', 'rbit', 'rev16', 'rev32', 'rev64'):
        arrangements = ('8b', '16b') + (('4h', '8h') if op in ('rev32', 'rev64') else ()) + (('2s', '4s') if op == 'rev64' else ())
        result += [f'{op} v0.{a}, v1.{a}' for a in arrangements]
    for op in ('xtn', 'sqxtn', 'uqxtn', 'sqxtun'):
        for narrow, wide in (('8b', '8h'), ('4h', '4s'), ('2s', '2d')):
            result += [f'{op} v0.{narrow}, v1.{wide}', f'{op}2 v0.{int(narrow[:-1])*2}{narrow[-1]}, v1.{wide}']
        if op != 'xtn':
            result += [f'{op} {a}0, {b}1' for a, b in (('b', 'h'), ('h', 's'), ('s', 'd'))]
    for op in ('saddlv', 'uaddlv', 'smaxv', 'umaxv', 'sminv', 'uminv', 'addv'):
        for a in ('8b', '16b', '4h', '8h', '4s'):
            dest = {'b': 'h', 'h': 's', 's': 'd'}[a[-1]] if op.endswith('lv') else a[-1]
            result.append(f'{op} {dest}0, v1.{a}')
    result.append('addp d0, v1.2d')
    for op in ('sshr', 'ushr', 'ssra', 'usra', 'srshr', 'urshr', 'srsra', 'ursra', 'sri', 'shl', 'sli', 'sqshl', 'uqshl', 'sqshlu'):
        for a in all_lanes:
            width = {'b': 8, 'h': 16, 's': 32, 'd': 64}[a[-1]]
            left = op in ('shl', 'sli', 'sqshl', 'uqshl', 'sqshlu')
            for amount in ((0, width - 1) if left else (1, width)):
                result.append(f'{op} v0.{a}, v1.{a}, #{amount}')
                if a == '2d' or op in ('sqshl', 'uqshl', 'sqshlu') and a in ('8b', '4h', '2s'):
                    result.append(f'{op} {a[-1]}0, {a[-1]}1, #{amount}')
    for op in ('shrn', 'rshrn', 'sqshrn', 'uqshrn', 'sqrshrn', 'uqrshrn', 'sqshrun', 'sqrshrun'):
        for narrow, wide in (('8b', '8h'), ('4h', '4s'), ('2s', '2d')):
            result += [f'{op} v0.{narrow}, v1.{wide}, #3', f'{op}2 v0.{int(narrow[:-1])*2}{narrow[-1]}, v1.{wide}, #3']
            if op not in ('shrn', 'rshrn'):
                result.append(f'{op} {narrow[-1]}0, {wide[-1]}1, #3')
    for op in ('sshll', 'ushll', 'shll'):
        for narrow, wide in (('8b', '8h'), ('4h', '4s'), ('2s', '2d')):
            amount = {'b': 8, 'h': 16, 's': 32}[narrow[-1]] if op == 'shll' else 3
            result += [f'{op} v0.{wide}, v1.{narrow}, #{amount}', f'{op}2 v0.{wide}, v1.{int(narrow[:-1])*2}{narrow[-1]}, #{amount}']
    for op in ('zip1', 'zip2', 'uzp1', 'uzp2', 'trn1', 'trn2'):
        result += [f'{op} v0.{a}, v1.{a}, v2.{a}' for a in all_lanes]
    for a in ('8b', '16b'):
        result += [f'ext v0.{a}, v1.{a}, v2.{a}, #{index}' for index in (0, int(a[:-1]) - 1)]
        for count in range(1, 5):
            table = ', '.join(f'v{r}.16b' for r in range(1, count + 1))
            result += [f'{op} v0.{a}, {{{table}}}, v5.{a}' for op in ('tbl', 'tbx')]
    for a in all_lanes:
        width = {'b': 8, 'h': 16, 's': 32, 'd': 64}[a[-1]]
        index = 128 // width - 1
        result += [f'dup v0.{a}, v1.{a[-1]}[{index}]', f'dup v0.{a}, {"x" if width == 64 else "w"}1']
    for width, a in ((8, 'b'), (16, 'h'), (32, 's'), (64, 'd')):
        index = 128 // width - 1
        result += [f'dup {a}0, v1.{a}[{index}]', f'ins v0.{a}[{index}], v1.{a}[0]',
                   f'ins v0.{a}[{index}], {"x" if width == 64 else "w"}1',
                   f'umov {"x" if width == 64 else "w"}0, v1.{a}[{index}]']
        if width < 64:
            result.append(f'smov x0, v1.{a}[{index}]')
        if width < 32:
            result.append(f'smov w0, v1.{a}[{index}]')
    for op in ('mla', 'mls', 'mul', 'sqdmulh', 'sqrdmulh', 'smlal', 'umlal', 'smlsl', 'umlsl', 'smull', 'umull', 'sqdmlal', 'sqdmlsl', 'sqdmull'):
        wide = op.endswith('l') and op not in ('mul',)
        for a, target in (('4h', '4s'), ('2s', '2d')):
            lane = 'h' if a.endswith('h') else 's'
            for high in (False, True):
                source = f'{int(a[:-1])*(2 if high else 1)}{lane}'
                result.append(f'{op}{"2" if wide and high else ""} v0.{target if wide else source}, v1.{source}, v2.{lane}[{7 if lane == "h" else 3}]')
            if op.startswith('sqd') or op == 'sqrdmulh':
                result.append(f'{op} {target[-1] if wide else lane}0, {lane}1, v2.{lane}[1]')
    for a in ('2s', '4s', '2d'):
        lane = a[-1]
        for op in ('fmaxnm', 'fminnm', 'fmax', 'fmin', 'fmaxnmp', 'fminnmp', 'fmaxp', 'fminp', 'faddp',
                   'fmla', 'fmls', 'fadd', 'fsub', 'fmul', 'fmulx', 'fcmeq', 'fcmge', 'fcmgt', 'facge', 'facgt', 'frecps', 'frsqrts', 'fdiv', 'fabd'):
            result.append(f'{op} v0.{a}, v1.{a}, v2.{a}')
        for op in ('fabs', 'fneg', 'fsqrt', 'frintn', 'frintm', 'frintp', 'frintz', 'frinta', 'frintx', 'frinti',
                   'fcvtns', 'fcvtnu', 'fcvtms', 'fcvtmu', 'fcvtps', 'fcvtpu', 'fcvtzs', 'fcvtzu', 'fcvtas', 'fcvtau',
                   'scvtf', 'ucvtf', 'frecpe', 'frsqrte'):
            result.append(f'{op} v0.{a}, v1.{a}')
        for op in ('fcmeq', 'fcmge', 'fcmgt', 'fcmle', 'fcmlt'):
            result.append(f'{op} v0.{a}, v1.{a}, #0.0')
        for op in ('scvtf', 'ucvtf', 'fcvtzs', 'fcvtzu'):
            result.append(f'{op} v0.{a}, v1.{a}, #17')
        for op in ('fmul', 'fmulx', 'fmla', 'fmls'):
            result.append(f'{op} v0.{a}, v1.{a}, v2.{lane}[{1 if lane == "d" else 3}]')
    for a in ('s', 'd'):
        for op in ('fmulx', 'fabd', 'fcmeq', 'fcmge', 'fcmgt', 'facge', 'facgt', 'frecps', 'frsqrts'):
            result.append(f'{op} {a}0, {a}1, {a}2')
        for op in ('fcvtns', 'fcvtnu', 'fcvtms', 'fcvtmu', 'fcvtps', 'fcvtpu', 'fcvtzs', 'fcvtzu', 'fcvtas', 'fcvtau', 'scvtf', 'ucvtf', 'frecpe', 'frsqrte', 'frecpx'):
            result.append(f'{op} {a}0, {a}1')
        for op in ('scvtf', 'ucvtf', 'fcvtzs', 'fcvtzu'):
            result.append(f'{op} {a}0, {a}1, #17')
        for op in ('fcmeq', 'fcmge', 'fcmgt', 'fcmle', 'fcmlt'):
            result.append(f'{op} {a}0, {a}1, #0.0')
        for op in ('faddp', 'fmaxp', 'fminp', 'fmaxnmp', 'fminnmp'):
            result.append(f'{op} {a}0, v1.2{a}')
        for op in ('fmul', 'fmulx', 'fmla', 'fmls'):
            result.append(f'{op} {a}0, {a}1, v2.{a}[1]')
    for op in ('fmaxv', 'fminv', 'fmaxnmv', 'fminnmv'):
        result.append(f'{op} s0, v1.4s')
    for op in ('urecpe', 'ursqrte'):
        result += [f'{op} v0.{a}, v1.{a}' for a in ('2s', '4s')]
    for narrow, wide in (('4h', '4s'), ('2s', '2d')):
        for high in (False, True):
            doubled = f'{int(narrow[:-1])*2}{narrow[-1]}'
            result += [f'fcvtn{"2" if high else ""} v0.{doubled if high else narrow}, v1.{wide}',
                       f'fcvtl{"2" if high else ""} v0.{wide}, v1.{doubled if high else narrow}']
    result += ['fcvtxn v0.2s, v1.2d', 'fcvtxn2 v0.4s, v1.2d', 'fcvtxn s0, d1']
    for a in ('2s', '4s', '4h', '8h'):
        width = 32 if a.endswith('s') else 16
        for op in ('movi', 'mvni', 'orr', 'bic'):
            for shift in range(0, width, 8):
                result.append(f'{op} v0.{a}, #165, lsl #{shift}')
        if width == 32:
            result += [f'{op} v0.{a}, #165, msl #{shift}' for op in ('movi', 'mvni') for shift in (8, 16)]
    result += ['movi v0.8b, #165', 'movi v0.16b, #165', 'movi d0, #0xff00ff00ff00ff00',
               'movi v0.2d, #0xff00ff00ff00ff00', 'fmov v0.2s, #1.5', 'fmov v0.4s, #1.5', 'fmov v0.2d, #1.5']
    assert len(result) == len(set(result)), 'duplicate instruction form'
    return result


def generate():
    rng = random.Random(8713)
    patterns = [0, (1 << 64) - 1, 0x8080808080808080, 0x7f7f7f7f7f7f7f7f,
                0x8000800080008000, 0x7fff7fff7fff7fff, 0x8000000080000000, 0x7fffffff7fffffff,
                0x8000000000000000, 0x7fffffffffffffff, 0x0101010101010101, 0x4040404040404040]
    fp_patterns = [0, 0x8000000080000000, 0x3f8000003f800000, 0x7f800000ff800000,
                   0x7fc000017f800001, 0x00000001007fffff, 0x3ff0000000000000, 0xbff0000000000000,
                   0x7ff0000000000000, 0x7ff8000000000001, 0x7ff0000000000001, 0x0010000000000000]
    cases = []
    for form in forms():
        choices = fp_patterns if form.startswith('f') else patterns
        for index in range(32 if form.startswith('fcvt') and 'h' in form else 16):
            vectors = [[choices[(index + reg * 3) % len(choices)] if index < 12 else rng.getrandbits(64),
                        choices[(index + reg * 3 + 1) % len(choices)] if index < 12 else rng.getrandbits(64)] for reg in range(6)]
            cases.append(dict(instruction=form, vectors=vectors, control=index << 22))
    OUT.mkdir(parents=True, exist_ok=True)
    paths = []
    for batch in range((len(cases) + 999) // 1000):
        selected = cases[batch*1000:(batch+1)*1000]
        lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:', 'uart_init',
                 'mov x17, #0x300000', 'msr cpacr_el1, x17', 'isb']  # CPACR_EL1.FPEN=11

        def constant(reg, value):
            lines.append(f'movz {reg}, #{value & 65535}')
            for shift in (16, 32, 48):
                lines.append(f'movk {reg}, #{(value >> shift) & 65535}, lsl #{shift}')

        for case in selected:
            constant('x4', case['control'])
            lines += ['msr fpcr, x4', 'msr fpsr, xzr']
            for reg, (low, high) in enumerate(case['vectors']):
                constant('x1', low)
                constant('x2', high)
                lines += [f'fmov d{reg}, x1', f'fmov v{reg}.d[1], x2']
            constant('x1', case['vectors'][1][0])
            lines += ['mov x0, xzr', case['instruction'], 'fmov x5, d0', 'fmov x6, v0.d[1]', 'mrs x7, fpsr', 'bl record']
        lines += ['off', 'record:']
        for reg in ('x0', 'x5', 'x6', 'x7'):
            lines.append(f'mov x9, {reg}')
            for _ in range(8):
                lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
        lines += ['ret']
        path = OUT / f'simd_{batch:02}.S'
        path.write_text('\n'.join(lines) + '\n')
        path.with_suffix('.json').write_text(json.dumps(selected) + '\n')
        paths.append(path)
    return paths


if __name__ == '__main__':
    for path in generate():
        print(path)
