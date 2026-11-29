#!/usr/bin/env python3
"""Tiny transcendental inputs retain signed perturbations below the extended rounding bits."""
from decimal import Decimal, localcontext, ROUND_HALF_EVEN
from pathlib import Path
import random
import generate_x86_logarithm_vectors as extended
from generate_x86_exponential_vectors import rounded

D = Decimal
I, B, S = extended.INTEGER, extended.BIAS, extended.SIGN
OPCODES = {'sin': 0xfe, 'cos': 0xff, 'tan': 0xf2, 'sincos': 0xfb, 'atan': 0xf3, 'log1p': 0xf9}


def atan(x):
    if abs(x) < D('1e-60'):
        return x * (1 - D('1e-100'))
    # Four half-angle reductions give rapid convergence without the CPU's
    # pi/4 transformation. Decimal sqrt retains 160 significant digits.
    reduced = x
    for _ in range(4):
        reduced = reduced / (1 + (1 + reduced * reduced).sqrt())
    term = result = reduced
    for k in range(1, 1024):
        term *= -reduced * reduced
        following = result + term / (2 * k + 1)
        if following == result:
            return result * 16
        result = following
    raise AssertionError('atan did not converge')


def sincos(x, pi):
    if not x:
        return x, D(1)
    if abs(x) < D('1e-60'):
        return x * (1 - D('1e-100')), 1 - D('1e-100')
    reduced = x - (x / (2*pi)).to_integral_value(rounding=ROUND_HALF_EVEN) * (2*pi)
    sine_term, cosine_term = reduced, D(1)
    sine, cosine = sine_term, cosine_term
    for k in range(1, 1024):
        sine_term *= -reduced*reduced / ((2*k)*(2*k+1))
        cosine_term *= -reduced*reduced / ((2*k-1)*(2*k))
        following = sine+sine_term, cosine+cosine_term
        if following == (sine, cosine):
            return following
        sine, cosine = following
    raise AssertionError('sincos did not converge')


def examples():
    result = []
    with localcontext() as context:
        context.prec = 160
        pi = 16*atan(D(1)/5) - 4*atan(D(1)/239)
        inputs = [(0, 0), (I, B), (I, B-1), (0xc90fdaa22168c235, B),
                  (0xc90fdaa22168c234, B-1), (0xc90fdaa22168c235, B-1),
                  (I, B+62), (2*I-1, B+62), (I, B-80), (I, B-81),
                  (I, B-1000), (I, 1), (1, 0)]
        rng = random.Random(0x387)  # Reproducible extended inputs, not host doubles.
        inputs += [(rng.randrange(I, 2*I), B+rng.randrange(-12, 13)) for _ in range(8)]
        for operation in ('sin', 'cos', 'tan', 'sincos'):
            for index, (sig, exp) in enumerate(inputs):
                for negative in (False, True):
                    enc = exp | (S if negative else 0)
                    x = extended.value(sig, enc)
                    if not sig and negative:
                        x = D('-0')
                    sine, cosine = sincos(x, pi)
                    tangent = x*(1+D('1e-100')) if 0 < abs(x) < D('1e-60') else sine/cosine
                    value = {'sin': sine, 'cos': cosine, 'tan': tangent, 'sincos': sine}[operation]
                    # Cover all rounding controls across inputs without making
                    # every mode/backend component suite excessively expensive.
                    for rc in ((0,1,2,3) if index in (0,8,10,12) else (index%4,)):
                        result.append(dict(operation=operation, x_significand=sig, x_exponent=enc,
                                           y_significand=I, y_exponent=B, rounding=rc,
                                           output=rounded(value, rc)[:2], second=rounded(cosine,rc)[:2]))
        pairs = [(I,B,I,B), (I,B,3<<62,B), (I,B+1000,I,B), (I,B,I,B+1000),
                 (I,B,I,B-40), (I,B,I,B-80), (I,B,3<<62,B-64),
                 (I,1,1,0), (1,0,I,1), (I,0x7ffe,1,0), (1,0,I,0x7ffe)]
        for xs,xe,ys,ye in pairs:
            for xn,yn in ((False,False),(True,False),(False,True),(True,True)):
                x, y = extended.value(xs,xe), extended.value(ys,ye)
                angle = atan(y/x) if y <= x else pi/2-atan(x/y)
                if xn: angle = pi-angle
                if yn: angle = -angle
                for rc in range(4):
                    result.append(dict(operation='atan',x_significand=xs,x_exponent=xe|(S if xn else 0),
                                       y_significand=ys,y_exponent=ye|(S if yn else 0),rounding=rc,
                                       output=rounded(angle,rc)[:2],second=(0,0)))
        for sig,exp in [(I,B-2),(0x95f619980c4336f7,B-2),(I,B-80),(I,B-81),(I,B-1000),(1,0)]:
            for negative in (False,True):
                enc = exp|(S if negative else 0)
                x = extended.value(sig,enc)
                logarithm = x / D(2).ln() if abs(x)<D('1e-60') else (1+x).ln()/D(2).ln()
                for rc in range(4):
                    result.append(dict(operation='log1p',x_significand=sig,x_exponent=enc,
                                       y_significand=3<<62,y_exponent=B,rounding=rc,
                                       output=rounded(logarithm*D('1.5'),rc)[:2],second=(0,0)))
    return result


def main():
    cases = examples()
    fields = ['opcode','x_significand','x_exponent','y_significand','y_exponent','rounding',
              'significand','exponent','second_significand','second_exponent']
    lines = ['// Generated by scripts/generators/generate_x86_transcendental_vectors.py at 160 Decimal digits.',
             '// Opcodes are the second byte of D9 xx; operands/results are raw extended encodings.',
             'public struct Vector {']
    lines += [f'    public let {field}: u64' for field in fields]
    lines += ['}', f'public func examples() -> [Vector;{len(cases)}] {{', '    return [']
    for case in cases:
        values = [OPCODES[case['operation']],*[case[key] for key in fields[1:6]],*case['output'],*case['second']]
        lines += ['        Vector('+','.join(f'{key}: 0x{value:x}' for key,value in zip(fields,values))+'),']
    lines += ['    ]','}','']
    (Path(__file__).resolve().parents[2]/'tests/support/x86_transcendental_vectors.yugo').write_text('\n'.join(lines))
    print(f'Generated {len(cases)} numerical cases')


if __name__ == '__main__':
    main()
