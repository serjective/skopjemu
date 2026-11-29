#!/usr/bin/env python3
"""Run broad Skopjemu suites, with optional architecture and case filters.

Cases and their labels come from the build plan (`yugoc build --plan`), which registers
each catalogued case with its suite and guest architecture (tests/build/catalogue.yugo).
`yugoc test` then builds what the selection needs and runs it.
"""
import argparse
import fnmatch
import json
from pathlib import Path
import subprocess
import sys

import script_paths  # noqa: F401 -- shared compiler selection lives in build-support
from toolchain import default_yugoc

from test_catalogue import ARCHITECTURES, ROOT, load_catalogue


def select_cases(tests, suites, architecture=None, patterns=(), optimization=None,
                 kind="all"):
    selected = []
    matched_patterns = set()
    for test in tests:
        name = test["name"]
        labels = set(test.get("labels", []))
        if not labels.intersection(suites):
            continue
        if architecture and not labels.intersection({architecture, "shared"}):
            continue
        component = name.startswith("component.")
        if (kind == "components" and not component) or (kind == "checks" and component):
            continue
        if component and optimization is not None and not name.endswith(f".O{optimization}"):
            continue
        logical_name = name.split(".")[1] if component else name
        matches = {pattern for pattern in patterns
                   if fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(logical_name, pattern)}
        if patterns and not matches:
            continue
        matched_patterns.update(matches)
        selected.append(name)
    if set(patterns) - matched_patterns:
        raise ValueError("case filters matched nothing: " + ", ".join(sorted(set(patterns) - matched_patterns)))
    if not selected:
        raise ValueError("no cases match the selected suites and filters")
    return selected


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("suites", nargs="*", help="suite names (default: all)")
    parser.add_argument("--release", action="store_true", help="use the release profile")
    parser.add_argument("--arch", choices=ARCHITECTURES[1:], help="include this guest architecture and shared cases")
    parser.add_argument("--case", action="append", default=[], help="case name or glob; repeatable")
    parser.add_argument("--optimization", type=int, choices=(0, 2), help="filter component cases by optimization")
    parser.add_argument("--kind", choices=("all", "components", "checks"), default="all")
    parser.add_argument("--option", action="append", default=[], metavar="NAME=VALUE",
                        help="a build option, passed to yugoc; repeatable")
    parser.add_argument("--list", action="store_true", help="list matching cases without running them")
    parser.add_argument("--list-suites", action="store_true")
    parser.add_argument("--yugoc", type=Path, help="compiler executable (default: PATH, or the explicitly selected snapshot)")
    parser.add_argument("--project", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    project = args.project.resolve()
    try:
        catalogue = load_catalogue(project / "tests/catalogue.json")
    except (OSError, ValueError) as error:
        parser.error(f"cannot read the catalogue: {error}")
    unknown = set(args.suites) - catalogue.keys()
    if unknown:
        parser.error("unknown suites: " + ", ".join(sorted(unknown)))
    if args.list_suites:
        for suite, entry in catalogue.items():
            print(f"{suite}: {entry['description']}")
        return 0
    try:
        yugoc = args.yugoc.expanduser().resolve() if args.yugoc else default_yugoc(project, args.option)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if yugoc is None or not yugoc.is_file():
        parser.error("no yugoc: put yugoc on PATH, configure snapshot mode in "
                     "yugo.local.toml, or pass --yugoc")
    settings = ["--release"] if args.release else []
    for option in args.option:
        settings += ["--option", option]
    try:
        planned = subprocess.run([str(yugoc), "build", "--plan", *settings], cwd=project,
                                 text=True, capture_output=True, stdin=subprocess.DEVNULL)
        if planned.returncode:
            raise ValueError("planning failed:\n" + planned.stderr.strip())
        tests = json.loads(planned.stdout)["tests"]
        suites = set(args.suites or catalogue)
        selected = select_cases(tests, suites, args.arch, args.case, args.optimization, args.kind)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if args.list:
        print("\n".join(selected))
        print(f"{len(selected)} cases", file=sys.stderr)
        return 0
    # Whole suites go to yugoc as their labels; a filtered selection as exact case names,
    # which no pattern can widen. One invocation runs each case once.
    filtered = args.arch or args.case or args.optimization is not None or args.kind != "all"
    words = selected if filtered else sorted(suites)
    print(f"Running {len(selected)} cases ({'release' if args.release else 'debug'})", flush=True)
    # An automated guest must not inherit the developer's terminal: that would enable
    # TTY-only banners and escape handling and can consume keyboard input. yugoc gives each
    # case an empty stdin as well; terminal acceptance drivers create their own PTYs.
    return subprocess.call([str(yugoc), "test", *settings, *words], cwd=project,
                           stdin=subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(main())
