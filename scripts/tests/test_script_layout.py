#!/usr/bin/env python3
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
BOOTSTRAP = "script_paths"
# Files allowed directly in scripts/: the layout description.
TOP_LEVEL_FILES = {"README.md"}
# Project files whose scripts/ paths are checked. build/ and private/ are
# ignored trees, apart from tests/build (the build script's modules); firmware
# images are binary.
REFERENCE_ROOTS = ("README.md", "AGENTS.md", "build.yugo", "yugo.toml", "firmware", "scripts",
                   "src", "apps", "tests", "verification", "guests", "native", "examples")
REFERENCE_SUFFIXES = {".md", ".txt", ".toml", ".py", ".yugo", ".sml", ".m", ".c", ".h", ".S", ".sh"}
# The build script and its modules run these scripts, so a stale path there is an
# error even when no other file names the script's new location.
BUILD_FILES = (ROOT / "build.yugo", ROOT / "tests/build")
# A path to a script: scripts/, optional folders, then a file name with the
# extension of a script or its data. The lookbehind keeps names such as
# build-scripts/ or test_scripts/ from matching; extensionless paths such as
# OpenBIOS's config/scripts/switch-arch never match. The lookahead accepts a
# sentence's closing period but rejects a longer extension such as .pyc.
SCRIPT_REFERENCE = re.compile(r"(?<![\w-])scripts/((?:[\w-]+/)*[\w-]+\.(?:py|m|json))(?!\w|\.\w)")


def is_cache(name):
    return name.startswith((".", "_"))


def groups():
    return sorted(path for path in SCRIPTS.iterdir() if path.is_dir() and not is_cache(path.name))


def scripts_in(group):
    return sorted(path for path in group.iterdir() if path.suffix == ".py")


def imported_modules(tree):
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name.split(".")[0]) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.append((node.lineno, node.module.split(".")[0]))
    return sorted(found)


def check_top_level(errors):
    for path in SCRIPTS.iterdir():
        if path.is_file() and not is_cache(path.name) and path.name not in TOP_LEVEL_FILES:
            errors.append(f"{path.relative_to(ROOT)}: move it into a group folder")


def module_groups(errors):
    owners = {}
    for group in groups():
        for path in scripts_in(group):
            if path.stem == BOOTSTRAP:
                continue
            if path.stem in owners:
                errors.append(f"{path.relative_to(ROOT)}: module name also used by "
                              f"{owners[path.stem].relative_to(ROOT)}")
            owners[path.stem] = path
    return {stem: path.parent for stem, path in owners.items()}


def check_bootstrap_copies(errors):
    copies = [group / f"{BOOTSTRAP}.py" for group in groups() if (group / f"{BOOTSTRAP}.py").exists()]
    if not copies:
        errors.append(f"scripts/: no {BOOTSTRAP}.py found")
        return
    reference = copies[0].read_bytes()
    for copy in copies[1:]:
        if copy.read_bytes() != reference:
            errors.append(f"{copy.relative_to(ROOT)}: differs from {copies[0].relative_to(ROOT)}")


def check_cross_group_imports(owners, errors):
    for group in groups():
        for path in scripts_in(group):
            imports = imported_modules(ast.parse(path.read_text(), str(path)))
            foreign = [(line, module) for line, module in imports
                       if module in owners and owners[module] != group]
            if not foreign:
                continue
            name = path.relative_to(ROOT)
            first_line, first_module = foreign[0]
            bootstrap_lines = [line for line, module in imports if module == BOOTSTRAP]
            if not (group / f"{BOOTSTRAP}.py").exists():
                errors.append(f"{name}: imports {first_module} from another group, but "
                              f"{group.name}/ has no {BOOTSTRAP}.py")
            if not bootstrap_lines or bootstrap_lines[0] > first_line:
                errors.append(f"{name}:{first_line}: import {BOOTSTRAP} before {first_module}, "
                              f"which lives in {owners[first_module].name}/")


def reference_files():
    for root_name in REFERENCE_ROOTS:
        root = ROOT / root_name
        if root.is_file():
            yield root
        elif root.is_dir():
            for path in root.rglob("*"):
                if path.is_file() and path.suffix in REFERENCE_SUFFIXES \
                        and not any(is_cache(part) for part in path.relative_to(ROOT).parts):
                    yield path


def current_locations():
    locations = {}
    for group in groups():
        for path in sorted(group.iterdir()):
            if path.is_file() and not is_cache(path.name):
                locations.setdefault(path.name, []).append(path.relative_to(SCRIPTS).as_posix())
    return locations


def is_build_file(path):
    return any(path == entry or entry in path.parents for entry in BUILD_FILES)


def check_references(errors):
    locations = current_locations()
    this_test = Path(__file__).resolve()
    for path in reference_files():
        if path.resolve() == this_test:
            continue  # self_check's sample text is not a reference
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            for match in SCRIPT_REFERENCE.finditer(line):
                reference = match.group(1)
                if (SCRIPTS / reference).is_file():
                    continue
                where = f"{path.relative_to(ROOT)}:{line_number}"
                moved_to = locations.get(Path(reference).name)
                if moved_to:
                    errors.append(f"{where}: scripts/{reference} is now scripts/{' or scripts/'.join(moved_to)}")
                elif is_build_file(path):
                    errors.append(f"{where}: names missing scripts/{reference}")


def self_check():
    samples = {
        '"scripts/tests/run_tests.py")': ["tests/run_tests.py"],
        "python3 scripts/vm.py run": ["vm.py"],
        "helpers in scripts/tests/shared_fs_profile.py.": ["tests/shared_fs_profile.py"],
        "stale scripts/vm/__pycache__/monitor.pyc": [],
        "ROOT / 'scripts/os-tests/test_linux.py'": ["os-tests/test_linux.py"],
        "--- a/config/scripts/switch-arch": [],
        'source / "scripts/config"': [],
    }
    for text, expected in samples.items():
        found = SCRIPT_REFERENCE.findall(text)
        if found != expected:
            raise AssertionError(f"reference pattern found {found} in {text!r}; expected {expected}")


def main():
    self_check()
    errors = []
    check_top_level(errors)
    owners = module_groups(errors)
    check_bootstrap_copies(errors)
    check_cross_group_imports(owners, errors)
    check_references(errors)
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        return 1
    print(f"script layout: {len(groups())} groups, {len(owners)} modules")
    return 0


if __name__ == "__main__":
    sys.exit(main())
