#!/usr/bin/env python3
"""Check virtual PMUv3 guest execution, GIC overflow delivery and fresh epochs."""
import argparse
from pathlib import Path
import subprocess
import termios
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest

ROOT = Path(__file__).resolve().parents[2]
READY = b"PMU\n"
TRANSITION_SECONDS = 10  # small interpreter fixture, including scheduler handoff


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    image = str(ROOT / 'build/guests/pmu.elf')
    for boot in (['--backend', 'hvf', '--image', image],
                 ['--image', image, '--backend', 'hvf'],
                 ['--kernel', 'missing-Image'],
                 ['--firmware', 'missing-code', '--uefi-vars', 'missing-vars']):
        result = subprocess.run([binary, '--pmu', 'virtual', *boot], capture_output=True, timeout=TRANSITION_SECONDS)
        assert result.returncode == 2 and b'no retired-instruction event source' in result.stderr, result
    invalid = subprocess.run([binary, '--pmu', 'invalid', '--image', image], capture_output=True, timeout=TRANSITION_SECONDS)
    assert invalid.returncode == 2 and b'none, virtual, or cycles' in invalid.stderr, invalid
    for backend in ('interp', 'jit'):
        guest = Guest([binary, '--backend', backend, '--pmu', 'virtual', '--image', image,
                       '--timeout-ms', '30000'], tty=True)
        try:
            guest.expect(READY, timeout=TRANSITION_SECONDS)
            guest.send(b'\x01p')
            guest.expect(b'Paused', diagnostic=True)
            guest.send(b'\x01p')
            guest.expect(b'Running', diagnostic=True)
            for command in (b'\x01r', b'r'):
                start = len(guest.stdout)
                guest.send(command)
                guest.expect(READY, start=start, timeout=TRANSITION_SECONDS)
            guest.send(b'q')
            guest.finish()
            assert bytes(guest.stdout) == READY * 3, guest.stdout
            after = termios.tcgetattr(guest.slave)
            after[3] &= ~termios.PENDIN
            guest.before[3] &= ~termios.PENDIN
            assert after == guest.before, 'terminal settings not restored'
        finally:
            (ROOT / 'build' / f'{args.binary.parent.name}-{backend}-pmu-guest.log').write_bytes(guest.stdout)
            (ROOT / 'build' / f'{args.binary.parent.name}-{backend}-pmu-guest.err').write_bytes(guest.stderr)
            guest.close()
    print('virtual PMU: discovery, retired instructions, cycles, GIC overflow, pause/resume, host/guest reset PASS')


if __name__ == '__main__':
    main()
