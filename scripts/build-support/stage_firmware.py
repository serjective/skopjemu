#!/usr/bin/env python3
"""Stage the runtime firmware bundle, including ready-to-use Arm flash banks."""
import argparse
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "firmware"))
import firmware  # noqa: E402


def stage(output):
    output = output.resolve()
    source = ROOT / "firmware"
    if output == source or source in output.parents:
        raise ValueError("runtime firmware output must be outside the committed firmware tree")

    # Preparation checks Arm bank hashes against the producer's manifests.
    # Check the other runtime images too, before publishing any bundle. The
    # broader firmware_inventory test independently verifies all build inputs
    # (including the logo/converter); staging never changes those manifests.
    check = firmware.Checker()
    firmware.verify_openbios(check)
    firmware.verify_qemu_prebuilt(check)
    if check.failures:
        raise ValueError("\n".join(check.failures))
    # Retain provenance, patches and licence texts alongside the byte-identical
    # committed images. Python/Finder caches are not distribution resources.
    shutil.copytree(source, output, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    firmware.prepare(argparse.Namespace(output=output, variant=None))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        stage(args.output)
    except (OSError, ValueError) as error:
        parser.exit(1, f"firmware bundle: {error}\n")


if __name__ == "__main__":
    main()
