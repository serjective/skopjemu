#!/usr/bin/env python3
"""Launch an existing VM from a saved profile, retaining its private state.

Profiles select skopjemu (machine virt-aarch64-v1/v2) or skopjemu-apple-virt
(machine apple-virt)."""
import argparse
import json
import sys

from vm_config import ConfigError, load_profile
from vm_process import diagnostic, launch


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest='action', required=True)
    monitor = commands.add_parser('monitor', help='connect to a running VM monitor')
    monitor.add_argument('target', help='saved profile with monitor configured, or monitor directory')
    monitor.add_argument('-c', '--command', help='execute one quoted monitor command')
    for action, description in (
        ('run', 'boot the installed system; use only the configured data CD, if any'),
        ('resume', 'continue a suspended VM with its original profile and images'),
        ('install', 'attach installation media to the existing VM'),
        ('check', 'validate files/settings and print the command without starting anything'),
    ):
        command = commands.add_parser(action, help=description, description=description)
        command.add_argument('profile', help='version-1 JSON profile; saved paths are profile-relative')
        if action == 'resume':
            command.add_argument('state', help='suspend file prefix (without .save/.ram or .save/.vzstate)')
        else:
            command.set_defaults(state=None)
        command.add_argument('--monitor-dir', help='enable the monitor in a new private directory for this run')
        command.add_argument('--binary', help='override the signed emulator executable')
        command.add_argument('--firmware', help='override code ROM only; retain private variables')
        command.add_argument('--cpus', type=int, help='override CPU count for this run')
        command.add_argument('--ram-mib', type=int, help='override RAM in MiB for this run')
        command.add_argument('--net', choices=('none', 'user', 'nat'),
                             help='override network attachment (nat: apple-virt profiles only); '
                                  'a dgram link comes from the profile, which holds its paths')
        command.add_argument('--clipboard', action=argparse.BooleanOptionalAction, default=None,
                             help='enable explicit text Copy/Paste with Linux spice-vdagent')
        command.add_argument('--guest-agent', action=argparse.BooleanOptionalAction, default=None,
                             help='enable or disable the QEMU Guest Agent serial channel')
        command.add_argument('--guest-exec', action=argparse.BooleanOptionalAction, default=None,
                             help='allow or forbid monitor guest.exec for this run (requires the guest agent)')
        command.add_argument('--balloon', action=argparse.BooleanOptionalAction, default=None,
                             help='enable or disable virtio memory balloon/statistics')
        command.add_argument('--audio', choices=('none', 'host'), help='override USB audio playback')
        command.add_argument('--audio-compat', choices=('standard', 'windows'),
                             help='override guest audio compatibility (used when audio is enabled)')
        command.add_argument('--display', choices=('none', 'headless', 'cocoa'))
        command.add_argument('--pointer', choices=('absolute', 'relative'))
        command.add_argument('--display-scaling', choices=('none', 'fit', 'sharp', 'integer'),
                             help='Cocoa: native pixels (default), or allow resizing and scaling')
        command.add_argument('--dry-run', action='store_true', help='same read-only check as check')
        usb_disk = command.add_mutually_exclusive_group()
        usb_disk.add_argument('--usb-disk', help='attach an existing disk image (read-only unless mode is specified)')
        command.add_argument('--usb-disk-format', choices=('auto', 'raw', 'qcow2', 'vhdx'), help='override USB disk format detection')
        usb_disk.add_argument('--no-usb-disk', action='store_true', help='detach the saved USB disk for this run')
        command.add_argument('--usb-disk-mode', choices=('read-only', 'persistent', 'ephemeral'),
                             help='USB disk write policy for this run')
        if action == 'install':
            command.add_argument('--iso', help='installer ISO (otherwise use media.installer)')
            command.set_defaults(cdrom=None, no_cdrom=False, cdrom_empty=False)
        else:
            media = command.add_mutually_exclusive_group()
            media.add_argument('--cdrom', help='attach a read-only data/driver ISO for this run')
            media.add_argument('--no-cdrom', action='store_true', help='remove the optical drive for this run')
            media.add_argument('--cdrom-empty', action='store_true', help='start with an empty optical drive for live ISO insertion')
            command.set_defaults(iso=None)
    return root


def main(argv=None):
    options = parser().parse_args(argv)
    try:
        if options.action == 'monitor':
            from monitor import run, MonitorError
            try:
                return run(options.target, options.command)
            except MonitorError as error:
                raise ConfigError(str(error)) from error
        profile = load_profile(options.profile, options)
        if options.action == 'check' or options.dry_run:
            print(json.dumps({
                'profile': str(profile.source), 'name': profile.name,
                'command': profile.command(), 'lock': str(profile.lock),
                'runtime': str(profile.runtime),
                'final_screenshot': 'per-run final.ppm' if profile.screenshot else None,
                'tpm_state': str(profile.tpm.state) if profile.tpm else None,
                'note': 'Configuration/files checked; runtime locks and TPM ownership are checked on launch.',
            }, indent=2))
            return 0
        if options.action == 'install':
            diagnostic('Installer media attached. Press a key in the guest/serial terminal if the DVD asks.')
        return launch(profile, options.action)
    except (ConfigError, OSError, ValueError) as error:
        diagnostic(str(error))
        return 1


if __name__ == '__main__':
    sys.exit(main())
