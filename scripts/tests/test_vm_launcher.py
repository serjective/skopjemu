#!/usr/bin/env python3
from contextlib import contextmanager
import copy
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import Mock

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from vm import parser
from vm_config import ConfigError, load_profile
from monitor import Client, MonitorError, command_request, endpoint

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / 'scripts/vm/vm.py'


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='vm-', dir=ROOT / 'build')
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.config = self.directory / 'vm.json'
        for name in ('emu', 'tpm-bin'):
            path = self.directory / name
            shutil.copyfile(ROOT / 'tests/fixtures/launcher_process.py', path)
            path.chmod(0o700)
        for name in ('code.fd', 'vars.fd', 'disk.raw', 'data.iso', 'install.iso'):
            (self.directory / name).write_bytes(b'private fixture ' + name.encode())
        (self.directory / 'tpm').mkdir()
        self.data = {
            'version': 1, 'name': 'Disposable VM', 'binary': 'emu',
            'machine': 'virt-aarch64-v2', 'cpu': {'count': 4, 'pmu': 'cycles'},
            'memory_mib': 4096, 'firmware': {'code': 'code.fd', 'variables': 'vars.fd'},
            'disk': {'path': 'disk.raw', 'interface': 'nvme', 'mode': 'persistent'},
            'display': {'backend': 'cocoa', 'adapter': 'ramfb', 'pointer': 'absolute'},
            'usb': True, 'network': {'mode': 'user'}, 'media': {'installer': 'install.iso'},
            'tpm': {'backend': 'swtpm', 'binary': 'tpm-bin', 'state': 'tpm'},
            'runtime': {'directory': 'runs'},
        }
        self.environment = dict(os.environ, SK_LAUNCH_TEST_EVENTS=str(self.directory / 'events'))
        self.save()

    def save(self):
        self.config.write_text(json.dumps(self.data))

    def test_usb_network_profile(self):
        self.data['network'] = {'device': 'usb-net', 'mode': 'user',
                                'forwards': ['tcp::2222-:22'], 'settings': {'hostname': 'usb-guest'}}
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--device') + 1],
                         'usb-net,backend=user,hostname=usb-guest,hostfwd=tcp::2222-:22')
        self.assertNotIn('--net', command)
        self.assertNotIn('--hostfwd', command)
        self.assertNotIn('--device', self.profile('--net', 'none').command())
        self.data['network'] = {'device': 'usb-net', 'mode': 'dgram',
                                'local': '/tmp/ncm,a.sock', 'remote': '/tmp/ncm-b.sock'}
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--device') + 1],
                         'usb-net,backend=dgram,local=/tmp/ncm,,a.sock,remote=/tmp/ncm-b.sock')

    def test_datagram_link_profile(self):
        # Paths keep their spelling (no symlink resolution: the peer compares
        # sender paths as written); a relative path is under the profile.
        self.data['network'] = {'mode': 'dgram', 'local': '/tmp/sk-link/a,b.sock', 'remote': 'links/b.sock',
                                'mac': '02:00:00:00:00:07'}
        self.save()
        command = self.profile().command()
        remote = os.path.abspath(self.directory / 'links/b.sock')
        self.assertEqual(command[command.index('--net') + 1],
                         f'dgram,local=/tmp/sk-link/a,,b.sock,remote={remote},mac=02:00:00:00:00:07')
        self.assertNotIn('--hostfwd', command)
        # An explicit override replaces the link for one run.
        command = self.profile('--net', 'user').command()
        self.assertEqual(command[command.index('--net') + 1], 'user,mac=02:00:00:00:00:07')
        self.assertNotIn('--net', self.profile('--net', 'none').command())
        original = copy.deepcopy(self.data)
        for change in (lambda d: d['network'].pop('remote'),
                       lambda d: d['network'].update(forwards=['tcp::2222-:22']),
                       lambda d: d['network'].update(mode='user')):
            self.data = copy.deepcopy(original)
            change(self.data)
            self.save()
            with self.assertRaises(ConfigError):
                self.profile()
        self.data = original

    def test_shared_folder_profile(self):
        self.data['shares'] = [{'tag': 'files', 'path': '.'},
                               {'tag': 'out', 'path': 'tpm', 'mode': 'persistent'}]
        self.data['share_uid'] = 2000
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--share') + 1], f'files={self.directory}')
        self.assertEqual(command[command.index('--share-rw') + 1], f'out={self.directory / "tpm"}')
        self.assertEqual(command[command.index('--share-uid') + 1], '2000')
        for invalid in ([{'tag': 'a' * 37, 'path': '.'}],
                        [{'tag': 'same', 'path': '.'}] * 2,
                        [{'tag': 'a', 'path': '.', 'mode': 'ephemeral'}],
                        [{'tag': 'a=b', 'path': '.'}]):
            self.data['shares'] = invalid
            self.save()
            with self.assertRaises(ConfigError):
                self.profile()

    def test_guest_agent_profile_override_and_monitor_commands(self):
        self.assertNotIn('--guest-agent', self.profile().command())
        self.data['guest_agent'] = True
        self.save()
        self.assertIn('--guest-agent', self.profile().command())
        self.assertNotIn('--guest-agent', self.profile('--no-guest-agent').command())
        for name in ('status', 'ping', 'network', 'info', 'shutdown', 'reboot'):
            self.assertEqual(command_request('guest ' + name), {'command': 'guest.' + name})
        self.assertEqual(command_request('guest time sync'), {'command': 'guest.time.sync'})
        for invalid in ('guest shutdown force', 'guest reboot now', 'guest time sync 123', 'guest time'):
            with self.assertRaises(MonitorError):
                command_request(invalid)
        with self.assertRaises(MonitorError):
            command_request('guest exec arbitrary')
        self.data['guest_agent'] = 'yes'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_clipboard_profile_and_explicit_commands(self):
        self.assertEqual(command_request('fs stats'), {'command': 'fs.stats'})
        self.assertNotIn('--clipboard', self.profile().command())
        self.data['clipboard'] = True
        self.save()
        self.assertIn('--clipboard', self.profile().command())
        self.assertNotIn('--clipboard', self.profile('--no-clipboard').command())
        for name in ('status', 'copy', 'take'):
            self.assertEqual(command_request('clipboard ' + name), {'command': 'clipboard.' + name})
        self.assertEqual(command_request('clipboard paste "hello π"'), {'command': 'clipboard.paste', 'text': 'hello π'})
        self.assertEqual(command_request('clipboard paste ""'), {'command': 'clipboard.paste', 'text': ''})
        for invalid in ('clipboard sync', 'clipboard copy automatic', 'clipboard paste'):
            with self.assertRaises(MonitorError):
                command_request(invalid)
        self.data['clipboard'] = 'yes'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_network_monitor_commands(self):
        self.assertEqual(command_request('net status'), {'command': 'net.status'})
        for mode in ('up', 'down'):
            self.assertEqual(command_request('net link ' + mode), {'command': 'net.link', 'mode': mode})
        for operation, rule in (('add', 'tcp::2222-:22'), ('remove', 'udp::5353')):
            self.assertEqual(command_request(f'net forward {operation} {rule}'),
                             {'command': 'net.forward.' + operation, 'rule': rule})
        # A trailing word names one of several network adapters (protocol 2).
        self.assertEqual(command_request('net status lan'), {'command': 'net.status', 'adapter': 'lan'})
        self.assertEqual(command_request('net link down lan'), {'command': 'net.link', 'mode': 'down', 'adapter': 'lan'})
        self.assertEqual(command_request('net forward add tcp::22-:22 wan'),
                         {'command': 'net.forward.add', 'rule': 'tcp::22-:22', 'adapter': 'wan'})
        for invalid in ('net link toggle', 'net link', 'net status lan extra', 'net forward add',
                        'net forward remove', 'net forward add ""', 'net forward add tcp::22-:22 wan extra'):
            with self.assertRaises(MonitorError):
                command_request(invalid)

    def test_guest_file_transfer_commands_preserve_guest_paths(self):
        host = str(self.directory / 'host file')
        guest = 'C:\\Temp\\guest file.bin'
        self.assertEqual(command_request(f'guest put "{host}" \'{guest}\''),
                         {'command': 'guest.put', 'path': host, 'guest_path': guest})
        self.assertEqual(command_request(f'guest get \'{guest}\' "{host}"'),
                         {'command': 'guest.get', 'path': host, 'guest_path': guest})
        for action in ('status', 'cancel'):
            self.assertEqual(command_request('guest transfer ' + action), {'command': 'guest.transfer.' + action})
        for invalid in ('guest put', 'guest get source', 'guest put "" /tmp/file',
                        'guest get /tmp/file ""', 'guest transfer cancel extra', 'guest put a b c'):
            with self.assertRaises(MonitorError):
                command_request(invalid)

    def test_guest_download_preserves_symlink_destination(self):
        destination = self.directory / 'dangling'
        destination.symlink_to(self.directory / 'missing')
        self.assertEqual(command_request(f'guest get /tmp/file "{destination}"')['path'], str(destination))

    def test_monitor_receives_large_status_and_keeps_reply_bound(self):
        # Cached guest data plus transfer errors can exceed the old 64-KiB
        # reply limit. Larger unbounded replies must still be rejected.
        for size in (80 * 1024, 160 * 1024):
            reply = {'id': 1, 'return': {'data': 'x' * size}}
            wire = json.dumps(reply).encode() + b'\n'
            client = object.__new__(Client)
            client.socket = Mock()
            client.buffer = bytearray()
            client.socket.recv.side_effect = [wire[i:i + 4096] for i in range(0, len(wire), 4096)]
            if size == 80 * 1024:
                self.assertEqual(client.receive(time.monotonic() + 2), reply)
            else:
                with self.assertRaisesRegex(MonitorError, 'reply exceeds client bound'):
                    client.receive(time.monotonic() + 2)

    def test_balloon_profile_override_and_monitor_command(self):
        self.assertNotIn('--balloon', self.profile().command())
        self.data['balloon'] = True
        self.save()
        self.assertIn('--balloon', self.profile().command())
        self.assertNotIn('--balloon', self.profile('--no-balloon').command())
        self.assertEqual(command_request('balloon status'), {'command': 'balloon.status'})
        self.assertEqual(command_request('balloon target 2048'), {'command': 'balloon.target', 'target_mib': 2048})
        for value in ('0', '-1', '1.5', '2147483648', 'nope'):
            with self.assertRaises((MonitorError, ValueError)):
                command_request('balloon target ' + value)
        self.data['balloon'] = 'yes'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_monitor_profile_override_and_client_lookup(self):
        self.assertNotIn('--monitor-dir', self.profile().command())
        self.data['monitor'] = 'control'
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--monitor-dir') + 1], str(self.directory / 'control'))
        self.assertEqual(endpoint(self.config), self.directory / 'control/control.sock')
        override = self.directory / 'other'
        command = self.profile('--monitor-dir', str(override)).command()
        self.assertEqual(command[command.index('--monitor-dir') + 1], str(override))
        self.assertEqual(endpoint(override), override / 'control.sock')
        self.assertFalse(override.exists())  # preflight does not create endpoints
        self.assertEqual(json.loads(self.config.read_text())['monitor'], 'control')
        self.data['monitor'] = 'x' * 104
        self.save()
        with self.assertRaisesRegex(ConfigError, '103 bytes'):
            self.profile()
        self.data['monitor'] = 'missing/control'
        self.save()
        with self.assertRaisesRegex(ConfigError, 'parent'):
            self.profile()

    def test_optical_drive_profile_and_run_overrides(self):
        self.assertNotIn('--cdrom-empty', self.profile().command())
        self.data['media']['cdrom_drive'] = True
        self.save()
        self.assertIn('--cdrom-empty', self.profile().command())
        self.assertFalse(self.profile('--no-cdrom').cdrom_drive)
        self.data['media']['cdrom'] = 'data.iso'
        self.save()
        self.assertIn('--cdrom', self.profile().command())
        self.assertNotIn('--cdrom-empty', self.profile().command())
        empty = self.profile('--cdrom-empty')
        self.assertIsNone(empty.cdrom)
        self.assertIn('--cdrom-empty', empty.command())
        self.assertIn('--cdrom', json.loads(self.invoke('--dry-run', action='install').stdout)['command'])
        self.data['media']['cdrom_drive'] = 'yes'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_optical_monitor_commands(self):
        image = self.directory / 'driver disc.iso'
        folder = self.directory / 'driver folder'
        # The media source defaults to an ISO image.
        self.assertEqual(command_request(f'cdrom insert "{image}"'),
                         {'command': 'cdrom.insert', 'path': str(image), 'source': 'image'})
        self.assertEqual(command_request(f'cdrom insert "{folder}" folder'),
                         {'command': 'cdrom.insert', 'path': str(folder), 'source': 'folder'})
        self.assertEqual(command_request(f'cdrom replace "{image}" image'),
                         {'command': 'cdrom.replace', 'path': str(image), 'source': 'image'})
        self.assertEqual(command_request('cdrom eject'), {'command': 'cdrom.eject'})
        self.assertEqual(command_request('cdrom status'), {'command': 'cdrom.status'})
        self.assertEqual(command_request('cdrom cancel'), {'command': 'cdrom.cancel'})
        for text in ('cdrom insert ""', 'cdrom insert', 'cdrom eject force'):
            with self.assertRaises(MonitorError):
                command_request(text)
        # Optical media has no write mode. A mode word in either position is
        # read as the path or the source, and the source must be image|folder.
        for text in ('cdrom insert rw "disc.iso"', 'cdrom insert "disc.iso" rw', 'cdrom replace "disc.iso" disk'):
            with self.assertRaisesRegex(ValueError, 'media source must be image or folder'):
                command_request(text)

    def test_monitor_commands_require_explicit_write_mode(self):
        path = self.directory / 'music ♫.raw'
        request = command_request(f'usb attach rw "{path}"')
        self.assertEqual(request, {'command': 'usb.attach', 'path': str(path), 'mode': 'rw'})
        for text in ('usb attach "disk.raw"', 'usb attach automatic "disk.raw"', 'pause extra', 'quit now'):
            with self.assertRaises(MonitorError):
                command_request(text)
        self.assertEqual(command_request('usb list'), {'command': 'usb.list'})
        self.assertEqual(command_request(f'usb attach-format vhdx temp "{path}"'),
                         {'command': 'usb.attach', 'format': 'vhdx', 'mode': 'temp', 'path': str(path)})
        self.assertEqual(command_request('capture "./a b"')['path'], str(Path('a b').resolve()))

    def test_usb_disk_modes_overrides_detach_and_aliases(self):
        image = self.directory / 'usb.raw'
        image.write_bytes(bytes(4096))
        self.data['usb_disk'] = {'path': 'usb.raw'}
        self.save()
        command = self.profile().command()
        self.assertIn('--usb-disk', command)
        self.assertNotIn('--usb-disk-writable', command)
        for mode, flag in (('persistent', '--usb-disk-writable'), ('ephemeral', '--usb-disk-ephemeral')):
            self.data['usb_disk']['mode'] = mode
            self.save()
            self.assertIn(flag, self.profile().command())
        self.assertNotIn('--usb-disk', self.profile('--no-usb-disk').command())
        self.assertIsNone(self.profile('--no-usb-disk').usb_disk)
        # Replacing the image requires a fresh opt-in for persistent writes.
        self.assertEqual(self.profile('--usb-disk', str(image)).usb_disk.mode, 'read-only')
        self.assertIn('--usb-disk-writable', self.profile('--usb-disk', str(image),
                      '--usb-disk-mode', 'persistent').command())
        with self.assertRaises(ConfigError):
            self.profile('--no-usb-disk', '--usb-disk-mode', 'persistent')
        alias = self.directory / 'alias.raw'
        os.link(image, alias)
        self.data['disk']['path'] = 'alias.raw'
        self.save()
        with self.assertRaisesRegex(ConfigError, 'alias'):
            self.profile()

    def test_image_formats_preserve_modes_and_allow_unaligned_containers(self):
        image = self.directory / 'usb.qcow2'
        image.write_bytes(b'QFI\xfb' + bytes(509))  # host length is not virtual capacity
        self.data['disk']['format'] = 'vhdx'
        self.data['usb_disk'] = {'path': 'usb.qcow2', 'mode': 'ephemeral', 'format': 'qcow2'}
        self.save()
        command = self.profile().command()
        self.assertIn('--disk-format', command)
        self.assertIn('--usb-disk-format', command)
        self.assertIn('--usb-disk-ephemeral', command)
        self.assertEqual(self.profile('--usb-disk-mode', 'read-only').usb_disk.format, 'qcow2')
        self.assertEqual(self.profile('--usb-disk-format', 'auto').usb_disk.format, 'auto')
        with self.assertRaises(ConfigError):
            self.profile('--usb-disk-format', 'raw').check_files()
        self.data['disk']['format'] = 'qcow'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_usb_disk_lock_precedes_tpm_start_and_invalid_images(self):
        image = self.directory / 'usb.raw'
        image.write_bytes(bytes(4096))
        self.data['usb_disk'] = {'path': 'usb.raw', 'mode': 'persistent'}
        self.save()
        with image.open('rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.invoke()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'already in use', result.stderr)
            self.assertFalse((self.directory / 'events').exists())
        for size in (0, 513):
            image.write_bytes(bytes(size))
            with self.assertRaisesRegex(ConfigError, '512-byte'):
                self.profile()
        image.write_bytes(bytes(4096))
        self.data['usb_disk']['mode'] = 'typo'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def profile(self, *arguments):
        options = parser().parse_args(['run', str(self.config), *arguments])
        return load_profile(self.config, options)

    def invoke(self, *arguments, action='run', payload=b'', mode='echo', tpm='normal'):
        environment = dict(self.environment, SK_LAUNCH_TEST_GUEST=mode, SK_LAUNCH_TEST_TPM=tpm)
        return subprocess.run([sys.executable, str(LAUNCHER), action, str(self.config), *arguments],
                              input=payload, capture_output=True, cwd='/',
                              env=environment, timeout=10)

    @contextmanager
    def running(self):
        process = subprocess.Popen([sys.executable, str(LAUNCHER), 'run', str(self.config)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=dict(self.environment, SK_LAUNCH_TEST_GUEST='hold'))
        try:
            ready, _, _ = select.select([process.stdout], [], [], 5)
            self.assertTrue(ready)
            self.assertEqual(process.stdout.readline(), b'READY\n')
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=5)

    def test_check_is_read_only_and_profile_relative(self):
        result = self.invoke(action='check')
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan['command'][0], str(self.directory / 'emu'))
        self.assertIn('--net', plan['command'])
        self.assertNotIn('--cdrom', plan['command'])
        self.assertFalse((self.directory / 'runs').exists())
        self.assertEqual(list((self.directory / 'tpm').iterdir()), [])
        self.assertFalse((self.directory / 'events').exists())

    def test_user_network_settings_profile(self):
        self.data['network'] = {'mode': 'user', 'forwards': ['tcp::2222-:22'], 'mac': '02:00:00:00:00:07',
                                'settings': {'net': '10.9.8.0/24', 'hostname': 'guest', 'restrict': True,
                                             'ipv6': True, 'ipv6-net': 'fd00:1::/64', 'dnssearch': ['a.test', 'b.test']}}
        self.save()
        command = self.profile().command()
        # Text values first, then switches, then search names, in a fixed order.
        self.assertEqual(command[command.index('--net') + 1],
                         'user,net=10.9.8.0/24,hostname=guest,ipv6-net=fd00:1::/64,restrict=on,ipv6=on,'
                         'dnssearch=a.test,dnssearch=b.test,mac=02:00:00:00:00:07')
        self.assertEqual(command[command.index('--hostfwd') + 1], 'tcp::2222-:22')
        # An explicit override to another mode drops them for one run.
        self.assertNotIn('--net', self.profile('--net', 'none').command())
        original = copy.deepcopy(self.data)
        for change in (lambda d: d['network'].update(mode='none'),
                       lambda d: d['network']['settings'].update(unknown='x'),
                       lambda d: d['network']['settings'].update(restrict='on'),
                       lambda d: d['network']['settings'].update(dnssearch='a.test'),
                       lambda d: d['network']['settings'].update(hostname='')):
            self.data = copy.deepcopy(original)
            change(self.data)
            self.save()
            with self.assertRaises(ConfigError):
                self.profile()

    def test_run_install_and_overrides(self):
        self.data['media']['cdrom'] = 'data.iso'
        self.data['network']['forwards'] = ['tcp::2222-:22']
        self.save()
        result = self.invoke('--dry-run', action='install')
        command = json.loads(result.stdout)['command']
        self.assertEqual(command[command.index('--cdrom') + 1], str(self.directory / 'install.iso'))
        result = self.invoke('--dry-run', '--no-cdrom', '--net', 'none', '--cpus', '2',
                             '--ram-mib', '2048', '--pointer', 'relative')
        command = json.loads(result.stdout)['command']
        self.assertNotIn('--cdrom', command)
        self.assertNotIn('--hostfwd', command)
        self.assertNotIn('--net', command)
        self.assertEqual(command[command.index('--cpus') + 1], '2')
        self.assertEqual(command[command.index('--pointer') + 1], 'relative')
        self.assertEqual(json.loads(self.config.read_text()), self.data)

    def test_resume_uses_original_profile_and_requires_both_files(self):
        prefix = self.directory / 'saved session'
        result = self.invoke(str(prefix), '--dry-run', action='resume')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'missing suspend file', result.stderr)
        for suffix in ('.save', '.ram'):
            Path(str(prefix) + suffix).write_bytes(b'fixture')
        result = self.invoke(str(prefix), '--dry-run', action='resume')
        self.assertEqual(result.returncode, 0, result.stderr)
        command = json.loads(result.stdout)['command']
        self.assertEqual(command[command.index('--resume') + 1], str(prefix))
        self.assertEqual(command[command.index('--disk') + 1], str(self.directory / 'disk.raw'))
        self.assertNotIn('--cdrom', command)
        self.assertFalse((self.directory / 'events').exists())
        self.assertEqual(json.loads(self.config.read_text()), self.data)
        self.assertEqual(command_request(f'suspend "{prefix}"'),
                         {'command': 'suspend', 'path': str(prefix)})
        for invalid in ('suspend', 'suspend ""', 'suspend one two'):
            with self.assertRaises(MonitorError):
                command_request(invalid)

    def test_bad_schema_and_unsupported_profiles(self):
        original = copy.deepcopy(self.data)
        for change in (lambda d: d.update(version=True),
                       lambda d: d.update(unknown=1),
                       lambda d: d['cpu'].update(count=True),
                       lambda d: d['cpu'].update(count=3),
                       lambda d: d['display'].update(pointer='raw'),
                       lambda d: d.update(machine='x64'),
                       lambda d: d.update(machine='virt-aarch64-v1'),
                       lambda d: d['runtime'].update(screenshot='yes')):
            self.data = copy.deepcopy(original)
            change(self.data)
            self.save()
            with self.assertRaises(ConfigError):
                self.profile()
        self.config.write_text('{"version": 1, "version": 1}')
        with self.assertRaisesRegex(ConfigError, 'duplicate'):
            self.profile()

    def test_missing_file_and_hard_link_alias(self):
        (self.directory / 'vars.fd').unlink()
        with self.assertRaises(OSError):
            self.profile()
        os.link(self.directory / 'code.fd', self.directory / 'vars.fd')
        with self.assertRaisesRegex(ConfigError, 'alias'):
            self.profile()

    def test_display_scaling_requires_opt_in(self):
        command = self.profile().command()
        self.assertEqual(command[command.index('--display-scaling') + 1], 'none')
        self.data['display']['scaling'] = 'fit'
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--display-scaling') + 1], 'fit')
        for mode in ('sharp', 'integer'):
            command = self.profile('--display-scaling', mode).command()
            self.assertEqual(command[command.index('--display-scaling') + 1], mode)
        command = self.profile('--display-scaling', 'none').command()
        self.assertEqual(command[command.index('--display-scaling') + 1], 'none')
        with self.assertRaisesRegex(ConfigError, 'requires the cocoa display'):
            self.profile('--display', 'headless')
        self.data['display']['scaling'] = 'none'
        self.save()
        self.assertNotIn('--display-scaling', self.profile('--display', 'headless').command())
        with self.assertRaisesRegex(ConfigError, 'requires the cocoa display'):
            self.profile('--display', 'headless', '--display-scaling', 'fit')
        self.data['display']['scaling'] = 'auto'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_audio_defaults_and_override(self):
        self.assertNotIn('--audio', self.profile().command())
        self.data['audio'] = 'host'
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--audio') + 1], 'host')
        self.assertNotIn('--audio', self.profile('--audio', 'none').command())
        self.assertEqual(json.loads(self.config.read_text())['audio'], 'host')
        self.data['audio'] = 'microphone'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_no_tpm_or_disk_and_serial_only(self):
        self.data.update(tpm=None, disk=None)
        self.data['display']['backend'] = 'none'
        self.save()
        result = self.invoke(payload=b'serial')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'serial')
        self.assertNotIn('tpm-start', (self.directory / 'events').read_text())

    def test_audio_compatibility_is_explicit_and_disable_override_preserves_profile(self):
        self.assertEqual(self.profile().audio_compat, 'standard')
        self.assertNotIn('--audio-compat', self.profile('--audio', 'host').command())
        self.data.update(audio='host', audio_compat='windows')
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--audio-compat') + 1], 'windows')
        self.assertNotIn('--audio-compat', self.profile('--audio-compat', 'standard').command())
        disabled = self.profile('--audio', 'none').command()
        self.assertNotIn('--audio', disabled)
        self.assertNotIn('--audio-compat', disabled)
        self.assertEqual(json.loads(self.config.read_text())['audio_compat'], 'windows')
        self.data['audio_compat'] = 'automatic'
        self.save()
        with self.assertRaises(ConfigError):
            self.profile()

    def test_byte_transparent_streams_exit_and_persistent_inputs(self):
        before = {name: (self.directory / name).read_bytes()
                  for name in ('vars.fd', 'disk.raw', 'code.fd')}
        payload = bytes(range(256)) * 8
        result = self.invoke(payload=payload, mode='exit7')
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, payload)
        self.assertIn(b'guest diagnostic', result.stderr)
        for name, content in before.items():
            self.assertEqual((self.directory / name).read_bytes(), content)
        events = (self.directory / 'events').read_text().splitlines()
        self.assertLess(events.index('guest-stop'), events.index('tpm-stop'))
        self.assertFalse((self.directory / 'tpm/data').exists())
        record = json.loads(next((self.directory / 'runs').glob('run-*/result.json')).read_text())
        self.assertEqual(record['guest_exit_code'], 7)
        self.assertFalse(record['forced_tpm_stop'])

    def test_duplicate_launch_and_signal_cleanup(self):
        with self.running() as process:
            result = self.invoke()
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'already in use', result.stderr)
            process.send_signal(signal.SIGTERM)
            _, diagnostics = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 143, diagnostics)
        self.assertEqual((self.directory / 'events').read_text().splitlines(),
                         ['tpm-start', 'guest-start', 'guest-stop', 'tpm-stop'])
        # Process locks must be reusable after an orderly signal-driven stop.
        result = self.invoke(payload=b'again')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_shared_tpm_across_different_runtime_directories(self):
        with self.running():
            self.data['runtime']['directory'] = 'other-runs'
            self.save()
            result = self.invoke()
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'TPM state is already in use', result.stderr)
        self.assertEqual((self.directory / 'events').read_text().count('tpm-start'), 1)

    def test_locked_image_does_not_start_tpm(self):
        with (self.directory / 'disk.raw').open('rb') as disk:
            fcntl.flock(disk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.invoke()
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'guest file is already in use', result.stderr)
            self.assertFalse((self.directory / 'events').exists())

    def test_external_tpm_is_not_taken_over(self):
        endpoint = self.directory / 'tpm/ctrl'
        with socket.socket(socket.AF_UNIX) as external:
            external.bind(str(endpoint))
            external.listen()
            result = self.invoke()
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'already listening', result.stderr)
            self.assertTrue(endpoint.exists())
            self.assertFalse((self.directory / 'events').exists())

    def test_non_socket_endpoint_is_preserved(self):
        path = self.directory / 'tpm/data'
        path.write_bytes(b'keep me')
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'non-socket', result.stderr)
        self.assertEqual(path.read_bytes(), b'keep me')

    def test_stale_socket_recovery(self):
        for name in ('data', 'ctrl'):
            with socket.socket(socket.AF_UNIX) as endpoint:
                endpoint.bind(str(self.directory / 'tpm' / name))
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.directory / 'tpm/data').exists())

    def test_failed_partial_tpm_start_is_cleaned_up(self):
        result = self.invoke(tpm='partial')
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'TPM failed to start', result.stderr)
        self.assertFalse((self.directory / 'tpm/data').exists())
        self.assertNotIn('guest-start', (self.directory / 'events').read_text())

    def test_tpm_failure_stops_owned_guest(self):
        result = self.invoke(tpm='dies', mode='hold')
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'TPM exited while', result.stderr)
        record = json.loads(next((self.directory / 'runs').glob('run-*/result.json')).read_text())
        self.assertIsNotNone(record['guest_exit_code'])

    def test_unexecutable_image_cleans_up_started_tpm(self):
        # Executable access passes preflight, but the kernel rejects the format.
        # A Popen failure must still retire the TPM we already started.
        (self.directory / 'emu').write_bytes(b'not an executable image\n')
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'Exec format error', result.stderr)
        self.assertEqual((self.directory / 'events').read_text().splitlines(),
                         ['tpm-start', 'tpm-stop'])
        self.assertFalse((self.directory / 'tpm/data').exists())

    def test_forced_tpm_stop_is_reported_as_failure(self):
        result = self.invoke(tpm='stubborn')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b'killing the owned process', result.stderr)
        record = json.loads(next((self.directory / 'runs').glob('run-*/result.json')).read_text())
        self.assertEqual(record['guest_exit_code'], 0)
        self.assertTrue(record['forced_tpm_stop'])
        self.assertFalse((self.directory / 'tpm/ctrl').exists())

    def test_terminal_restored_after_guest_crash(self):
        master, slave = pty.openpty()
        try:
            before = termios.tcgetattr(slave)
            process = subprocess.run([sys.executable, str(LAUNCHER), 'run', str(self.config)],
                                     stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=dict(self.environment, SK_LAUNCH_TEST_GUEST='tty-crash'),
                                     timeout=5)
            self.assertEqual(process.returncode, 137, process.stderr)
            after = termios.tcgetattr(slave)
            # Darwin may set PENDIN when cooked input is restored. It requests
            # retyping pending input, not a different persistent terminal mode.
            after[3] &= ~termios.PENDIN
            before[3] &= ~termios.PENDIN
            self.assertEqual(after, before)
        finally:
            os.close(master)
            os.close(slave)


class AppleVirtProfileTests(unittest.TestCase):

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='vm-av-', dir=ROOT / 'build')
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.config = self.directory / 'vm.json'
        emulator = self.directory / 'emu'
        shutil.copyfile(ROOT / 'tests/fixtures/launcher_process.py', emulator)
        emulator.chmod(0o700)
        for name in ('efi.store', 'disk.qcow2', 'seed.iso', 'install.iso', 'Image', 'initrd.cpio'):
            (self.directory / name).write_bytes(b'private fixture ' + name.encode())
        self.data = {
            'version': 1, 'name': 'Apple VM', 'binary': 'emu', 'machine': 'apple-virt',
            'boot': {'efi_variables': 'efi.store'}, 'cpu': {'count': 4}, 'memory_mib': 2048,
            'disk': {'path': 'disk.qcow2', 'mode': 'ephemeral', 'format': 'qcow2'},
            'media': {'cdrom': 'seed.iso', 'installer': 'install.iso'},
            'display': {'backend': 'none'},
            'network': {'mode': 'user', 'forwards': ['tcp::2222-:22'], 'mac': '02:53:4b:00:00:01'},
            'runtime': {'directory': 'runs'},
        }
        self.environment = dict(os.environ, SK_LAUNCH_TEST_EVENTS=str(self.directory / 'events'))
        self.save()

    def save(self):
        self.config.write_text(json.dumps(self.data))

    def profile(self, *arguments, action='run'):
        options = parser().parse_args([action, str(self.config), *arguments])
        return load_profile(self.config, options)

    def invoke(self, *arguments, action='run'):
        return subprocess.run([sys.executable, str(LAUNCHER), action, str(self.config), *arguments],
                              input=b'', capture_output=True, cwd='/',
                              env=dict(self.environment, SK_LAUNCH_TEST_GUEST='echo'), timeout=10)

    def test_command_uses_apple_virt_options(self):
        command = self.profile().command()
        d = str(self.directory)
        self.assertEqual(command, [
            f'{d}/emu', '--efi-vars', f'{d}/efi.store', '--cpus', '4', '--ram-mib', '2048',
            '--disk', f'{d}/disk.qcow2', '--disk-format', 'qcow2', '--disk-ephemeral', '--cdrom', f'{d}/seed.iso',
            '--net', 'user', '--hostfwd', 'tcp::2222-:22', '--mac', '02:53:4b:00:00:01'])
        # No skopjemu-only options leak into the command.
        for option in ('--backend', '--machine', '--pmu', '--firmware', '--uefi-vars'):
            self.assertNotIn(option, command)

    def test_install_media_and_overrides(self):
        command = self.profile('--iso', str(self.directory / 'install.iso'), action='install').command()
        self.assertEqual(command[command.index('--cdrom') + 1], str(self.directory / 'install.iso'))
        command = self.profile('--net', 'nat', '--no-cdrom', '--display', 'cocoa', '--display-scaling', 'fit').command()
        self.assertNotIn('--cdrom', command)
        self.assertNotIn('--hostfwd', command)  # NAT has no forwarding; the override drops saved rules
        self.assertEqual(command[command.index('--net') + 1], 'nat')
        self.assertEqual(command[command.index('--display-scaling') + 1], 'fit')

    def test_empty_installer_slot_is_explicit_and_can_be_overridden(self):
        command = self.profile('--cdrom-empty').command()
        self.assertIn('--cdrom-empty', command)
        self.assertNotIn('--cdrom', command)
        self.data['media'] = {'cdrom_drive': True}
        self.save()
        self.assertIn('--cdrom-empty', self.profile().command())
        command = self.profile('--no-cdrom').command()
        self.assertNotIn('--cdrom-empty', command)
        self.assertNotIn('--cdrom', command)

    def test_user_network_settings_join_the_net_value(self):
        self.data['network']['settings'] = {'dhcpstart': '10.0.2.100', 'host-loopback': False}
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--net') + 1], 'user,dhcpstart=10.0.2.100,host-loopback=off')
        self.assertEqual(command[command.index('--mac') + 1], '02:53:4b:00:00:01')
        self.assertEqual(self.profile('--net', 'nat').command()[self.profile('--net', 'nat').command().index('--net') + 1], 'nat')

    def test_datagram_link_uses_the_mac_flag(self):
        self.data['network'] = {'mode': 'dgram', 'local': '/tmp/sk-link/a.sock', 'remote': '/tmp/sk-link/b.sock',
                                'mac': '02:53:4b:00:00:09'}
        self.save()
        command = self.profile().command()
        self.assertEqual(command[command.index('--net') + 1], 'dgram,local=/tmp/sk-link/a.sock,remote=/tmp/sk-link/b.sock')
        self.assertEqual(command[command.index('--mac') + 1], '02:53:4b:00:00:09')
        self.assertNotIn('--hostfwd', command)

    def test_linux_and_macos_boot_sources(self):
        self.data['boot'] = {'kernel': 'Image', 'initrd': 'initrd.cpio', 'append': 'console=hvc0 quiet'}
        self.data['disk'] = None
        self.save()
        command = self.profile().command()
        self.assertEqual(command[1:7], ['--kernel', str(self.directory / 'Image'), '--initrd',
                                        str(self.directory / 'initrd.cpio'), '--append', 'console=hvc0 quiet'])
        (self.directory / 'bundle').mkdir()
        self.data['boot'] = {'macos_bundle': 'bundle'}
        self.data.pop('cpu')
        self.data.pop('memory_mib')
        self.save()
        command = self.profile().command()
        self.assertEqual(command[1:3], ['--macos-bundle', str(self.directory / 'bundle')])
        self.assertNotIn('--cpus', command)  # the bundle manifest supplies defaults

    def test_invalid_combinations_are_rejected(self):
        original = copy.deepcopy(self.data)
        for change in (lambda d: d.update(boot={}),
                       lambda d: d.update(boot={'efi_variables': 'efi.store', 'kernel': 'Image'}),
                       lambda d: d.update(boot={'efi_variables': 'efi.store', 'initrd': 'initrd.cpio'}),
                       lambda d: d['network'].update(mode='none'),
                       lambda d: d['display'].update(scaling='sharp'),
                       lambda d: d['display'].update(backend='headless'),
                       lambda d: d['disk'].update(transport='fast'),
                       lambda d: d.update(guest_exec=True),
                       lambda d: d.update(tpm=None)):
            self.data = copy.deepcopy(original)
            change(self.data)
            self.save()
            with self.assertRaises(ConfigError):
                self.profile()
        self.data = original
        self.save()
        for arguments in (('--firmware', 'code.fd'), ('--pointer', 'relative'), ('--audio', 'host')):
            with self.assertRaises(ConfigError):
                self.profile(*arguments)

    def test_resume_requires_both_apple_virt_files(self):
        prefix = self.directory / 'saved'
        result = self.invoke(str(prefix), '--dry-run', action='resume')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'missing suspend file', result.stderr)
        for suffix in ('.save', '.vzstate'):
            Path(str(prefix) + suffix).write_bytes(b'fixture')
        result = self.invoke(str(prefix), '--dry-run', action='resume')
        self.assertEqual(result.returncode, 0, result.stderr)
        command = json.loads(result.stdout)['command']
        self.assertEqual(command[command.index('--resume') + 1], str(prefix))

    def test_launch_holds_locks_and_streams(self):
        self.data['disk']['mode'] = 'persistent'
        self.save()
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        runs = list((self.directory / 'runs').glob('run-*'))
        self.assertEqual(len(runs), 1)
        record = json.loads((runs[0] / 'launch.json').read_text())
        self.assertIn('--efi-vars', record['command'])
        # A writable disk held by someone else stops the launch before the emulator.
        with (self.directory / 'disk.qcow2').open('rb') as holder:
            fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)
            result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'already in use', result.stderr)


if __name__ == '__main__':
    unittest.main()
