#!/usr/bin/env python3
"""Verify production PowerPC scalar transitions and reject deliberate mutations."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import script_paths  # noqa: F401 -- shared compiler selection
from toolchain import add_compiler_arguments, compiler_from_arguments

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src/cpu/powerpc/semantics/semantics.yugo"
MODULE = "ppc_semantics"
EXECUTION_SAMPLES = 12  # Supporting interpreter checks, never a substitute for proof.
INVOCATION_TIMEOUT_SECONDS = 360
ROOTS = ("add_word", "addition_overflow", "subtraction_overflow", "update_overflow", "update_carry",
         "condition_nibble", "replace_condition", "rotate_left_word", "rotate_mask", "conditional_branch")
MUTATIONS = (
    ("false_carry", "add_word", "return Sum(value: u32(total), carry: false)", "return Sum(value: u32(total), carry: true)"),
    ("clear_sticky_so", "update_overflow", "return previous & ~xer_ov", "return previous & ~(xer_ov | xer_so)"),
    ("clobber_other_xer_flags", "update_carry", "if carry { return previous | xer_ca }", "if carry { return xer_ca }"),
    ("clobber_zero_rotation", "rotate_left_word", "if amount == 0 { return value }", "if amount == 0 { return 0 }"),
    ("wrong_counter_gate", "conditional_branch", "if options & 4 == 0 {", "if options & 4 != 0 {"),
)


def invoke(command, log):
    with log.open("w") as output:
        return subprocess.run(command, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT,
                              timeout=INVOCATION_TIMEOUT_SECONDS).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_compiler_arguments(parser)
    parser.add_argument("--solver", default="z3")
    parser.add_argument("--output", type=Path, default=ROOT / "build/powerpc/verification")
    parser.add_argument("--profile", choices=("debug", "release"), action="append")
    parser.add_argument("--write-manifests", action="store_true", help="create/update baselines for explicit diff review")
    parser.add_argument("--mutations", action="store_true")
    parser.add_argument("--lean", type=Path, help="Lean 4.34.1 executable; also kernel-check independent addition refinement")
    args = parser.parse_args()
    compiler = compiler_from_arguments(args, parser, ROOT)
    args.output.mkdir(parents=True, exist_ok=True)
    summary = []
    for profile in args.profile or ("debug", "release"):
        stem = f"powerpc-{profile}"
        base = [str(compiler), "--borrow-check=on", "--validation-cache=off",
                f"--profile={profile}", "--target=arm64-macos", "--module-name", MODULE]
        manifest = ROOT / "verification/contracts" / f"{stem}.json"
        log = args.output / f"{stem}.log"
        if args.write_manifests:
            if invoke(base + ["--emit-spec-manifest", "-o", str(manifest), str(SOURCE)], log):
                raise RuntimeError(f"cannot write manifest; see {log}")
            manifest.write_text(manifest.read_text().rstrip() + "\n")
        if not manifest.is_file():
            raise RuntimeError(f"missing reviewed contract baseline: {manifest}")
        proof = ["--verify", "--verify-solver", args.solver, "--verify-manifest", str(manifest), "--verify-json"]
        report = args.output / f"{stem}.json"
        report.unlink(missing_ok=True)
        status = invoke(base + proof + ["--verify-runs", str(EXECUTION_SAMPLES), "-o", str(report), str(SOURCE)], log)
        if status or not report.is_file():
            raise RuntimeError(f"PowerPC proof failed; see {log} and {report}")
        data = json.loads(report.read_text())
        functions = {item["name"]: item for item in data["functions"]}
        expected = {f"{MODULE}.{name}" for name in ROOTS}
        if (not data["complete"] or not expected.issubset(functions) or
                any(item["status"] != "proved" for item in functions.values()) or
                any(functions[name]["claim"] != "total-correctness" for name in expected) or
                any(item.get("runs", {}).get("failed", 0) or item.get("runs", {}).get("inconclusive", 0)
                    for item in functions.values())):
            raise RuntimeError(f"incomplete PowerPC verification: {report}")
        result = {"profile": profile, "roots": sorted(expected), "trust": data["trust"],
                  "obligations": sum(len(item["obligations"]) for item in functions.values()),
                  "execution_checks": sum(item.get("runs", {}).get("passed", 0) for item in functions.values()),
                  "mutations": []}
        print(f"{profile}: {len(expected)} production roots proved, {result['obligations']} obligations", flush=True)
        if args.lean:
            goals = ROOT / "verification/powerpc/RefinementGoals.lean"
            theorem = ROOT / "verification/powerpc/Refinement.lean"
            lean_report = args.output / f"{stem}-refinement.json"
            lean_report.unlink(missing_ok=True)
            lean_log = args.output / f"{stem}-refinement.log"
            command = base + proof + ["--verify-translate", f"{MODULE}.add_word", "--verify-lean", str(args.lean.resolve()),
                "--verify-lean-theorems", str(theorem), "--verify-lean-cache", str(args.output / "lean-cache"),
                "--verify-emit-lean", str(args.output / f"{stem}-lean"), "-o", str(lean_report), str(SOURCE)]
            if invoke(command, lean_log) or not lean_report.is_file():
                raise RuntimeError(f"PowerPC Lean refinement failed; see {lean_log} and {lean_report}")
            refinement = json.loads(lean_report.read_text())
            statements = refinement.get("theorems", [])
            if (refinement.get("translation", {}).get("error") or len(statements) != 1 or
                    statements[0]["name"] != "PowerPC.add_with_carry_refines" or
                    statements[0]["status"] != "checked"):
                raise RuntimeError(f"incomplete PowerPC Lean refinement: {lean_report}")
            identity = {"goals_sha256": hashlib.sha256(goals.read_bytes()).hexdigest(),
                        "theorems": [{key: item[key] for key in ("name", "digest", "axioms")} for item in statements]}
            baseline = ROOT / "verification/contracts" / f"{stem}-refinement.json"
            if args.write_manifests:
                baseline.write_text(json.dumps(identity, indent=2) + "\n")
            if not baseline.is_file() or json.loads(baseline.read_text()) != identity:
                raise RuntimeError(f"Lean architectural statement changed; review {goals} and {baseline}")
            result["lean_refinement"] = identity
            print("  independent add-with-carry refinement: kernel checked", flush=True)
        if args.mutations:
            for name, target, before, after in MUTATIONS:
                source = SOURCE.read_text()
                if source.count(before) != 1:
                    raise RuntimeError(f"mutation anchor changed: {name}")
                mutant = args.output / f"{stem}-{name}.yugo"
                mutant.write_text(source.replace(before, after))
                failure_report = args.output / f"{stem}-{name}.json"
                failure_report.unlink(missing_ok=True)
                failure_log = args.output / f"{stem}-{name}.log"
                status = invoke(base + proof + ["-o", str(failure_report), str(mutant)], failure_log)
                if status == 0 or not failure_report.is_file():
                    raise RuntimeError(f"mutation was not rejected with proof evidence: {name}")
                failed = json.loads(failure_report.read_text())
                function = next((item for item in failed["functions"] if item["name"] == f"{MODULE}.{target}"), None)
                obligations = [] if function is None else [item for item in function["obligations"]
                    if item["status"] == "unproven" and item["kind"] != "entry-consistency"]
                if function is None or function["status"] != "unproven" or not obligations:
                    raise RuntimeError(f"mutation lacks a decisive failed obligation: {name}; see {failure_report}")
                result["mutations"].append({"name": name, "model_captured": any(item.get("model") for item in obligations)})
                print(f"  {name}: rejected", flush=True)
        summary.append(result)
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        sys.exit(str(error))
