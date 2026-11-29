"""Identical local copies bootstrap imports before other script groups are on sys.path.
All groups share one module namespace, so module names must be unique.
"""
from pathlib import Path
import sys

SCRIPTS_DIRECTORY = Path(__file__).resolve().parents[1]


def script_groups():
    return sorted(path for path in SCRIPTS_DIRECTORY.iterdir()
                  if path.is_dir() and not path.name.startswith(('.', '_')))


# sys.path[0] is the running script's own group. Insert the others directly
# after it so that a module from any group, like one from the script's own
# folder, takes precedence over the standard library and site-packages.
_insert_position = 1
for _group in script_groups():
    if str(_group) not in sys.path:
        sys.path.insert(_insert_position, str(_group))
        _insert_position += 1
