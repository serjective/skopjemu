#!/usr/bin/env python3
"""Regress the pinned OpenBIOS HFS file-type open bug without OS installation media."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_powerpc_firmware import ARCHIVE_SHA256, REVISION, ROOT

CASES = ("missing_type", "empty_directory", "file_open_failure",
         "blessed_type_success", "relative_type_success", "nested_type_success")
SOURCE = "fs/hfs/hfs_fs.c"
PATCH = ROOT / "firmware/openbios/patches/openbios-hfs-filetype.patch"
HARNESS = ROOT / "tests/firmware/openbios_hfs_filetype.c"
PROCESS_TIMEOUT_SECONDS = 30
WRONG_OPEN_RESULT = 10  # CheckFailure.wrong_open_result in the host harness.


def run(command, **kwargs):
    return subprocess.run(command, timeout=PROCESS_TIMEOUT_SECONDS, capture_output=True, **kwargs)


def extract_methods(source):
    # Include the exact upstream/patched definitions and their RET behavior.
    start = source.index("static void\nhfs_files_open( hfs_info_t *mi )")
    end = source.index("/* ( buf len -- actlen ) */", start)
    return source[start:end]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cc", type=Path, default=Path("/usr/bin/clang"))
    args = parser.parse_args()
    if hashlib.sha256(args.archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        parser.error("OpenBIOS archive does not match the pinned checksum")
    args.output.mkdir(parents=True, exist_ok=True)
    report_path = args.output / "summary.json"
    report_path.write_text('{"passed": false}\n')
    with tarfile.open(args.archive) as bundle:
        source = bundle.extractfile(f"openbios-{REVISION}/{SOURCE}").read().decode()
    patched_root = args.output / "patched"
    patched_file = patched_root / SOURCE
    patched_file.parent.mkdir(parents=True, exist_ok=True)
    patched_file.write_text(source)
    patched = run(["patch", "--batch", "--fuzz=0", "-p1", "-i", str(PATCH)], cwd=patched_root)
    (args.output / "patch.log").write_bytes(patched.stdout + patched.stderr)
    patched.check_returncode()
    reports = []
    for name, body in (("upstream", source), ("patched", patched_file.read_text())):
        directory = args.output / name
        directory.mkdir(exist_ok=True)
        (directory / "hfs_files_open_close.c").write_text(extract_methods(body))
        for optimization in (0, 2):
            executable = directory / f"hfs-O{optimization}"
            compiled = run([str(args.cc), "-std=c11", f"-O{optimization}", "-Wall", "-Wextra",
                            "-I", str(directory), str(HARNESS), "-o", str(executable)])
            (directory / f"compile-O{optimization}.log").write_bytes(compiled.stdout + compiled.stderr)
            compiled.check_returncode()
            outcomes = []
            for index, case in enumerate(CASES):
                result = run([str(executable.resolve()), str(index)])
                outcomes.append({"case": case, "status": result.returncode})
                (directory / f"{case}-O{optimization}.stderr").write_bytes(result.stderr)
            reports.append({"source": name, "optimization": optimization, "cases": outcomes})
            if name == "upstream":
                # The no-match, empty and failed-open fixtures all expose the
                # false-success return before inspecting uninitialized handles.
                assert all(case["status"] == WRONG_OPEN_RESULT for case in outcomes[:3]), outcomes
            else:
                assert all(case["status"] == 0 for case in outcomes), outcomes
    report_path.write_text(json.dumps({"passed": True,
        "scope": "extracted OpenBIOS HFS open/close; stub catalog and allocator, no OS acceptance",
        "revision": REVISION, "archive_sha256": ARCHIVE_SHA256,
        "patch_sha256": hashlib.sha256(PATCH.read_bytes()).hexdigest(),
        "harness_sha256": hashlib.sha256(HARNESS.read_bytes()).hexdigest(),
        "compiler": run([str(args.cc), "--version"]).stdout.decode().splitlines()[0],
        "reports": reports}, indent=2) + "\n")
    print("OpenBIOS HFS: upstream failure reproduced; six patched cases pass at O0/O2")


if __name__ == "__main__":
    main()
