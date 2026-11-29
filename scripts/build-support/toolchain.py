"""Resolve the compiler consistently for Python build, test and proof drivers."""
import os
from pathlib import Path
import shutil
import tomllib

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def default_yugoc(project=PROJECT_ROOT, build_options=()):
    # The build harness passes its selected compiler to nested Python checks.
    if os.environ.get("SKOPJEMU_YUGOC"):
        return Path(os.environ["SKOPJEMU_YUGOC"]).expanduser().resolve()
    settings = project / "yugo.local.toml"
    configuration = tomllib.loads(settings.read_text()) if settings.is_file() else {}
    mode = configuration.get("options", {}).get("toolchain-mode", "live")
    for option in build_options:
        name, separator, value = option.partition("=")
        if separator and name == "toolchain-mode":
            mode = value
    if mode == "live":
        compiler = shutil.which("yugoc")
        return Path(compiler).resolve() if compiler else None
    if mode != "snapshot":
        raise ValueError("toolchain-mode must be snapshot or live")
    snapshot = configuration.get("toolchain", {}).get("skopjemu", {})
    if "path" in snapshot:
        return (project / snapshot["path"]).resolve() / "bin/yugoc"
    return None


def add_compiler_arguments(parser):
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--compiler", type=Path, help="exact yugoc executable, including a live build")
    selection.add_argument("--toolchain", type=Path, help="snapshot directory (uses bin/yugoc)")


def compiler_from_arguments(args, parser, project):
    try:
        if args.compiler:
            compiler = args.compiler.expanduser().resolve()
        elif args.toolchain:
            compiler = args.toolchain.expanduser().resolve() / "bin/yugoc"
        else:
            compiler = default_yugoc(project)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if compiler is None or not compiler.is_file():
        parser.error("no Yugolang compiler: put yugoc on PATH, configure snapshot mode in "
                     "yugo.local.toml, or pass --compiler or --toolchain")
    return compiler
