#!/usr/bin/env python3
"""Boot TCG2 firmware, exercise Linux CRB, and independently replay measured boot."""
import argparse
import base64
import hashlib
from pathlib import Path
import re
import shutil
import struct
import tempfile
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, PROMPT, ROOT
from test_tpm_backend import Sidecar
from test_uefi import issue, table

BUSYBOX = '/usr/local/bin/busybox'  # full tools appended by build_installer_shell.py
EV_NO_ACTION = 3  # metadata records do not extend PCRs
SHA256 = 0x000B


def guest_file(guest, path):
    report = issue(guest, f'echo DATA_BEGIN; {BUSYBOX} base64 {path}; echo DATA_END')
    match = re.search(rb'\r\nDATA_BEGIN\r\n(.*?)\r\nDATA_END\r\n', report, re.S)
    assert match, report
    return base64.b64decode(re.sub(rb'\s', b'', match[1]), validate=True)


def replay(log):
    # TCG PC Client Firmware Profile: the first legacy-format event announces
    # Event2 algorithm widths. Never assume that every bank is SHA-256-sized.
    pcr, kind = struct.unpack_from('<II', log)
    size, = struct.unpack_from('<I', log, 28)
    spec = log[32:32 + size]
    assert pcr == 0 and kind == EV_NO_ACTION and log[8:28] == bytes(20)
    assert spec[:16] == b'Spec ID Event03\0' and spec[21] == 2
    algorithms, = struct.unpack_from('<I', spec, 24)
    widths = dict(struct.unpack_from('<HH', spec, 28 + index * 4) for index in range(algorithms))
    assert widths[SHA256] == 32
    offset = 32 + size
    values = {0: bytes(32), 7: bytes(32)}
    counts = {0: 0, 7: 0}
    while offset < len(log):
        pcr, kind, count = struct.unpack_from('<III', log, offset)
        offset += 12
        digests = {}
        for _ in range(count):
            algorithm, = struct.unpack_from('<H', log, offset)
            offset += 2
            assert algorithm in widths and algorithm not in digests
            digests[algorithm] = log[offset:offset + widths[algorithm]]
            assert len(digests[algorithm]) == widths[algorithm]
            offset += widths[algorithm]
        size, = struct.unpack_from('<I', log, offset)
        offset += 4
        event = log[offset:offset + size]
        assert len(event) == size
        offset += size
        if kind == EV_NO_ACTION:
            if event[:16] == b'StartupLocality\0' and pcr == 0:
                assert len(event) == 17 and event[16] == 0  # this board uses locality0
            continue
        if pcr in values:
            assert SHA256 in digests
            values[pcr] = hashlib.sha256(values[pcr] + digests[SHA256]).digest()
            counts[pcr] += 1
    assert offset == len(log) and min(counts.values()) >= 2, counts
    return values, counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('binary', 'swtpm', 'firmware', 'variables-template', 'kernel', 'initrd'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='tcg-', dir=ROOT / 'build') as name:
        directory = Path(name)
        variables = directory / 'vars.fd'
        shutil.copyfile(args.variables_template, variables)
        sidecar = Sidecar(args.swtpm, directory)
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2',
                       '--firmware', str(args.firmware.resolve()), '--uefi-vars', str(variables),
                       '--tpm-swtpm', str(sidecar.data), '--tpm-control', str(sidecar.control),
                       '--kernel', str(args.kernel.resolve()), '--initrd', str(args.initrd.resolve()), '--timeout-ms', '90000'], tty=True)
        try:
            start = 0
            for epoch in range(2):
                guest.expect(PROMPT, start=start, timeout=40)
                issue(guest, 'modprobe tpm_crb; mount -t securityfs securityfs /sys/kernel/security')
                report = issue(guest, 'cat /sys/class/tpm/tpm0/tpm_version_major; ls /dev/tpm0 /dev/tpmrm0')
                assert b'\r\n2\r\n' in report and b'/dev/tpmrm0' in report, report
                description = table(guest, 'TPM2')
                assert len(description) == 52 and description[8] == 4
                assert struct.unpack_from('<HHQI', description, 36) == (0, 0, 0x0C000040, 7)
                log = guest_file(guest, '/sys/kernel/security/tpm0/binary_bios_measurements')
                values, counts = replay(log)
                for pcr, expected in values.items():
                    report = issue(guest, f'cat /sys/class/tpm/tpm0/pcr-sha256/{pcr}')
                    assert expected.hex().upper().encode() in report.upper(), report
                (ROOT / 'build' / f'{args.binary.parent.name}-tcg-epoch{epoch}.bin').write_bytes(log)
                if epoch == 0:
                    guest.send(b'\x01p')
                    guest.expect(b'Paused', diagnostic=True)
                    guest.send(b'\x01p')
                    guest.expect(b'Running', diagnostic=True)
                    start = len(guest.stdout)
                    guest.send(b'\x01r')
                    guest.expect(b'Reset requested', diagnostic=True)
            guest.send(b'poweroff -f\n')
            guest.finish()
            assert b'TPM2Startup: TPM_RC_SUCCESS' in guest.stdout
            print('TCG2 firmware and Linux CRB: TPM2 discovery, measured-boot PCR0/PCR7 replay, pause/reset and shutdown')
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-tpm-guest.log').write_bytes(guest.stdout + guest.stderr)
            guest.close()
            sidecar.close()


if __name__ == '__main__':
    main()
