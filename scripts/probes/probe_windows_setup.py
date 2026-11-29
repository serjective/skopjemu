#!/usr/bin/env python3
"""Check pinned Windows Setup navigation and capture read-only storage diagnostics.

Uses input-session-test, not the production serial CLI. The navigation checks
compare independently captured title pixels from the documented English Arm64
media. Diagnostic console frames require review; they are not installation tests.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_gpu import read_ppm
from test_input import InputGuest, KEY, ABSOLUTE, BUTTON, STOP, ENTER, LEFT_SHIFT

# Host test protocol, deliberately independent of guest HID and host keycodes.
# Keep these in agreement with fixture_key() in tests/frontend/input/input_session.yugo.
LETTER_FIRST = 64
DIGIT_FIRST = 96
SPACE, F10, MINUS, SLASH = 12, 14, 15, 16
CAPTURE = 11
ABSOLUTE_MAX = 32767  # portable normalized pointer extent, inclusive
FRAME_SIZE = (800, 600)
TITLE_RECT = (88, 88, 630, 82)  # x/y/width/height in guest pixels; excludes controls
TITLE_DIGESTS = {
    'language': '6407f441876936e0a961b1b24314fadbb3f571322c99bc2e3acdde6492d7b39d',
    'keyboard': 'de86736563771ed243a6422d5a64a30741da16639c811ce8379efdd248ef2318',
    'option': 'dea15cc34d7623416481ebac61e35f8ce22ec75814f81ca194243fc9f41b97cd',
}
MEDIA_SHA256 = '8992f2d2cfd2fa647e579e9eb31fc21f34da8333c29b6170fde17d2ed6623e9c'
DISK_BYTES = 64 * 1024**3  # sparse capacity only; no installation or base writes
BOOT_SECONDS = 180
PAGE_SECONDS = 30
CAPTURE_SECONDS = 10
POLL_SECONDS = 2  # owned snapshots only, no live guest RAM inspection
KEY_SECONDS = 0.03  # pace reports below the bounded session/HID queue capacities
CONSOLE_SECONDS = 3  # settle before evidence capture, not a success assertion
LIFETIME_MS = 10 * 60 * 1000  # outer fail-safe; individual operations are bounded


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def title_digest(path):
    width, height, pixels = read_ppm(path)
    if (width, height) != FRAME_SIZE:
        return None
    x, y, columns, rows = TITLE_RECT
    crop = b''.join(pixels[((y + row) * width + x) * 3:
                          ((y + row) * width + x + columns) * 3] for row in range(rows))
    return hashlib.sha256(crop).hexdigest()


class Probe:
    def __init__(self, guest, output):
        self.guest = guest
        self.output = output
        self.events = []
        self.started = time.monotonic()
        self.wall_started = time.time()

    def record(self, action, **fields):
        self.events.append(dict(action=action, awake_seconds=time.monotonic() - self.started, **fields))

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.guest.pump()
            assert self.guest.process.poll() is None, bytes(self.guest.stderr)

    def capture(self, name):
        current = self.output / 'current.ppm'
        assert not current.exists(), 'previous capture was not moved'
        start = len(self.guest.stderr)
        self.guest.operation(CAPTURE)
        self.guest.expect(b'INPUT_CAPTURED', diagnostic=True, start=start, timeout=CAPTURE_SECONDS)
        target = self.output / (name + '.ppm')
        assert not target.exists(), target
        current.rename(target)
        self.record('capture', file=target.name, sha256=digest(target))
        return target

    def page(self, name, label, seconds=PAGE_SECONDS):
        deadline = time.monotonic() + seconds
        attempt = 0
        while time.monotonic() < deadline:
            self.wait(POLL_SECONDS)
            frame = self.capture(f'{label}-{attempt:03}')
            if title_digest(frame) == TITLE_DIGESTS[name]:
                self.record('page', page=name, file=frame.name)
                return
            attempt += 1
        raise AssertionError(f'{name} page did not appear; inspect saved captures')

    def click(self, x, y):
        width, height = FRAME_SIZE
        assert 0 <= x < width and 0 <= y < height
        self.guest.operation(ABSOLUTE, round(x * ABSOLUTE_MAX / (width - 1)),
                             round(y * ABSOLUTE_MAX / (height - 1)))
        self.guest.operation(BUTTON, 0, 1)  # test button0 is the left button
        self.guest.operation(BUTTON, 0, 0)
        self.record('click', x=x, y=y)

    def command(self, text, label):
        # Physical US-layout key presses, not clipboard/text injection. Setup's
        # default US keyboard is retained, and only this small alphabet is used.
        controls = {' ': SPACE, '\n': ENTER, '-': MINUS, '/': SLASH, '\\': 17, ';': 18, '.': 19, '=': 20}
        shifted = {':': 18, '>': 19, '_': MINUS}
        self.record('command', text=text)
        for character in text + '\n':
            if 'a' <= character <= 'z':
                key = LETTER_FIRST + ord(character) - ord('a')
            elif '0' <= character <= '9':
                key = DIGIT_FIRST + ord(character) - ord('0')
            else:
                key = shifted[character] if character in shifted else controls[character]
            if character in shifted:
                self.guest.operation(KEY, LEFT_SHIFT, 1)
            self.guest.press(key)
            if character in shifted:
                self.guest.operation(KEY, LEFT_SHIFT, 0)
            self.wait(KEY_SECONDS)
        self.wait(CONSOLE_SECONDS)
        self.capture(label)

    def run(self):
        # No disk boot option number is assumed. Start the serial boot key only
        # after firmware has handed control to this optical installation medium.
        self.guest.expect(b'BdsDxe: starting Boot', timeout=PAGE_SECONDS)
        for _ in range(25):  # 25 seconds covers the optical "press any key" prompt
            self.guest.send(b' ')
            self.wait(1)
        self.page('language', 'language', BOOT_SECONDS)
        self.guest.press(ENTER)
        self.page('keyboard', 'keyboard')
        self.click(556, 536)  # Back button center in the verified keyboard page
        self.page('language', 'pointer-back')
        self.click(662, 536)  # Next button center in the verified language page
        self.page('keyboard', 'pointer-next')
        self.guest.press(ENTER)
        self.page('option', 'option')
        self.record('navigation_passed')

        # Setup's normal diagnostic shortcut permits inspection without accepting
        # an installation, changing requirements or writing an installation disk.
        self.guest.operation(KEY, LEFT_SHIFT, 1)
        self.guest.press(F10)
        self.guest.operation(KEY, LEFT_SHIFT, 0)
        self.wait(CONSOLE_SECONDS)
        self.capture('console')
        self.command('diskpart', 'diskpart')
        self.command('list disk', 'disks')
        self.command('list volume', 'volumes')
        self.command('exit', 'diskpart-exit')
        self.command('pnputil /enum-devices /problem /bus pci /deviceids', 'pci-problems')
        self.record('diagnostics_captured_for_review')
        self.guest.operation(STOP)
        self.guest.finish()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'variables-template', 'media', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    inputs = {name: dict(path=str(getattr(args, name).resolve()), sha256=digest(getattr(args, name)))
              for name in ('binary', 'firmware', 'variables_template', 'media')}
    if inputs['media']['sha256'] != MEDIA_SHA256:
        parser.error('navigation pixels are pinned to the documented English Arm64 media')
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    shutil.copyfile(args.variables_template, output / 'vars.fd')
    disk = output / 'blank.raw'
    with disk.open('xb') as stream:
        stream.truncate(DISK_BYTES)
    command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--pmu', 'cycles',
               '--cpus', '4', '--ram-mib', '4096', '--display', 'headless', '--gpu', 'ramfb',
               '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(output / 'vars.fd'),
               '--cdrom', str(args.media.resolve()), '--disk', str(disk), '--disk-ephemeral',
               '--screenshot', str(output / 'current.ppm'), '--timeout-ms', str(LIFETIME_MS)]
    (output / 'launch.json').write_text(json.dumps(dict(inputs=inputs, command=command), indent=2) + '\n')
    guest = InputGuest(command)
    probe = Probe(guest, output)
    try:
        probe.run()
        awake = time.monotonic() - probe.started
        wall = time.time() - probe.wall_started
        assert abs(wall - awake) < 3, 'host sleep interrupted the probe; do not compare this run'
        assert b'INPUT_OVERFLOW' not in guest.stderr and b'INPUT_INACTIVE' not in guest.stderr
        print('Windows Setup keyboard/pointer navigation PASS; review console captures for storage findings')
    finally:
        guest.close()
        (output / 'serial.log').write_bytes(guest.stdout)
        (output / 'diagnostics.log').write_bytes(guest.stderr)
        (output / 'result.json').write_text(json.dumps(dict(
            exit_code=guest.process.returncode, events=probe.events,
            awake_seconds=time.monotonic() - probe.started,
            wall_seconds=time.time() - probe.wall_started), indent=2) + '\n')


if __name__ == '__main__':
    main()
