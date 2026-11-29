#!/usr/bin/env python3
"""Check PMU publication, local-loop interrupts and bounded host controls."""
import argparse
from pathlib import Path
import time
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_hvf_features import terminal_restored
from test_linux import Guest

ROOT = Path(__file__).resolve().parents[2]
BOOT_SECONDS = 15  # shared-host allowance for all CPU startup/interrupt checks
CONTROL_SECONDS = 3  # host control must interrupt an otherwise endless local loop
LOCAL_RUN_SECONDS = 0.05  # five watchdog quanta after the last observable UART exit
RESET_EPOCHS = 3  # initial boot plus two host resets, each with fresh PMU/timer banks
GUEST_LIFETIME_SECONDS = 60  # outer fail-safe if a guest/control check never completes


def check(binary, cpus):
    guest = Guest([str(binary), '--backend', 'hvf', '--pmu', 'cycles',
                   '--machine', 'virt-aarch64-v2', '--cpus', str(cpus),
                   '--image', str(ROOT / f'build/guests/hvf_local{cpus}.elf'),
                   '--timeout-ms', str(GUEST_LIFETIME_SECONDS * 1000)], tty=True)
    ready = f'L{cpus}\n'.encode()
    try:
        for epoch in range(RESET_EPOCHS):
            guest.expect(ready, start=epoch * len(ready), timeout=BOOT_SECONDS)
            # Allow the owners to leave the ready-message checkpoint and enter
            # the endless local loop before requesting a lifecycle transition.
            time.sleep(LOCAL_RUN_SECONDS)
            start = len(guest.stderr)
            guest.send(b'\x01p')
            guest.expect(b'Paused', diagnostic=True, start=start, timeout=CONTROL_SECONDS)
            start = len(guest.stderr)
            guest.send(b'\x01p')
            guest.expect(b'Running', diagnostic=True, start=start, timeout=CONTROL_SECONDS)
            time.sleep(LOCAL_RUN_SECONDS)
            if epoch < RESET_EPOCHS - 1:
                guest.send(b'\x01r')
        guest.send(b'\x01x')
        deadline = time.monotonic() + CONTROL_SECONDS
        while guest.process.poll() is None and time.monotonic() < deadline:
            guest.pump()
        assert guest.process.poll() == 0, 'stop/join did not complete within the control bound'
        guest.finish()
        assert bytes(guest.stdout) == ready * RESET_EPOCHS, guest.stdout
        terminal_restored(guest)
    finally:
        prefix = ROOT / 'build' / f'{binary.parent.name}-hvf-local{cpus}'
        prefix.with_suffix('.out').write_bytes(guest.stdout)
        prefix.with_suffix('.err').write_bytes(guest.stderr)
        guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    for cpus in (2, 4):
        check(args.binary.resolve(), cpus)
    print('HVF local continuation: banked PMU assert/clear, overflow/virtual/physical IRQs, pause/reset/stop PASS')


if __name__ == '__main__':
    main()
