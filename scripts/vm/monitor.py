#!/usr/bin/env python3
"""Interactive and one-command client for Skopjemu's local monitor (protocol 2)."""
import argparse
import base64
import collections
import json
from pathlib import Path
import shlex
import socket
import sys
import time

GREETING_VERSION = 1  # the greeting's "skopjemu" field: the greeting format, unchanged
PROTOCOL_VERSION = 2
EVENT_QUEUE_LIMIT = 256  # unsolicited state/debug events retained for next_event()
WAIT_MARGIN_SECONDS = 5  # client allowance beyond a server-side timeout_ms
GUEST_REQUEST_SECONDS = 10  # guest_agent.request_timeout_ns: sync and capability stages
MAX_REPLY_BYTES = 128 * 1024  # agent caches, transfer errors/paths and device state
COMMAND_TIMEOUT_SECONDS = 30
SUSPEND_TIMEOUT_SECONDS = 300  # RAM write and flush; status remains available on another connection
GUEST_POWER_TIMEOUT_SECONDS = 75  # up to 10 seconds for sync/info plus 60 for the OS transition
HELP = '''status                         VM, power button, USB disk and optical-drive state
pause | resume | reset         VM lifecycle controls
net status [ADAPTER]           adapters, link state and live forwarding rules
net link up|down [ADAPTER]     connect/disconnect an adapter's virtual network cable
net forward add RULE [ADAPTER] add tcp|udp:HOST:PORT-GUEST:PORT (HOST/GUEST empty, IPv4 or [IPv6])
net forward remove LISTENER [ADAPTER]
                               remove tcp|udp:HOST:PORT; ADAPTER is an adapter id
guest put "HOST" "GUEST"         upload a file (replaces guest destination; max 64 MiB)
guest get "GUEST" "HOST"         download to a new host file (max 64 MiB)
guest transfer status          progress, result and cleanup state
guest transfer cancel          cancel the current copy; destination may be incomplete
guest status                   guest-agent connection, readiness and cached network information
guest ping                     check guest-agent responsiveness
guest network                  request fresh guest network-interface information
guest info                     request agent version and supported commands
guest shutdown | guest reboot  request normal OS shutdown/reboot and wait for its transition
guest time sync                explicitly synchronize the guest clock with the host
fs stats                       per-operation filesystem timing (--share-profile)
clipboard status               clipboard agent readiness and transfer state
clipboard copy                 request guest text; retrieve with clipboard take
clipboard take                 consume a completed copy as text_base64
clipboard paste "TEXT"         explicitly offer UTF-8 text to the guest
balloon status                 guest memory statistics and balloon progress
balloon target MIB             request this much RAM left for the guest
powerdown                      press the ACPI power button; guest chooses shutdown policy
usb list                       USB disk status, path and mode
usb attach ro|rw|temp "PATH"    attach an existing disk image (auto detection)
usb attach-format FORMAT MODE "PATH"  select auto|raw|qcow2|vhdx explicitly
usb eject                      flush and eject; unmount inside the guest first
cdrom status                   optical media, tray and guest lock state
cdrom eject                    unload ISO; unmount inside the guest first
cdrom insert "PATH" [image|folder]   insert into an empty/open drive
cdrom replace "PATH" [image|folder]  prepare and replace the current disc
cdrom cancel                       cancel uncommitted preparation
suspend "PREFIX"               save a resumable VM and exit the emulator
capture "PREFIX"               save diagnostics and RAM; leaves the VM paused
quit                           stop the emulator (does not shut down the guest OS)
screen info                    scanout size, revisions and pointer capability
screen capture "PATH" [nocursor]  write the current scanout to a new PPM file
screen wait changed|stable MS  wait (up to 30 s) for a change, or MS milliseconds without one
input status                   keyboard/pointer availability and pointer mode
key NAME [NAME...]             tap a key chord, e.g. key ctrl alt delete
type "TEXT"                    type ASCII text as US-layout key presses
move X Y                       move the absolute pointer to guest pixel X,Y
click [left|right|middle] [N]  click a pointer button N times (default left, once)
scroll DY [DX]                 wheel detents; positive DY scrolls up
release                        release every held key and button
serial read [OFFSET]           show retained serial output from OFFSET
serial write "TEXT"            send UTF-8 bytes; \\n, \\r, \\t and \\\\ are escapes
serial wait "TEXT"             wait (up to 30 s) for TEXT in new serial output
describe                       machine-readable command schema
exit                           disconnect this monitor; leave the VM running
help                           show this list'''


class MonitorError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code  # monitor error code, e.g. 'unavailable'; None for client-side failures


def endpoint(target):
    path = Path(target).expanduser().resolve()
    if path.is_file():
        profile = json.loads(path.read_text())
        setting = profile.get('monitor')
        if not isinstance(setting, str) or not setting:
            raise MonitorError('profile has no monitor directory; pass the directory used with --monitor-dir')
        path = (path.parent / Path(setting).expanduser()).resolve()
    return path / 'control.sock'


INTERACTIVE_WAIT_MS = 30 * 1000


def integer(text, name):
    try:
        return int(text, 0)
    except ValueError as error:
        raise MonitorError(f'{name} must be an integer') from error


def unescape(text):
    escapes = {'n': '\n', 'r': '\r', 't': '\t', '\\': '\\'}
    result, index = [], 0
    while index < len(text):
        if text[index] == '\\' and index + 1 < len(text) and text[index + 1] in escapes:
            result.append(escapes[text[index + 1]])
            index += 2
        else:
            result.append(text[index])
            index += 1
    return ''.join(result).encode()


def version2_request(words):
    if words == ['describe']:
        return {'command': 'describe'}
    if words in (['screen', 'info'], ['input', 'status']):
        return {'command': words[0] + '.' + words[1]}
    if len(words) in (3, 4) and words[:2] == ['screen', 'capture'] and words[2]:
        request = {'command': 'screen.capture', 'path': str(Path(words[2]).expanduser().absolute())}
        if len(words) == 4:
            if words[3] != 'nocursor':
                raise MonitorError('screen capture accepts only the nocursor option')
            request['cursor'] = False
        return request
    if len(words) == 4 and words[:2] == ['screen', 'wait'] and words[2] in ('changed', 'stable'):
        request = {'command': 'screen.wait', 'condition': words[2], 'timeout_ms': INTERACTIVE_WAIT_MS}
        if words[2] == 'stable':
            request['stable_ms'] = integer(words[3], 'MS')
        return request
    if len(words) >= 2 and words[0] == 'key':
        return {'command': 'input.key', 'keys': words[1:]}
    if len(words) == 2 and words[0] == 'type':
        return {'command': 'input.type', 'text': words[1]}
    if len(words) == 3 and words[0] == 'move':
        return {'command': 'input.pointer.move', 'x': integer(words[1], 'X'), 'y': integer(words[2], 'Y')}
    if words and words[0] == 'click' and len(words) <= 3:
        request = {'command': 'input.button', 'button': words[1] if len(words) > 1 else 'left'}
        if len(words) == 3:
            request['count'] = integer(words[2], 'N')
        return request
    if words and words[0] == 'scroll' and len(words) in (2, 3):
        request = {'command': 'input.scroll', 'dy': integer(words[1], 'DY')}
        if len(words) == 3:
            request['dx'] = integer(words[2], 'DX')
        return request
    if words == ['release']:
        return {'command': 'input.release_all'}
    if words and words[:2] == ['serial', 'read'] and len(words) <= 3:
        request = {'command': 'serial.read'}
        if len(words) == 3:
            request['offset'] = integer(words[2], 'OFFSET')
        return request
    if len(words) == 3 and words[:2] == ['serial', 'write']:
        return {'command': 'serial.write', 'data_base64': encode_bytes(unescape(words[2]))}
    if len(words) == 3 and words[:2] == ['serial', 'wait']:
        return {'command': 'serial.wait', 'pattern_base64': encode_bytes(unescape(words[2])),
                'timeout_ms': INTERACTIVE_WAIT_MS}
    return None


def with_adapter(request, rest):
    if rest:
        request['adapter'] = rest[0]
    return request


def command_request(command):
    words = shlex.split(command)
    request = version2_request(words)
    if request is not None:
        return request
    if words == ['fs', 'stats']:
        return {'command': 'fs.stats'}
    if len(words) == 2 and words[0] == 'clipboard' and words[1] in ('status', 'copy', 'take'):
        return {'command': 'clipboard.' + words[1]}
    if len(words) == 3 and words[:2] == ['clipboard', 'paste']:
        return {'command': 'clipboard.paste', 'text': words[2]}
    if words in (['guest', 'transfer', 'status'], ['guest', 'transfer', 'cancel']):
        return {'command': 'guest.transfer.' + words[2]}
    if len(words) == 4 and words[0] == 'guest' and words[1] in ('put', 'get') and words[2] and words[3]:
        host, guest = (words[2], words[3]) if words[1] == 'put' else (words[3], words[2])
        # Preserve the final path component so exclusive download creation can
        # reject symlinks, including ones whose target does not exist yet.
        return {'command': 'guest.' + words[1], 'path': str(Path(host).expanduser().absolute()), 'guest_path': guest}
    # An optional trailing adapter id selects one of several network
    # adapters; without it the first adapter is addressed.
    if words[:2] == ['net', 'status'] and len(words) in (2, 3):
        return with_adapter({'command': 'net.status'}, words[2:])
    if words[:2] == ['net', 'link'] and len(words) in (3, 4) and words[2] in ('up', 'down'):
        return with_adapter({'command': 'net.link', 'mode': words[2]}, words[3:])
    if (words[:2] == ['net', 'forward'] and len(words) in (4, 5) and words[2] in ('add', 'remove')
            and words[3]):
        return with_adapter({'command': 'net.forward.' + words[2], 'rule': words[3]}, words[4:])
    if words == ['guest', 'time', 'sync']:
        return {'command': 'guest.time.sync'}
    if len(words) == 2 and words[0] == 'guest' and words[1] in ('status', 'ping', 'network', 'info', 'shutdown', 'reboot'):
        return {'command': 'guest.' + words[1]}
    if words == ['balloon', 'status']:
        return {'command': 'balloon.status'}
    if len(words) == 3 and words[:2] == ['balloon', 'target']:
        if not words[2].isascii() or not words[2].isdigit() or not 1 <= int(words[2]) <= 2147483647:
            raise ValueError('balloon target requires a positive integer MiB value')
        return {'command': 'balloon.target', 'target_mib': int(words[2])}
    if len(words) == 1 and words[0] in ('status', 'pause', 'resume', 'reset', 'powerdown', 'quit'):
        return {'command': words[0]}
    if words in (['cdrom', 'status'], ['cdrom', 'eject'], ['cdrom', 'cancel']):
        return {'command': 'cdrom.' + words[1]}
    if len(words) in (3, 4) and words[0] == 'cdrom' and words[1] in ('insert', 'replace') and words[2]:
        source = words[3] if len(words) == 4 else 'image'
        if source not in ('image', 'folder'):
            raise ValueError('media source must be image or folder')
        return {'command': 'cdrom.' + words[1], 'path': str(Path(words[2]).expanduser().resolve()), 'source': source}
    if words == ['usb', 'list']:
        return {'command': 'usb.list'}
    if words == ['usb', 'eject']:
        return {'command': 'usb.eject'}
    if len(words) == 4 and words[:2] == ['usb', 'attach'] and words[2] in ('ro', 'rw', 'temp'):
        return {'command': 'usb.attach', 'mode': words[2], 'path': str(Path(words[3]).expanduser().resolve())}
    if (len(words) == 5 and words[:2] == ['usb', 'attach-format']
            and words[2] in ('auto', 'raw', 'qcow2', 'vhdx') and words[3] in ('ro', 'rw', 'temp')):
        return {'command': 'usb.attach', 'format': words[2], 'mode': words[3],
                'path': str(Path(words[4]).expanduser().resolve())}
    if len(words) == 2 and words[0] in ('capture', 'suspend'):
        if not words[1]:
            raise MonitorError('save prefix must not be empty')
        return {'command': words[0], 'path': str(Path(words[1]).expanduser().resolve())}
    raise MonitorError('unknown command or arguments; type help')


class Client:
    def __init__(self, target, timeout=COMMAND_TIMEOUT_SECONDS):
        self.socket = socket.socket(socket.AF_UNIX)
        self.timeout = timeout
        self.buffer = bytearray()
        self.next_id = 1
        self.events = collections.deque(maxlen=EVENT_QUEUE_LIMIT)
        try:
            self.socket.settimeout(timeout)
            self.socket.connect(str(endpoint(target)))
            hello = self.receive(time.monotonic() + timeout)
            if hello.get('skopjemu') != GREETING_VERSION:
                raise MonitorError('unsupported Skopjemu monitor greeting')
            # Every connection speaks protocol 2 from the greeting on. An older
            # emulator also offers protocol 1 and starts every connection in it,
            # which this client no longer speaks.
            versions = hello.get('versions')
            if versions != [PROTOCOL_VERSION]:
                raise MonitorError(f'this emulator offers monitor protocols {versions}; '
                                   f'this client speaks only protocol {PROTOCOL_VERSION} (rebuild the emulator)')
            self.greeting = hello
            self.commands = hello.get('commands', [])
        except BaseException:
            self.socket.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self.socket.close()

    def receive(self, deadline):
        while True:
            newline = self.buffer.find(b'\n')
            if newline >= 0:
                line = bytes(self.buffer[:newline])
                del self.buffer[:newline + 1]
                return json.loads(line)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MonitorError('monitor timed out; an accepted operation may still be pending (query status)')
            self.socket.settimeout(remaining)
            try:
                block = self.socket.recv(4096)
            except TimeoutError as error:
                raise MonitorError('monitor timed out; an accepted operation may still be pending (query status)') from error
            if not block:
                raise MonitorError('monitor disconnected')
            self.buffer.extend(block)
            if len(self.buffer) > MAX_REPLY_BYTES:
                raise MonitorError('monitor reply exceeds client bound')

    def next_event(self, timeout=None):
        if self.events:
            return self.events.popleft()
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            reply = self.receive(deadline)
            if 'event' in reply and reply.get('event') != 'completed':
                return reply

    def request_timeout(self, request):
        timeout = self.timeout
        if request['command'] in ('guest.shutdown', 'guest.reboot'):
            timeout = max(timeout, GUEST_POWER_TIMEOUT_SECONDS)
        if request['command'] in ('suspend', 'cdrom.insert', 'cdrom.replace'):
            timeout = max(timeout, SUSPEND_TIMEOUT_SECONDS)
        if 'timeout_ms' in request:
            timeout = max(timeout, request['timeout_ms'] / 1000 + WAIT_MARGIN_SECONDS)
        if request['command'] == 'guest.exec':
            # Agent synchronization/capability checks precede the command's own
            # timeout (default 30 s) and share a further ten-second budget.
            timeout = max(timeout, request.get('timeout_ms', 30000) / 1000 + GUEST_REQUEST_SECONDS + WAIT_MARGIN_SECONDS)
        if request['command'] == 'input.type':
            # Each character is held, then followed by the inter-key interval.
            per_key = request.get('hold_ms', 20) + request.get('interval_ms', 10)
            timeout = max(timeout, len(request.get('text', '')) * per_key / 1000 + WAIT_MARGIN_SECONDS)
        return timeout

    def request(self, request, timeout=None):
        identifier = self.next_id
        self.next_id += 1
        self.socket.settimeout(self.timeout)
        self.socket.sendall(json.dumps(dict(request, id=identifier), ensure_ascii=True).encode() + b'\n')
        deadline = time.monotonic() + (self.request_timeout(request) if timeout is None else timeout)
        while True:
            reply = self.receive(deadline)
            if reply.get('id') != identifier:
                # Unsolicited state/debug events; status always gives a current snapshot.
                if 'event' in reply and reply.get('event') != 'completed':
                    self.events.append(reply)
                continue
            if 'error' in reply:
                raise MonitorError(reply['error']['message'], reply['error'].get('code'))
            if 'return' in reply:
                return reply['return']
            if reply.get('event') == 'completed':
                if not reply['success']:
                    raise MonitorError(reply['message'], 'failed')
                return {'completed': True, 'message': reply['message']}
            if request['command'] in ('guest.put', 'guest.get') and reply.get('accepted'):
                return {'accepted': True, 'message': 'File transfer started; use guest transfer status or guest transfer cancel.'}
            if request['command'] == 'quit' and reply.get('accepted'):
                return {'accepted': True, 'message': 'Emulator stop requested.'}


def encode_bytes(data):
    return base64.b64encode(data).decode('ascii')


def decode_bytes(text):
    return base64.b64decode(text.encode('ascii'), validate=True)


def show(reply):
    if 'data_base64' in reply:
        reply = dict(reply)
        reply['data'] = decode_bytes(reply.pop('data_base64')).decode('utf-8', errors='replace')
    print(json.dumps(reply, indent=2, ensure_ascii=False))


def run(target, command=None):
    with Client(target) as client:
        if command is not None:
            show(client.request(command_request(command)))
            return 0
        try:
            import readline  # session-local editing/history; no history file with private paths
        except ImportError:
            pass
        print('Skopjemu monitor. Type help; exit disconnects without stopping the VM.')
        while True:
            try:
                line = input('(skopjemu) ').strip()
                if not line:
                    continue
                if line == 'exit':
                    return 0
                if line in ('help', '?'):
                    print(HELP)
                    continue
                request = command_request(line)
                show(client.request(request))
                if request['command'] in ('quit', 'suspend'):
                    return 0
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            except (MonitorError, ValueError) as error:
                print(str(error), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('target', help='monitor directory or saved VM profile containing monitor')
    parser.add_argument('-c', '--command', help='execute one quoted command and disconnect')
    args = parser.parse_args()
    try:
        return run(args.target, args.command)
    except (MonitorError, OSError, ValueError) as error:
        print(f'monitor: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
