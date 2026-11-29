#!/usr/bin/env python3
"""Snapshot a built Yugolang toolchain without modifying its source repository."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def inputs(source):
    files = {}
    for name in ("yugoc", "yugo-bindgen"):
        files["bin/" + name] = source / "build/release" / name
    for name in ("libyugo_runtime.a",):
        files["lib/" + name] = source / "build/release" / name
    for flavor in ("instrumented", "deterministic"):
        name = "libyugo_runtime_" + flavor + ".a"
        candidate = source / "build/release" / name
        if candidate.is_file():
            files["lib/" + name] = candidate
    # The standard library is sources plus the data files they embed (for example
    # stdlib/unicode/assets/*.bin), so every file under it belongs to the snapshot.
    for path in sorted((source / "stdlib").rglob("*")):
        if path.is_file():
            files["lib/yugo/" + path.relative_to(source / "stdlib").as_posix()] = path
    if not any(key.startswith("lib/yugo/core/") for key in files):
        raise RuntimeError("source has no core standard library")
    # yugoc loads the build-script API from lib/yugo-build beside its own bin/
    # (Yugo src/build/script.cpp, api_path), so a snapshot that drives
    # `yugoc build` carries the API version its compiler was built with.
    # Compilers older than scripted builds have no tools/build to copy.
    build_api = source / "tools/build"
    for path in sorted(build_api.rglob("*")):
        if path.is_file():
            files["lib/yugo-build/" + path.relative_to(build_api).as_posix()] = path
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = args.source.expanduser().resolve()
    output = args.output.expanduser().resolve()
    if output == source or source in output.parents:
        parser.error("snapshot must be outside the Yugolang repository")
    if output.exists():
        parser.error("output already exists; choose a new snapshot directory")
    files = inputs(source)
    before = {name: digest(path) for name, path in files.items()}
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".toolchain-", dir=output.parent) as temporary:
        staged = Path(temporary) / "toolchain"
        staged.mkdir()
        for name, path in files.items():
            target = staged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            if digest(target) != before[name]:
                raise RuntimeError("source changed during copy: " + str(path))
        after = {name: digest(path) for name, path in inputs(source).items()}
        if before != after:
            raise RuntimeError("toolchain changed while copying; retry after the build finishes")
        manifest = {"source": str(source), "sha256": before}
        (staged / "snapshot.json").write_text(json.dumps(manifest, indent=2) + "\n")
        staged.rename(output)
    # snapshot_sha256 pins this snapshot in yugo.local.toml's [toolchain.skopjemu].
    print(json.dumps({"toolchain": str(output), "snapshot_sha256": digest(output / "snapshot.json"),
                      "compiler_sha256": before["bin/yugoc"], "files": len(files)}, indent=2))


if __name__ == "__main__":
    main()
