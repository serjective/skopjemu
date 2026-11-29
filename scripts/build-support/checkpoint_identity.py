#!/usr/bin/env python3
"""Emit a strict checkpoint compatibility identity for the current implementation."""
import argparse
import hashlib
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--compiler', type=Path, required=True)
    parser.add_argument('--security', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    digest = hashlib.sha256(b'skopjemu-checkpoint-implementation-v1\0')
    paths = sorted([*args.root.joinpath('src').rglob('*.yugo'),
                    *args.root.joinpath('apps').glob('*.yugo'),
                    *args.root.joinpath('native').glob('*')])
    paths = [path for path in paths if path.is_file()]
    # Length-delimited labels/content make file boundaries unambiguous. The
    # compiler and selected security module also affect state behavior. Debug
    # and Release share a format; neither optimization level changes this ID.
    inputs = [(str(path.relative_to(args.root)), path) for path in paths]
    inputs += [('compiler', args.compiler), ('security_build', args.security)]
    for label, path in inputs:
        name = label.encode('utf-8')
        contents = path.read_bytes()
        digest.update(len(name).to_bytes(8, 'little'))
        digest.update(name)
        digest.update(len(contents).to_bytes(8, 'little'))
        digest.update(contents)
    values = ', '.join(str(value) for value in digest.digest())
    source = ('// Generated implementation identity; not a guest architectural register.\n'
              f'public const identity: [u8; 32] = [{values}]\n')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if not args.output.exists() or args.output.read_text() != source:
        args.output.write_text(source)


if __name__ == '__main__':
    main()
