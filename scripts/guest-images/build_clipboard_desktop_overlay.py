#!/usr/bin/env python3
"""Build an isolated agent/X11-client/D-Bus bundle for a disposable desktop.

The explicit musl loader and library path avoid mixing these pinned libraries
with the desktop's libraries. This tar is copied only into the test disk clone.
"""
import argparse
import io
import json
from pathlib import Path, PurePosixPath
import tarfile

from build_clipboard_fixture import program_files
from build_linux_desktop import load_lock, fetch_packages

PREFIX = 'opt/skopjemu-clipboard'
PROGRAMS = ('usr/bin/spice-vdagent', 'usr/sbin/spice-vdagentd', 'usr/bin/xclip', 'usr/bin/dbus-daemon')


def bundle(lock, cache):
    _, selected = program_files(lock, cache, PROGRAMS)
    selected['run'] = (0o100755, b'''#!/bin/sh
base=/opt/skopjemu-clipboard
program=$1
shift
exec "$base/lib/ld-musl-aarch64.so.1" --library-path "$base/lib:$base/usr/lib" "$base/$program" "$@"
''')
    selected['session.conf'] = (0o100644, b'''<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:path=/tmp/skopjemu-dbus</listen><auth>EXTERNAL</auth>
<policy context="default"><allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>
''')
    selected['packages.json'] = (0o100644, (json.dumps(lock, indent=2) + '\n').encode())
    directories = {str(parent) for name in selected for parent in PurePosixPath(PREFIX + '/' + name).parents if str(parent) != '.'}
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode='w') as archive:
        for name in sorted(directories):
            info = tarfile.TarInfo(name)
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            archive.addfile(info)
        for name, (mode, data) in sorted(selected.items()):
            info = tarfile.TarInfo(PREFIX + '/' + name)
            info.mode, info.size = mode & 0o777, len(data)
            archive.addfile(info, io.BytesIO(data))
    return result.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('lock', 'cache', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--fetch', action='store_true')
    args = parser.parse_args()
    lock = load_lock(args.lock)
    if args.fetch:
        fetch_packages(lock, args.cache)
    with args.output.open('xb') as output:
        output.write(bundle(lock, args.cache))
    print('Built isolated clipboard bundle:', args.output)


if __name__ == '__main__':
    main()
