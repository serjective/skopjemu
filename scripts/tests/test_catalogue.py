#!/usr/bin/env python3
"""The single membership catalogue for the official broad test suites.

Component names are Yugo file stems; checks are the integration/native cases
registered by tests/build/harness.yugo. The namespaces are separate (both can
contain ``pmu``). The build script reads the same file (tests/build/catalogue.yugo)
to label each case with its suite and architecture; commands stay in the build script.
Run this file to validate the catalogue and its component sources.
"""
import json
import re
from pathlib import Path
import sys

from suite_paths import suite_index

ROOT = Path(__file__).resolve().parents[2]
CATALOGUE = ROOT / "tests/catalogue.json"
ARCHITECTURES = ("shared", "aarch64", "x86", "powerpc")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate catalogue key: {key}")
        result[key] = value
    return result


def load_catalogue(path=CATALOGUE):
    # A repeated JSON key would otherwise silently discard a suite or an
    # architecture's entire case list before membership validation could see it.
    catalogue = json.loads(path.read_text(), object_pairs_hook=unique_object)
    owners = {"components": {}, "checks": {}}
    for suite, entry in catalogue.items():
        if not re.fullmatch(r"test_[a-z0-9_]+", suite):
            raise ValueError(f"invalid suite name: {suite}")
        if set(entry) != {"description", "components", "checks"}:
            raise ValueError(f"invalid catalogue fields for {suite}")
        for kind in owners:
            for architecture, names in entry[kind].items():
                if architecture not in ARCHITECTURES:
                    raise ValueError(f"unknown architecture: {architecture}")
                for name in names:
                    if not re.fullmatch(r"[a-z0-9_]+", name):
                        raise ValueError(f"invalid case name: {name}")
                    if name in owners[kind]:
                        raise ValueError(f"duplicate {kind} case: {name}")
                    owners[kind][name] = suite
    return catalogue


def members(catalogue, kind):
    for suite, entry in catalogue.items():
        for architecture, names in entry[kind].items():
            for name in names:
                yield name, suite, architecture


def main():
    catalogue = load_catalogue()
    sources = suite_index()
    missing = [name for name, _, _ in members(catalogue, "components") if name not in sources]
    if missing:
        print("components without a source: " + ", ".join(missing), file=sys.stderr)
        return 1
    components = sum(1 for _ in members(catalogue, "components"))
    checks = sum(1 for _ in members(catalogue, "checks"))
    print(f"{len(catalogue)} suites, {components} components, {checks} checks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
