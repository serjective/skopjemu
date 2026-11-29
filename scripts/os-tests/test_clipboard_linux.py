#!/usr/bin/env python3
"""Real Linux X11/spice-vdagent text clipboard acceptance; no host pasteboard use."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client
from test_linux import ROOT
from test_shared_fs_linux import LoggedGuest, digest
from test_pc_guest_agent import rejected

PROMPT = b'clipboard# '


def command(guest, text):
    start = len(guest.stdout)
    marker = f'CLIPBOARD_COMMAND_{start}'
    guest.send((text + '; status=$?; echo ' + marker + ':$status\n').encode())
    guest.expect(('\r\n' + marker + ':').encode(), start=start, timeout=120)
    guest.expect(PROMPT, start=start, timeout=120)
    report = bytes(guest.stdout[start:])
    assert ('\r\n' + marker + ':0\r\n').encode() in report, report
    return report


def await_status(guest, client, predicate, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        guest.pump(.02)
        status = client.request({'command': 'clipboard.status'})['clipboard']
        if predicate(status):
            return status
    command(guest, 'cat /tmp/xvfb.log /tmp/vdagentd.log /tmp/vdagent.log')
    raise AssertionError(f'clipboard status timed out: {status}')


def copy(guest, client, expected):
    await_status(guest, client, lambda s: s['ready'] and s['guest_text'])
    client.request({'command': 'clipboard.copy'})
    state = await_status(guest, client, lambda s: s['phase'] in ('complete', 'failed'))
    assert state['phase'] == 'complete', state
    received = client.request({'command': 'clipboard.take'})
    assert base64.b64decode(received['text_base64'], validate=True) == expected
    rejected(client, {'command': 'clipboard.take'})


def start_agent(guest, client):
    # Xvfb can still be loading its libraries when a software-engine guest
    # reaches the shell. Complete an X11 selection round-trip before starting
    # vdagent, which exits immediately if XOpenDisplay fails. SECONDARY is local.
    command(guest, 'while [ ! -S /tmp/.X11-unix/X0 ]; do /bin/busybox sleep 0.1; done; '
        'xclip -selection secondary -i /dev/null')
    command(guest, 'start-clipboard-agent >/tmp/vdagent.log 2>&1 & echo $! >/tmp/vdagent.pid')
    return await_status(guest, client, lambda s: s['ready'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'fixture', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    binary, fixture, output = args.binary.resolve(), args.fixture.resolve(), args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((fixture / 'manifest.json').read_text())
    arm = manifest['architecture'] == 'aarch64'
    assert digest(fixture / 'kernel') == manifest['kernel_sha256']
    assert digest(fixture / 'init.cpio') == manifest['initrd_sha256']
    started = time.monotonic()
    record = {'passed': False, 'binary_sha256': digest(binary), 'fixture': manifest}
    (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    with tempfile.TemporaryDirectory(prefix='clipboard-linux-', dir=ROOT / 'build') as temporary:
        monitor = Path(temporary) / 'monitor'
        argv = [str(binary), '--kernel', str(fixture / 'kernel'), '--initrd', str(fixture / 'init.cpio'),
            '--backend', 'hvf' if arm else 'jit', '--ram-mib', '1024', '--clipboard',
            '--monitor-dir', str(monitor), '--timeout-ms', '1800000',
            '--append', 'console=' + ('ttyAMA0' if arm else 'ttyS0,115200') + ' nokaslr']
        if arm:
            argv += ['--machine', 'virt-aarch64-v2']
        guest = LoggedGuest(argv, output, 0)
        try:
            guest.expect(PROMPT, timeout=900)
            with Client(monitor) as client:
                assert b'0x1043' in command(guest, 'cat /sys/bus/pci/devices/0000:00:0e.0/device')
                start_agent(guest, client)
                rejected(client, {'command': 'clipboard.copy'})
                rejected(client, {'command': 'clipboard.take'})
                sample = 'Macedonia 🙂\nsecond line\n'
                command(guest, "printf '%s' '" + sample.replace('\n', '\\n') + "' | /bin/busybox printf '%b' \"$(cat)\" >/tmp/source")
                # A regular X11 selection owner supplies the text on demand.
                command(guest, 'xclip -selection clipboard -i /tmp/source')
                await_status(guest, client, lambda s: s['guest_text'])
                rejected(client, {'command': 'clipboard.take'})
                copy(guest, client, sample.encode())
                pasted = ('host text π\n' * 100)
                client.request({'command': 'clipboard.paste', 'text': pasted})
                await_status(guest, client, lambda s: s['phase'] == 'offered')
                report = command(guest, 'xclip -selection clipboard -o >/tmp/from-host && /bin/busybox sha256sum /tmp/from-host')
                assert hashlib.sha256(pasted.encode()).hexdigest().encode() in report
                await_status(guest, client, lambda s: s['phase'] == 'complete')
                # PRIMARY remains local, and unsolicited selection changes/data
                # never produce a host result without an explicit Copy.
                command(guest, 'echo primary-only | xclip -selection primary')
                assert not client.request({'command': 'clipboard.status'})['clipboard']['guest_text']
                rejected(client, {'command': 'clipboard.take'})
                client.request({'command': 'clipboard.paste', 'text': ''})
                await_status(guest, client, lambda s: s['phase'] == 'offered')
                report = command(guest, 'xclip -selection clipboard -o >/tmp/empty && [ ! -s /tmp/empty ]')
                rejected(client, {'command': 'clipboard.paste', 'text': 'bad\0text'})
                command(guest, '( i=0; while [ "$i" -lt 1000 ]; do printf "Macedonia text\\n"; i=$((i+1)); done ) >/tmp/large; xclip -selection clipboard -i /tmp/large')
                copy(guest, client, b'Macedonia text\n' * 1000)
                client.request({'command': 'clipboard.copy'})
                await_status(guest, client, lambda s: s['phase'] == 'complete')
                client.request({'command': 'pause'})
                rejected(client, {'command': 'clipboard.copy'})
                rejected(client, {'command': 'clipboard.paste', 'text': 'paused'})
                rejected(client, {'command': 'clipboard.take'})
                client.request({'command': 'resume'})
                rejected(client, {'command': 'clipboard.take'})
                command(guest, 'kill $(cat /tmp/vdagentd.pid)')
                await_status(guest, client, lambda s: not s['connected'])
                rejected(client, {'command': 'clipboard.copy'})
                if arm:
                    start = len(guest.stdout)
                    client.request({'command': 'reset'})
                    guest.expect(PROMPT, start=start, timeout=120)
                else:
                    command(guest, 'spice-vdagentd -x -d -f -u /dev/null -s /tmp/spice-port -S /run/spice-vdagentd.sock >/tmp/vdagentd.log 2>&1 & echo $! >/tmp/vdagentd.pid')
                start_agent(guest, client)
                command(guest, 'printf fresh | xclip -selection clipboard')
                copy(guest, client, b'fresh')
                command(guest, '/bin/busybox kill -STOP $(cat /tmp/vdagent.pid)')
                client.request({'command': 'clipboard.copy'})
                client.request({'command': 'quit'})
                guest.finish()
                assert guest.process.returncode == 0
                cleanup_fault = any(b'spice-vdagent[' in line and b'segfault at' in line
                                    for line in bytes(guest.stdout).splitlines())
                record.update(passed=True, guest_agent_cleanup_fault=cleanup_fault,
                              elapsed_seconds=time.monotonic() - started)
        finally:
            guest.close()
            (output / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    print(manifest['architecture'], 'explicit X11 clipboard acceptance passed', flush=True)


if __name__ == '__main__':
    main()
