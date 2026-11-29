#!/usr/bin/env python3
import json
from pathlib import Path
import random

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build/guests"


def generate():
    rng = random.Random(67)  # Fixed arbitrary seed: failures reproduce across both backends.
    forms = []
    for reg in ("w", "x"):
        for op in ("adc", "adcs", "sbc", "sbcs", "udiv", "sdiv", "lslv", "lsrv", "asrv", "rorv"):
            forms.append(f"{op} {reg}0, {reg}1, {reg}2")
        for op in ("rbit", "rev16", "rev", "clz", "cls"):
            forms.append(f"{op} {reg}0, {reg}1")
        for op in ("madd", "msub"):
            forms.append(f"{op} {reg}0, {reg}1, {reg}2, {reg}3")
        for op in ("add", "adds", "sub", "subs"):
            for ext in ("uxtb", "uxth", "uxtw", "sxtb", "sxth", "sxtw"):
                forms.append(f"{op} {reg}0, {reg}1, w2, {ext} #4")
        for op in ("ccmp", "ccmn"):
            for cond in ("eq", "ne", "cs", "cc", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt", "gt", "le", "al", "nv"):
                # False-condition NZCV=0101/1010; imm5=31 exercises its maximum.
                forms.append(f"{op} {reg}1, {reg}2, #5, {cond}")
                forms.append(f"{op} {reg}1, #31, #10, {cond}")
    forms += ["rev32 x0, x1", "umulh x0, x1, x2", "smulh x0, x1, x2"]
    for op in ("smaddl", "smsubl", "umaddl", "umsubl"):
        forms.append(f"{op} x0, w1, w2, x3")
    for op in ("add", "adds", "sub", "subs"):
        forms += [f"{op} x0, x1, x2, uxtx #4", f"{op} x0, x1, x2, sxtx #4"]
    # Unsigned maxima, signed extrema, sign-extended INT32_MIN, and UINT32_MAX.
    # Their matching divisors include zero and -1 to exercise A64 division edges.
    edges = [0, 1, 0xffffffffffffffff, 0x8000000000000000, 0x7fffffffffffffff,
             0xffffffff80000000, 0x7fffffff, 0xffffffff]
    cases = []
    for form in forms:
        # Sixteen runs cover every NZCV nibble at PSTATE[31:28].
        for index in range(16):
            a = edges[index] if index < 8 else rng.getrandbits(64)
            b = [0, 1, 0xffffffffffffffff, 0xffffffffffffffff, 1, 0xffffffffffffffff, 1, 32][index] if index < 8 else rng.getrandbits(64)
            cases.append({"instruction": form, "a": a, "b": b,
                          "c": rng.getrandbits(64), "nzcv": index << 28})
    # Output stays below the session's bounded queue even if the consumer is delayed.
    assert len(cases) * 16 < 65536  # two little-endian u64s: result and NZCV
    lines = ['.include "common.inc"', '.section .text.start,"ax"', '.global _start', '_start:', 'uart_init']
    # MOVZ/MOVK construct each u64 from four independent imm16 lanes.
    def constant(reg, value):
        lines.append(f"movz {reg}, #{value & 65535}")
        for shift in (16, 32, 48):
            lines.append(f"movk {reg}, #{(value >> shift) & 65535}, lsl #{shift}")
    for index, case in enumerate(cases):
        for reg, value in (("x0", 67), ("x1", case["a"]), ("x2", case["b"]), ("x3", case["c"]), ("x4", case["nzcv"])):
            constant(reg, value)
        lines += ['msr NZCV, x4', f'case_{index}:', case['instruction'], 'mrs x4, NZCV', 'bl record']
    lines += ['off', 'record:']
    for reg in ("x0", "x4"):
        lines.append(f'mov x9, {reg}')
        for _ in range(8):
            lines += ['strb w9, [x10]', 'lsr x9, x9, #8']
    lines += ['ret']
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / 'isa.S').write_text('\n'.join(lines) + '\n')
    (OUT / 'isa-cases.json').write_text(json.dumps(cases, indent=2) + '\n')
    return OUT / 'isa.S'


if __name__ == '__main__':
    print(generate())
