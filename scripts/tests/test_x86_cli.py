#!/usr/bin/env python3
"""Synthetic x86 launcher acceptance; no PC/OS compatibility is implied."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    with tempfile.TemporaryDirectory(prefix="skopjemu-x86-") as temporary:
        image = Path(temporary) / "fixture.bin"
        # MOV AL,0; OUT 0xe9,AL; MOV AL,0xff; OUT 0xe9,AL; HLT.
        # Include NUL and a non-UTF8 byte to verify byte-transparent stdout.
        image.write_bytes(bytes.fromhex("b000e6e9b0ffe6e9f4"))
        for bits in (16, 32, 64):
            for backend in ("interp", "jit"):
                command = [binary, "--image", str(image), "--mode", str(bits), "--backend", backend, "--jit-stats"]
                result = subprocess.run(command, capture_output=True, timeout=15)
                assert result.returncode == 0, result.stderr
                assert result.stdout == b"\0\xff", result.stdout
                report = json.loads(result.stderr)
                assert report["retired"] == 5 and report["attempts"] == 5, report
                if backend == "jit":
                    assert report["native"] == 2 and report["fallback"] == 1, report
                    assert report["port_helpers"] == 2, report
        # MOV EDX,debugcon; MOV EDI,scratch; MOV ECX,3; REP INSB;
        # MOV ESI,scratch; MOV ECX,3; REP OUTSB; XOR EAX,EAX; OUT exit,EAX.
        # Each REP element consumes one attempt, with one retirement per REP.
        # Scratch (0x6000) is separate from the image at 2 MiB and the stack.
        image.write_bytes(bytes.fromhex("bae9000000bf00600000b903000000f36c"
                                        "be00600000b903000000f36e31c0e7f4"))
        for bits in (32, 64):
            for budget in range(1, 14):
                reports = {}
                for backend in ("interp", "jit"):
                    result = subprocess.run([binary, "--image", str(image), "--mode", str(bits),
                                             "--backend", backend, "--jit-fallback", "error", "--jit-stats",
                                             "--max-instructions", str(budget)], capture_output=True, timeout=15)
                    assert result.returncode == (0 if budget == 13 else 124), result
                    # Output elements are attempts 9, 10 and 11.
                    assert result.stdout == b"\xe9" * min(3, max(0, budget - 8)), result
                    reports[backend] = json.loads(result.stderr)
                    assert reports[backend]["attempts"] == budget, reports
                for key in ("pc", "rax", "rcx", "rflags", "attempts", "retired"):
                    assert reports["interp"][key] == reports["jit"][key], reports
                assert reports["jit"]["fallback"] == 0, reports
                if budget == 13:
                    assert reports["jit"]["retired"] == 9 and reports["jit"]["native"] == 6, reports
                    assert reports["jit"]["port_helpers"] == 7, reports
        image.write_bytes(bytes.fromhex("ebfe"))  # JMP $: one bounded instruction.
        result = subprocess.run([binary, "--image", str(image), "--backend", "jit", "--jit-fallback", "error",
                                 "--max-instructions", "19", "--jit-stats"], capture_output=True, timeout=15)
        assert result.returncode == 124 and not result.stdout, result
        report = json.loads(result.stderr)
        assert report["retired"] == 19 and report["native"] == 19 and report["fallback"] == 0, report
        # Cross the runner's normal slice boundary and stop in the middle of a
        # three-instruction native block. Neither larger slices nor linked code
        # may round the requested attempt budget upward.
        image.write_bytes(bytes.fromhex("83c00183c301ebf8"))  # ADD EAX,1; ADD EBX,1; JMP back.
        for backend in ("interp", "jit"):
            result = subprocess.run([binary, "--image", str(image), "--backend", backend,
                                     "--max-instructions", "20003", "--jit-stats"], capture_output=True, timeout=15)
            report = json.loads(result.stderr)
            assert result.returncode == 124 and report["retired"] == 20003 and report["attempts"] == 20003, report
            assert report["rax"] == 6668, report
            if backend == "jit":
                assert report["native_entries"] < 20 and report["budget_tails"] > 0, report
        # Host timeout remains bounded for both engines even when the instruction
        # limit is effectively unreachable. subprocess supplies the outer bound.
        for backend in ("interp", "jit"):
            result = subprocess.run([binary, "--image", str(image), "--backend", backend,
                                     "--max-instructions", "999999999999", "--timeout-ms", "1"],
                                    capture_output=True, timeout=5)
            assert result.returncode == 124, result
        image.write_bytes(bytes.fromhex("f4"))
        result = subprocess.run([binary, "--image", str(image), "--backend", "jit", "--jit-fallback", "error"],
                                capture_output=True, timeout=15)
        assert result.returncode == 1 and b"requires interpreter fallback" in result.stderr, result
        image.write_bytes(bytes.fromhex("0f0b"))  # UD2 without an installed IDT.
        for backend in ("interp", "jit"):
            for policy in ("exit", "deliver"):
                result = subprocess.run([binary, "--image", str(image), "--backend", backend,
                                         "--exceptions", policy, "--jit-stats"], capture_output=True, timeout=15)
                assert result.returncode == 1 and not result.stdout, result
                report = json.loads(result.stderr.splitlines()[-1])
                assert report["attempts"] == 1 and report["retired"] == 0, report
                assert report["shutdown"] == (policy == "deliver"), report
                assert (b"CPU shutdown" in result.stderr) == (policy == "deliver"), result.stderr
        image.write_bytes(b"")
        assert subprocess.run([binary, "--image", str(image)], capture_output=True, timeout=15).returncode == 1
        for arguments in (("--mode", "8"), ("--backend", "hvf"), ("--kernel", "image"), ("--max-instructions", "0"),
                          ("--exceptions", "ignore")):
            result = subprocess.run([binary, "--image", str(image), *arguments], capture_output=True, timeout=15)
            assert result.returncode == 2, (arguments, result)
    print("x86 CLI: 16-bit interpreter and 32/64-bit interpreter/JIT output, budgets, strict fallback and option rejection passed")


if __name__ == "__main__":
    main()
