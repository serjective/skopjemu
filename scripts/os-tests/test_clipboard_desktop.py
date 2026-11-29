#!/usr/bin/env python3
"""Real Cocoa menu -> portable frontend -> Linux Xorg clipboard acceptance.

Uses the signed desktop test driver, a private named NSPasteboard, and a
disposable desktop disk clone. The user's general clipboard is never accessed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_rootfs import KERNEL_APPEND
from desktop_control import DesktopControl, X_ENV
from test_forwarding import available_port
from test_input import InputGuest, PAUSE
from test_linux import ROOT
from test_linux_rootfs import boot_identity
from test_shared_fs_linux import digest

SET_TEXT, MENU, VERIFY_TEXT, STATUS = range(17, 21)
FRONT = 21  # Test-only window activation after the first guest scanout.
COPY, PASTE = 1, 2  # Test-only real NSMenu action selectors, not guest keycodes.
MAX_TEXT = 64 * 1024
RUNTIME = '/opt/skopjemu-clipboard/run '
AGENT_ENV = X_ENV + 'DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/skopjemu-dbus '


class LoggedDesktop(InputGuest):
    def __init__(self, argv, output):
        self.output, self.positions = output, [0, 0]
        for name in ('serial', 'stderr'):
            (output / (name + '.log')).write_bytes(b'')
        super().__init__(argv)

    def pump(self, timeout=0.1):
        super().pump(timeout)
        for index, (name, data) in enumerate((('serial', self.stdout), ('stderr', self.stderr))):
            with (self.output / (name + '.log')).open('ab') as stream:
                stream.write(data[self.positions[index]:])
            self.positions[index] = len(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'kernel', 'rootfs', 'identity', 'overlay', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    record = {'passed': False, 'sha256': {name: digest(getattr(args, name)) for name in ('binary', 'kernel', 'rootfs', 'overlay')},
              'pasteboard': 'private named board; no general pasteboard access', 'checks': []}
    (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    with tempfile.TemporaryDirectory(prefix='clipboard-desktop-', dir=ROOT / 'build') as temporary:
        root = Path(temporary)
        disk, known_hosts, capture = root / 'desktop.raw', root / 'known_hosts', root / 'desktop.ppm'
        shutil.copyfile(args.rootfs, disk)
        port = available_port()
        guest = LoggedDesktop([str(args.binary.resolve()), '--kernel', str(args.kernel.resolve()),
            '--machine', 'virt-aarch64-v2', '--ram-mib', '1024', '--disk', str(disk), '--disk-writable',
            '--net', 'user', '--hostfwd', f'tcp::{port}-:22', '--rng', 'host', '--clipboard',
            '--display', 'cocoa', '--screenshot', str(capture), '--append', KERNEL_APPEND, '--timeout-ms', '300000'], output)
        control = DesktopControl(guest, port, args.identity.resolve(), known_hosts, capture)

        def operation(opcode, a=0, b=0):
            start = len(guest.stderr)
            guest.operation(opcode, a, b)
            marker = b'CLIPBOARD_MENU_OK' if opcode == MENU else b'CLIPBOARD_TEXT_OK'
            guest.expect(marker, start=start, diagnostic=True, timeout=10)

        def status():
            start = len(guest.stderr)
            guest.operation(STATUS)
            guest.expect(b'CLIPBOARD_STATUS_END', start=start, diagnostic=True, timeout=10)
            section = bytes(guest.stderr[start:]).split(b'CLIPBOARD_STATUS_BEGIN', 1)[1].split(b'CLIPBOARD_STATUS_END', 1)[0]
            return {name.decode(): int(value, 16) for name, value in re.findall(rb'(\w+)=0x([0-9a-f]+)', section)}

        def wait(predicate):
            deadline = time.monotonic() + 15
            while True:
                state = status()
                if predicate(state):
                    return state
                if time.monotonic() > deadline:
                    raise AssertionError(state)
                guest.pump(.02)

        def start_agents():
            control.ssh(RUNTIME + 'usr/sbin/spice-vdagentd -x -d -f -u /dev/null -s /tmp/spice-port '
                        '-S /run/spice-vdagentd.sock >/tmp/vdagentd.log 2>&1 & echo $! >/tmp/vdagentd.pid')
            control.ssh(AGENT_ENV + RUNTIME + 'usr/bin/spice-vdagent -x -d -s /tmp/spice-port '
                        '-S /run/spice-vdagentd.sock >/tmp/vdagent.log 2>&1 & echo $! >/tmp/vdagent.pid')
            wait(lambda state: state['ready'])

        def offer(count, byte):
            control.ssh(f"head -c {count} /dev/zero | tr '\\000' '{chr(byte)}' >/tmp/guest-text; " +
                        X_ENV + RUNTIME + 'usr/bin/xclip -selection clipboard -i /tmp/guest-text')
            wait(lambda state: state['guest_text'] and state['ready'])

        try:
            key = boot_identity(guest)
            known_hosts.write_bytes(f'[127.0.0.1]:{port} '.encode() + key + b'\n')
            guest.expect(b'SKOPJEMU_DESKTOP_READY', timeout=60)
            control.ssh('/bin/busybox --install -s /bin; /bin/busybox tar xf - -C /',
                        data=args.overlay.read_bytes(), timeout=120, on_wait=guest.pump)
            control.ssh(RUNTIME + 'usr/bin/dbus-daemon --config-file=/opt/skopjemu-clipboard/session.conf --fork --print-pid >/tmp/dbus.pid; '
                        'for p in /sys/class/virtio-ports/*; do if [ "$(cat "$p/name")" = com.redhat.spice.0 ]; then '
                        'ln -sf /dev/${p##*/} /tmp/spice-port; fi; done')
            start_agents()
            operation(FRONT)
            wait(lambda state: state['visible'])
            operation(SET_TEXT, 8, ord('A'))
            offer(MAX_TEXT, ord('C'))
            operation(VERIFY_TEXT, 8, ord('A'))
            operation(MENU, COPY)
            wait(lambda state: state['complete'])
            operation(VERIFY_TEXT, MAX_TEXT, ord('C'))
            record['checks'].append('64 KiB Copy through actual Cocoa menu; guest selection alone does not copy')

            operation(SET_TEXT, MAX_TEXT, ord('D'))
            operation(MENU, PASTE)
            wait(lambda state: not state['guest_text'] and state['ready'])
            copied = control.ssh(X_ENV + RUNTIME + 'usr/bin/xclip -selection clipboard -o | sha256sum').stdout
            assert hashlib.sha256(b'D' * MAX_TEXT).hexdigest().encode() in copied
            wait(lambda state: state['complete'])
            record['checks'].append('64 KiB Paste through actual Cocoa menu and Xorg selection retrieval')

            offer(1024, ord('R'))
            control.ssh('kill -STOP $(cat /tmp/vdagent.pid)')
            operation(MENU, COPY)
            operation(SET_TEXT, 17, ord('B'))
            control.ssh('kill -CONT $(cat /tmp/vdagent.pid)')
            wait(lambda state: state['complete'])
            operation(VERIFY_TEXT, 17, ord('B'))
            record['checks'].append('host revision change rejects delayed Copy')

            control.ssh('kill -STOP $(cat /tmp/vdagent.pid)')
            operation(MENU, COPY)
            guest.operation(PAUSE, 1)
            wait(lambda state: state['failed'] and not state['ready'])
            operation(VERIFY_TEXT, 17, ord('B'))
            guest.operation(PAUSE, 0)
            control.ssh('kill -CONT $(cat /tmp/vdagent.pid)')
            wait(lambda state: state['ready'])
            operation(VERIFY_TEXT, 17, ord('B'))
            record['checks'].append('pause cancels Copy and late response cannot replace host text')

            control.ssh('kill $(cat /tmp/vdagentd.pid)')
            wait(lambda state: not state['connected'])
            (output / 'agent-disconnect.log').write_bytes(control.ssh('cat /tmp/vdagent.log /tmp/vdagentd.log').stdout)
            start_agents()
            offer(23, ord('F'))
            operation(MENU, COPY)
            wait(lambda state: state['complete'])
            operation(VERIFY_TEXT, 23, ord('F'))
            record['checks'].append('daemon and desktop client reconnect with a D-Bus session')
            start = len(guest.stderr)
            guest.operation(11)  # Existing immutable display snapshot capture.
            guest.expect(b'INPUT_CAPTURED', start=start, diagnostic=True)
            shutil.copyfile(capture, output / 'desktop.ppm')
            (output / 'agent-reconnected.log').write_bytes(control.ssh('cat /tmp/vdagent.log /tmp/vdagentd.log').stdout)
            assert b'segfault at' not in bytes(guest.stdout)
            control.ssh('poweroff', success=None)
            guest.finish()
            record['passed'] = True
        finally:
            guest.close()
            guest.pump(0)
            record['source_disk_unchanged'] = digest(args.rootfs) == record['sha256']['rootfs']
            (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    assert record['source_disk_unchanged']
    print('Cocoa/Xorg clipboard acceptance passed:', output)


if __name__ == '__main__':
    main()
