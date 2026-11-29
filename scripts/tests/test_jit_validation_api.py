#!/usr/bin/env python3
"""Check that safe callers cannot forge, mutate, or reuse an IR certificate."""

import argparse
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
PRELUDE = """import jit.ir as jit_ir
import jit.aarch64 as jit_aarch64
func main() -> Int {
    var source = jit_ir.program()
    let _ = source.constant(42)
    guard case .ok(let checked) = jit_ir.validate_owned(consume source, state_bytes: 8) else { return 1 }
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True)
    parser.add_argument("--modules", type=Path, required=True)
    args = parser.parse_args()
    # Compile the positive control first so setup/import failures cannot count
    # as successful negative tests. Diagnostic fragments identify each rule.
    cases = (
        ("read", "let view = checked.program()\n    let _ = view.pointee.nodes.count()", None),
        ("forge", "let _ = jit_ir.ValidatedProgram(program_: jit_ir.program(), state_bytes_: 8)", r"private"),
        ("mutate", "let view = checked.program()\n    view.pointee.nodes.clear()", r"read.only|mutable|mutat"),
        ("reuse", "let _ = jit_ir.into_program(consume checked)\n    let _ = checked.state_bytes()", r"consum|moved"),
        ("context", "let _ = jit_aarch64.emit_validated(checked, state_bytes: 16)", r"state_bytes|argument"),
    )
    with tempfile.TemporaryDirectory(prefix="jit-validation-api-") as directory:
        for name, body, diagnostic in cases:
            source = Path(directory) / f"{name}.yugo"
            source.write_text(PRELUDE + "    " + body + "\n    return 0\n}\n")
            result = subprocess.run([str(args.compiler.resolve()), "--check", "--borrow-check=on",
                                     "--validation-cache=off", "-I", str(ROOT / "src"),
                                     "-I", str(args.modules.resolve()), str(source)],
                                    capture_output=True, text=True, timeout=60)
            if diagnostic is None:
                assert result.returncode == 0, result.stderr
            else:
                assert result.returncode != 0, f"{name}: invalid use unexpectedly compiled"
                assert re.search(diagnostic, result.stderr, re.IGNORECASE), (name, result.stderr)
            print(f"{name}: passed", flush=True)

        # Count real validation entries in an isolated module copy. No runtime
        # counter or bypass flag is added to production. Emitting a certificate
        # twice must not repeat structural validation; transformation inputs and
        # outputs still account for two/three checks without/with promotion.
        package = Path(directory)
        ir = (ROOT / "src/jit/ir/ir.yugo").read_text()
        signature = "public func validate(_ program: borrowing Program, state_bytes: Int) -> Result<(), StaticString> {"
        assert ir.count(signature) == 1
        # Shadow only the jit.ir directory module; jit.ir.optimize and the
        # emitter still resolve from src/ through the later include path.
        shadow = package / "jit" / "ir"
        shadow.mkdir(parents=True)
        (shadow / "ir.yugo").write_text(ir.replace(signature, signature + '\n    print("validate")'))
        source = package / "counts.yugo"
        source.write_text("""import jit.ir as jit_ir
import jit.ir.optimize as jit_ir_optimize
import jit.aarch64 as jit_aarch64
func main() -> Int {
    var source = jit_ir.program()
    let value = source.constant(42)
    source.store(0, value)
    for promoted in [false, true] {
        print("begin")
        guard case .ok(let checked) = jit_ir_optimize.optimize_validated(source,
            state_bytes: 8, cache_state: promoted) else { return 1 }
        for _ in 0..<2 {
            guard case .ok(_) = jit_aarch64.emit_validated(checked) else { return 1 }
        }
    }
    print("end")
    return 0
}
""")
        # Only size-budget checks apply to promotion's intermediate result; emission
        # reuses the final validation certificate.
        expected = ["begin", "validate", "validate", "begin", "validate", "validate", "end"]
        for optimization in (0, 2):
            binary = package / f"counts-O{optimization}"
            subprocess.run([str(args.compiler.resolve()), "--borrow-check=on", "--validation-cache=off",
                            f"-O{optimization}", "-I", str(package), "-I", str(ROOT / "src"),
                            "-I", str(args.modules.resolve()), "-o", str(binary), str(source)],
                           capture_output=True, text=True, check=True, timeout=60)
            actual = subprocess.check_output([str(binary)], text=True, timeout=15).splitlines()
            assert actual == expected, (optimization, actual)
            print(f"validation counts O{optimization}: baseline=2, promoted=2; repeated emission=0", flush=True)


if __name__ == "__main__":
    main()
