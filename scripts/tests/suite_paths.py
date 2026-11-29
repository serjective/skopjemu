from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"
# These directories hold shared fixture modules, guest programs, host probes,
# compiler reproductions and the build script's test registration (tests/build),
# never suites. tests/build/catalogue.yugo applies the same rule.
NOT_SUITES = frozenset({"support", "fixtures", "guests", "probes", "repros", "build"})


def suite_index():
    index = {}
    for path in sorted(TESTS.rglob("*.yugo")):
        if NOT_SUITES.intersection(path.relative_to(TESTS).parts[:-1]):
            continue
        if path.stem in index:
            raise RuntimeError(f"two test suites are named {path.stem}: {index[path.stem]} and {path}")
        index[path.stem] = path
    return index
