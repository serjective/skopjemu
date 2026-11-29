#!/usr/bin/env python3
"""Generate an isolated C binding module using the selected headers and SDK."""
import argparse
import json
from pathlib import Path
import subprocess


def update(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_bytes() != data:
        path.write_bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("bindgen", "clang", "header", "allow", "include", "sysroot", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    bundle = output / "bundle"
    command = [str(args.bindgen.resolve()), "--header", str(args.header.resolve()),
               "--clang", str(args.clang.resolve()), "--target", "arm64-apple-macosx14.0.0",
               "--std", "gnu11", "--c-arg", "-I" + str(args.include.resolve()),
               "--c-arg", "-isysroot", "--c-arg", str(args.sysroot.resolve()),
               "--out-dir", str(bundle)]
    for line in args.allow.read_text().splitlines():
        name = line.strip()
        if name and not name.startswith("#"):
            command += ["--allow", name]
    subprocess.run(command, check=True, timeout=90)
    manifest = json.loads((bundle / "current.json").read_text())
    for key, name in (("source", "bindings.yugo"), ("helpers", "helpers.c")):
        update(output / name, (bundle / manifest[key]).read_bytes())


if __name__ == "__main__":
    main()
