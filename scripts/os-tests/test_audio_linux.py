#!/usr/bin/env python3
"""UAC2 inbox-driver acceptance on a disposable distribution overlay.

Requires build_ubuntu_guest.py's prepared fixture. Its source disk is never
modified: normal runs use ephemeral writes, while --prepare-copy creates a new
clone to retain installed dependencies. Firmware variables/logs use --output.
Playback is silence unless --tone explicitly requests a quiet stereo test tone.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_distribution import RecordedGuest, identity, wait_for_ssh
from test_forwarding import available_port
from test_linux_rootfs import ssh_command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'firmware', 'vm', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--seconds', type=int, default=10)
    parser.add_argument('--cpus', type=int, choices=(1, 2, 4), default=1)
    parser.add_argument('--ram-mib', type=int, default=4096)
    parser.add_argument('--ramfb', action='store_true', help='exercise firmware framebuffer polling during playback, without a host window')
    parser.add_argument('--no-pause', action='store_true', help='omit lifecycle exercise when isolating streaming failures')
    parser.add_argument('--distribution', choices=('ubuntu', 'debian'), default='ubuntu')
    parser.add_argument('--prepare-alsa', action='store_true', help='install alsa-utils only in the disposable overlay')
    parser.add_argument('--prepare-copy', type=Path, help='create a new macOS cloned fixture and retain its installed dependencies')
    parser.add_argument('--tone', action='store_true', help='play -30 dBFS left440/right660 Hz instead of silence')
    args = parser.parse_args()
    assert 1 <= args.seconds <= 3600 and 1024 <= args.ram_mib <= 8192
    work, output = args.vm.resolve(), args.output.resolve()
    assert 'acceptance' in json.loads((work / 'manifest.json').read_text())['purpose']
    if args.prepare_copy:
        assert args.prepare_alsa, '--prepare-copy requires --prepare-alsa'
        copied = args.prepare_copy.resolve()
        copied.mkdir(parents=True, exist_ok=False)
        # APFS copy-on-write clone: never modify the source or allocate its full
        # sparse capacity. Fail explicitly on hosts/filesystems without cloning.
        subprocess.run(['/bin/cp', '-c', str(work / 'system.raw'), str(copied / 'system.raw')], check=True)
        for name in ('vars.fd', 'manifest.json', 'id_ed25519', 'seed.iso'):
            if (work / name).is_file():
                shutil.copy2(work / name, copied / name)
        work = copied
    output.mkdir(parents=True, exist_ok=True)
    variables = output / 'vars.fd'
    shutil.copyfile(work / 'vars.fd', variables)
    port = available_port()
    command = [str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--cpus', str(args.cpus), '--ram-mib', str(args.ram_mib),
               '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables),
               '--disk', str(work / 'system.raw'), '--disk-writable' if args.prepare_copy else '--disk-ephemeral',
               '--net', 'user', '--hostfwd', f'tcp::{port}-:22', '--rng', 'host', '--audio', 'host',
               '--timeout-ms', str((args.seconds + 900) * 1000)]
    if args.distribution == 'ubuntu':
        command += ['--cdrom', str(work / 'seed.iso')]
    if args.ramfb:
        command += ['--display', 'headless', '--gpu', 'ramfb']
    guest = RecordedGuest(command, output / 'serial')
    known = output / 'known_hosts'

    def ssh(command, **kwargs):
        return ssh_command(port, work / 'id_ed25519', known, command, user='skopje',
                           on_wait=lambda: guest.pump(0), timeout=kwargs.pop('timeout', 90), **kwargs)

    try:
        key = identity(guest)
        known.write_bytes(f'[127.0.0.1]:{port} '.encode() + key + b'\n')
        wait_for_ssh(guest, port)
        if args.prepare_alsa:
            ssh('sudo rm -f /tmp/prepare-audio.status')
            prepare = 'set -e\napt-get -o Acquire::ForceIPv4=true update -qq\ncommand -v aplay >/dev/null || apt-get -o Acquire::ForceIPv4=true install -y -qq alsa-utils'
            if args.distribution == 'ubuntu':
                prepare += '\nmodinfo snd-usb-audio >/dev/null 2>&1 || apt-get -o Acquire::ForceIPv4=true install -y -qq linux-modules-extra-$(uname -r)'
            prepare = "trap 'echo $? >/tmp/prepare-audio.status' EXIT\n" + prepare + '\n'
            ssh('cat >/tmp/prepare-audio.sh', data=prepare.encode())
            ssh('nohup sudo sh /tmp/prepare-audio.sh </dev/null >/tmp/prepare-audio.log 2>&1 &')
            deadline = time.monotonic() + 600
            while True:
                result = ssh('cat /tmp/prepare-audio.log; test -e /tmp/prepare-audio.status', success=None)
                (output / 'prepare.log').write_bytes(result.stdout + result.stderr)
                if result.returncode == 0:
                    assert ssh('cat /tmp/prepare-audio.status').stdout.strip() == b'0', result.stdout
                    break
                assert time.monotonic() < deadline, 'guest dependency setup exceeded ten minutes'
                for _ in range(30):
                    guest.pump(0.1)
        report = ssh('sudo modprobe snd-usb-audio; sleep 2; cat /proc/asound/cards; '
                     'cat /proc/asound/card*/stream*; sudo aplay -l; sudo amixer -c Audio scontrols; '
                     'sudo dmesg; ls -l /sys/bus/usb/devices/1-4*/driver', success=None)
        (output / 'enumeration.txt').write_bytes(report.stdout + report.stderr)
        assert b'Skopjemu USB Audio' in report.stdout and b'S16_LE' in report.stdout
        assert b'48000' in report.stdout
        # Generate only one second of PCM and repeat on the guest: bounded input
        # storage, distinct channels, no SSH/network pacing in the audio stream.
        amplitude = 1036 if args.tone else 0  # approximately -30 dBFS
        script = ("import math,struct\n"
                  f"level={amplitude}\n"
                  "pcm=b''.join(struct.pack('<hh',int(level*math.sin(2*math.pi*440*n/48000)),"
                  "int(level*math.sin(2*math.pi*660*n/48000))) for n in range(48000))\n"
                  "with open('/tmp/audio.pcm','wb') as f:\n"
                  f" for _ in range({args.seconds}): f.write(pcm)\n")
        ssh('python3 -', data=script.encode())
        # A retained preparation clone may contain an earlier test's marker.
        # Only this playback process may publish the completion we wait for.
        ssh('rm -f /tmp/audio.status')
        # SSH has no local logind seat ACL. Run ALSA directly as root rather
        # than changing the fixture's account groups or device permissions.
        ssh("sudo amixer -c Audio sset PCM 80% unmute; "
            "nohup sh -c 'sudo aplay -D hw:Audio -t raw -f S16_LE -r 48000 -c 2 /tmp/audio.pcm "
            ">/tmp/audio.log 2>&1; echo $? >/tmp/audio.status' </dev/null >/dev/null 2>&1 &")
        # Freeze/resume with samples in flight; aplay must still complete.
        if not args.no_pause:
            guest.pump(0.5)
            guest.send(b'\x01p')
            guest.expect(b'Paused', diagnostic=True)
            guest.pump(0.25)
            guest.send(b'\x01p')
            guest.expect(b'Running', diagnostic=True)
        deadline = time.monotonic() + args.seconds + 90
        while True:
            result = ssh('test -e /tmp/audio.status && cat /tmp/audio.status', success=None)
            if result.returncode == 0:
                report = ssh('cat /tmp/audio.log; cat /proc/asound/card*/stream*; sudo dmesg')
                (output / 'playback.txt').write_bytes(report.stdout + report.stderr)
                assert result.stdout.strip() == b'0', result.stdout
                break
            assert time.monotonic() < deadline, 'playback did not finish'
            for _ in range(20):
                guest.pump(0.1)
        report = ssh('cat /tmp/audio.log; cat /proc/asound/card*/stream*; sudo dmesg')
        (output / 'playback.txt').write_bytes(report.stdout)
        assert b'underrun!!!' not in report.stdout and b'overrun!!!' not in report.stdout
        guest.send(b'\x01x')
        guest.finish()
        assert b'audio: output unavailable' not in guest.stderr, guest.stderr
        host_reports = {
            'underrun_or_timeline_gap': guest.stderr.count(b'audio: playback underrun'),
            'pcm_overflow': guest.stderr.count(b'audio: PCM queue overflow'),
        }
        (output / 'result.json').write_text(json.dumps({
            'seconds': args.seconds, 'cpus': args.cpus, 'pause_resume': not args.no_pause,
            'ram_mib': args.ram_mib, 'ramfb': args.ramfb,
            # Messages are coalesced, so these are report counts, not exact
            # underrun counts. Guest ALSA success alone does not prove continuity.
            'host_output_reports': host_reports,
            'host_continuity_passed': not any(host_reports.values()),
            'signal': 'stereo tone' if args.tone else 'silence',
            'passed': ['UAC2 enumeration', '48 kHz S16_LE stereo', 'master mixer',
                       'ALSA playback without reported XRUN', 'bounded shutdown'],
            'listening_review': 'not performed by this automated test',
        }, indent=2) + '\n')
        assert not any(host_reports.values()), (
            'guest ALSA completed, but host audio reported discontinuities: ' + str(host_reports))
        print('Linux USB audio acceptance passed:', output)
    finally:
        guest.save_logs()
        guest.close()


if __name__ == '__main__':
    main()
