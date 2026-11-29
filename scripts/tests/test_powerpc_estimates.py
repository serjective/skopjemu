#!/usr/bin/env python3
import argparse
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import random
import struct
import subprocess

SEED = 750
# Independent A-form fixtures: frD3, frB4, reserved RA/frC0 and Rc0.
FRES = 0xec602030  # Primary59, XO24.
FRSQRTE = 0xfc602034  # Primary63, XO26.
SIGN = 1 << 63
FRACTION_BITS = 52
EXPONENT_BIAS = 1023
FRACTION_MASK = (1 << FRACTION_BITS) - 1
EXPONENT_SPECIAL = 2047
FRAME = struct.Struct(">38I32QI")  # PPCF oracle: status/instruction + CPU words, FPRs, FPSCR.
MEMORY_BYTES = 256  # Preserved scratch RAM in the PPCF protocol.
RECORD_BYTES = FRAME.size + MEMORY_BYTES
CASE_PC = 0x1000
INEXACT_ENABLE = 1 << 3  # FPSCR[XE], must not acquire XX/FEX from an estimate.
PRIOR_FRACTION_FLAGS = 3 << 17  # FR/FI: undefined after estimates; chosen value is zero.
POSITIVE_NORMAL = 4 << 12  # FPRF C/FL/FG/FE/FU.
NEGATIVE_NORMAL = 8 << 12


def finite_value(bits):
    exponent = (bits >> FRACTION_BITS) & EXPONENT_SPECIAL
    assert exponent != EXPONENT_SPECIAL, f"non-finite result {bits:#x}"
    fraction = bits & FRACTION_MASK
    significand = fraction if exponent == 0 else (1 << FRACTION_BITS) | fraction
    scale = (1 if exponent == 0 else exponent) - EXPONENT_BIAS - FRACTION_BITS
    value = Fraction(significand << scale) if scale >= 0 else Fraction(significand, 1 << -scale)
    return -value if bits & SIGN else value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    summary_path = args.output / "summary.json"
    summary_path.unlink(missing_ok=True)
    randomizer = random.Random(SEED)
    inputs = []
    # Every normal binary64 exponent, plus every possible leading subnormal
    # fraction bit. All reciprocal roots are normal positive binary64 results.
    for exponent in range(1, EXPONENT_SPECIAL):
        inputs.append((FRSQRTE, (exponent << FRACTION_BITS) | randomizer.getrandbits(FRACTION_BITS)))
    inputs.extend((FRSQRTE, 1 << bit) for bit in range(FRACTION_BITS))
    # Fres inputs span exponents -127..125, whose reciprocals are within the
    # normal binary32 range, so the 1/256 relative bound is applicable without
    # exceptional-result/denormal quantization qualifications. Check both signs.
    for exponent in range(EXPONENT_BIAS - 127, EXPONENT_BIAS + 126):
        magnitude = (exponent << FRACTION_BITS) | randomizer.getrandbits(FRACTION_BITS)
        inputs.extend(((FRES, magnitude), (FRES, SIGN | magnitude)))
    fixtures = [(word, operand, mode) for word, operand in inputs for mode in range(4)]
    payload = bytearray(b"PPCF" + struct.pack(">I", len(fixtures)))
    memory = bytes(range(MEMORY_BYTES))
    for word, operand, mode in fixtures:
        cpu = [word, CASE_PC, 0x12345678, 0, 0, 0] + [0] * 32
        fprs = [0] * 32
        fprs[4] = operand
        payload.extend(FRAME.pack(*cpu, *fprs, mode | INEXACT_ENABLE | PRIOR_FRACTION_FLAGS))
        payload.extend(memory)
    process = subprocess.run([str(args.binary.resolve())], input=payload, capture_output=True, timeout=120)
    assert process.returncode == 0 and len(process.stdout) == len(fixtures) * RECORD_BYTES, (
        process.returncode, len(process.stdout), process.stderr)
    # For a positive estimate r of 1/sqrt(x), relative error <=1/32 is
    # equivalent to (31/32)^2 <= r*r*x <= (33/32)^2. This needs no approximate
    # host square root or agreement with the emulator's rounding algorithm.
    lower_root_bound = Fraction(31, 32) ** 2
    upper_root_bound = Fraction(33, 32) ** 2
    for index, (word, operand, mode) in enumerate(fixtures):
        offset = index * RECORD_BYTES
        record = FRAME.unpack_from(process.stdout, offset)
        assert record[:6] == (0, CASE_PC + 4, 0x12345678, 0, 0, 0), (index, record[:6])
        assert record[6:38] == (0,) * 32
        fprs = record[38:70]
        expected_other_fprs = [0] * 32
        expected_other_fprs[3] = fprs[3]
        expected_other_fprs[4] = operand
        assert tuple(expected_other_fprs) == fprs, index
        value = finite_value(operand)
        result = finite_value(fprs[3])
        if word == FRES:
            assert result * value > 0 and abs(result * value - 1) <= Fraction(1, 256), (index, hex(operand), hex(fprs[3]))
            # Every chosen fres result is an expanded binary32 normal.
            assert fprs[3] & ((1 << 29) - 1) == 0, index
        else:
            assert result > 0 and lower_root_bound <= result * result * value <= upper_root_bound, (index, hex(operand), hex(fprs[3]))
        classification = NEGATIVE_NORMAL if operand & SIGN else POSITIVE_NORMAL
        assert record[-1] == (mode | INEXACT_ENABLE | classification), (index, hex(record[-1]))
        assert process.stdout[offset + FRAME.size:offset + RECORD_BYTES] == memory, index
    summary = {"cases": len(fixtures), "seed": SEED, "matched": True,
               "reciprocal_relative_bound": "1/256", "reciprocal_root_relative_bound": "1/32",
               "expectations": "exact rational inequalities; no host floating-point reference",
               "fixture_sha256": hashlib.sha256(payload).hexdigest()}
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"{len(fixtures)} PowerPC estimate accuracy/state cases passed exact rational bounds")


if __name__ == "__main__":
    main()
