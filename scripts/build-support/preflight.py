#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
import subprocess
import sys
from toolchain import add_compiler_arguments, compiler_from_arguments

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description="Probe the selected toolchain and macOS host adapters.")
add_compiler_arguments(parser)
parser.add_argument("--bindgen", type=Path, help="binding generator (default: sibling of the compiler)")
parser.add_argument("--clang", default="/opt/homebrew/opt/llvm/bin/clang")
args = parser.parse_args()
compiler = compiler_from_arguments(args, parser, ROOT)
bindgen = args.bindgen or compiler.with_name("yugo-bindgen")
OUT = ROOT / "build/preflight"
OUT.mkdir(parents=True, exist_ok=True)
results = []
def run(name, command, timeout=60):
    print(name, flush=True)
    try:
        p = subprocess.run([str(x) for x in command], cwd=ROOT, text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        result = {"name":name,"command":[str(x) for x in command], "code":p.returncode,
                  "stdout":p.stdout,"stderr":p.stderr}
    except subprocess.TimeoutExpired as e:
        result = {"name":name,"command":[str(x) for x in command],"code":124,
                  "stdout":str(e.stdout or ""),"stderr":str(e.stderr or "")}
    results.append(result)
    (OUT / "results.json").write_text(json.dumps(results, indent=2)+"\n")
    print(result["stdout"] + result["stderr"], end="", flush=True)
    print("exit:", result["code"], flush=True)
    return result["code"] == 0
sdk = subprocess.check_output(["xcrun", "--show-sdk-path"], text=True).strip()
clang = args.clang
run("hvf-bindings", [sys.executable,"scripts/build-support/generate_bindings.py",
    "--bindgen",bindgen, "--clang",clang,
    "--header","native/hvf_import.h","--allow","native/hvf_api.txt",
    "--include","native","--sysroot",sdk,"--output","build/modules/hv"])
if run("c-hvf-build", [clang,"-isysroot",sdk,"-Wall","-Wextra","-Werror",
    "tests/probes/hvf.c","-framework","Hypervisor","-o",OUT/"hvf_c"]):
    if run("c-hvf-sign", ["codesign","--force","--sign","-","--entitlements",
        "native/hvf.entitlements",OUT/"hvf_c"]):
        run("c-hvf-run", [OUT/"hvf_c"], timeout=10)
if run("appkit-build", [clang,"-isysroot",sdk,"-fobjc-arc","-Wall","-Wextra","-Werror",
    "tests/probes/appkit.m","-framework","AppKit","-o",OUT/"appkit"]):
    run("appkit-run", [OUT/"appkit"], timeout=10)
if (ROOT / "build/modules/hv/bindings.yugo").exists():
    if run("yugo-hvf-build", [compiler,"--validation-cache=off","-O0",
        "-I","build/modules","--link-object","-framework","--link-object","Hypervisor",
        "-o",OUT/"hvf_yugo","tests/probes/hvf.yugo"], timeout=90):
        if run("yugo-hvf-sign", ["codesign","--force","--sign","-","--entitlements",
            "native/hvf.entitlements",OUT/"hvf_yugo"]):
            run("yugo-hvf-run", [OUT/"hvf_yugo"], timeout=10)
sys.exit(0 if all(r["code"] == 0 for r in results) else 1)
