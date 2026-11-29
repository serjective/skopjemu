#!/usr/bin/env python3
"""Sweep the verifier with self-evident contracts to find decision gaps.

Every generated function returns an expression E and states `result == E` (or
the same through Optional, Result, a record, an inout parameter or a spec
function), so each one must prove. In the `wrong` context the postcondition
is `(E) ^ 1`, which is always false and must be refuted (unproven with a
model), as mutation checks require. E combines plain, conditional, masked and
comparison-selected u64 operands with bitwise, wrapping arithmetic, shift,
inversion, division and remainder operators.

Cases run in small parallel batches (one verifier invocation has a deadline),
and every failure is rerun alone so that load-induced cancellations are not
reported. The summary groups the remaining failures by the expression pattern
that triggers them. Nothing here is a proof of Skopjemu code; it only
characterizes the verifier.
"""
from pathlib import Path
import argparse
import collections
import concurrent.futures
import itertools
import json
import subprocess

import script_paths  # noqa: F401 -- shared compiler selection
from toolchain import add_compiler_arguments, compiler_from_arguments

ROOT = Path(__file__).resolve().parents[2]
INVOCATION_TIMEOUT_SECONDS = 900  # bounded batch of 12 small functions
BATCH = 12  # functions per invocation, well inside the 300-second budget
ATOMS = {
    "var": "a",
    "cond": "(if c { u64(1) } else { u64(4) })",
    "condvar": "(if c { a } else { b })",
    "mask": "(a & 0xff)",
    "cmpcond": "(if a > b { u64(2) } else { u64(16) })",
}
WRAPS = {"id": "{}", "shl": "({} << 56)", "shr": "({} >> 3)", "not": "(~{})"}
OPERATORS = {"|": "or", "&": "and", "^": "xor", "&+": "add", "&-": "sub", "&*": "mul"}
CONDITIONALS = {"cond", "condvar", "cmpcond"}


def cases():
    result = []
    for (xn, x), (yn, y), (wn, w), (op, on) in itertools.product(
            ATOMS.items(), ATOMS.items(), WRAPS.items(), OPERATORS.items()):
        if not (xn == "var" and yn == "var" and wn == "id"):
            result.append((f"{xn}_{on}_{wn}_{yn}", f"{x} {op} {w.format(y)}"))
    for (xn, x), (yn, y) in itertools.product(ATOMS.items(), ATOMS.items()):
        result.append((f"{xn}_div_{yn}", f"{x} / ({y} | 1)"))
        result.append((f"{xn}_rem_{yn}", f"{x} % ({y} | 1)"))
    return result


def function(context, name, expr):
    params = "(_ a: u64, _ b: u64, _ c: Bool)"
    if context == "plain":
        return f"@verify func {name}{params} -> u64\n    ensures result == {expr}\n{{ return {expr} }}\n"
    if context == "optional":
        return f"@verify func {name}{params} -> Optional<u64>\n    ensures result == .some({expr})\n{{ return .some({expr}) }}\n"
    if context == "result":
        return (f"@verify func {name}{params} -> Result<u64, StaticString>\n    ensures result == .ok({expr})\n"
                f"{{ return .ok({expr}) }}\n")
    if context == "record":
        return (f"@verify func {name}{params} -> Pair\n    ensures result == Pair(x: {expr}, y: a)\n"
                f"{{ return Pair(x: {expr}, y: a) }}\n")
    if context == "inout":
        return (f"@verify func {name}(_ v: inout u64, _ a: u64, _ b: u64, _ c: Bool)\n    modifies v\n"
                f"    ensures v == {expr}\n{{ v = {expr} }}\n")
    if context == "spec":
        return (f"spec func {name}_spec{params} -> u64 {{ return {expr} }}\n"
                f"@verify func {name}{params} -> u64\n    ensures result == {name}_spec(a, b, c)\n{{ return {expr} }}\n")
    if context == "wrong":
        return f"@verify func {name}{params} -> u64\n    ensures result == ({expr}) ^ 1\n{{ return {expr} }}\n"
    raise ValueError(context)


def header(context):
    return "import core\n" + ("struct Pair: core.Equatable { let x: u64; let y: u64 }\n" if context == "record" else "")


def verify(compiler, profile, path):
    report = path.with_suffix(".json")
    report.unlink(missing_ok=True)
    subprocess.run([str(compiler), "--borrow-check=on", "--validation-cache=off", "--verify", "--verify-json",
                    f"--profile={profile}", "-o", str(report), str(path)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=INVOCATION_TIMEOUT_SECONDS)
    return json.loads(report.read_text())["functions"] if report.exists() else []


def failed(context, record):
    if context == "wrong":
        return not any(g["status"] == "unproven" and g["kind"] == "postcondition" for g in record["obligations"])
    return record["status"] != "proved"


def classify(name):
    parts = name.split("_")
    if parts[1] in ("div", "rem"):
        return "symbolic divisor"
    left, _, wrap, right = parts
    if wrap != "id" and right in CONDITIONALS:
        return "transformed conditional operand"
    if left in CONDITIONALS and right in CONDITIONALS:
        return "two conditional operands"
    if left in CONDITIONALS and wrap != "id":
        return "conditional with transformed operand"
    return "other"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_compiler_arguments(parser)
    parser.add_argument("--output", type=Path, default=ROOT / "build/verify-sweep")
    parser.add_argument("--context", action="append",
                        choices=("plain", "optional", "result", "record", "inout", "spec", "wrong"))
    parser.add_argument("--profile", default="debug", choices=("debug", "release"))
    parser.add_argument("--jobs", type=int, default=3, help="parallel batches; failures are rerun two at a time")
    args = parser.parse_args()
    compiler = compiler_from_arguments(args, parser, ROOT)
    all_cases = cases()
    summary = {}
    for context in args.context or ("plain", "wrong"):
        directory = args.output / f"{context}-{args.profile}"
        directory.mkdir(parents=True, exist_ok=True)
        batches = [all_cases[i:i + BATCH] for i in range(0, len(all_cases), BATCH)]

        def run_batch(index):
            path = directory / f"batch_{index:03}.yugo"
            path.write_text(header(context) + "\n".join(function(context, n, e) for n, e in batches[index]))
            return verify(compiler, args.profile, path)

        def rerun(case):
            name, expr = case
            path = directory / f"single_{name}.yugo"
            path.write_text(header(context) + function(context, name, expr))
            records = [r for r in verify(compiler, args.profile, path) if r["name"].endswith("." + name)]
            return case, (not records) or failed(context, records[0])

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            records = [r for batch in pool.map(run_batch, range(len(batches))) for r in batch]
        names = dict(all_cases)
        suspects = [(n, names[n]) for n in sorted({r["name"].split(".")[-1] for r in records
                                                   if r["name"].split(".")[-1] in names and failed(context, r)})]
        reported = {r["name"].split(".")[-1] for r in records}
        suspects += [(n, e) for n, e in all_cases if n not in reported]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            confirmed = [case for case, still in pool.map(rerun, suspects) if still]
        classes = collections.Counter(classify(n) for n, _ in confirmed)
        summary[context] = {"cases": len(all_cases), "failures": len(confirmed), "classes": dict(classes),
                            "failing": [n for n, _ in confirmed]}
        print(f"{context}/{args.profile}: {len(confirmed)} of {len(all_cases)} "
              f"{'not refuted' if context == 'wrong' else 'not proved'}; {dict(classes)}", flush=True)
    (args.output / f"summary-{args.profile}.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
