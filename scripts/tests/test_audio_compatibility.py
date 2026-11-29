#!/usr/bin/env python3
"""Check audio profile propagation and reset using a tiny disposable HVF guest.

The host output opens but no PCM is played. Captures contain only fixture RAM;
the user's running VM is never paused or inspected by this test.
"""
import argparse
from pathlib import Path
import tempfile

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from diagnostic_capture import capture
from test_input import InputGuest, PAUSE, RESET, STOP
from test_linux import ROOT


def check(binary, directory, mode):
    prefix = directory / mode
    command = [str(binary), '--backend', 'hvf', '--machine', 'virt-aarch64-v2',
               '--ram-mib', '4', '--display', 'headless',
               '--image', str(ROOT / 'build/guests/psci_reset.elf'),
               '--diagnostic-prefix', str(prefix), '--timeout-ms', '30000']
    if mode != 'none':
        command += ['--audio', 'host']
    if mode == 'windows':
        command += ['--audio-compat', 'windows']
    guest = InputGuest(command)
    try:
        guest.expect(b'R', timeout=10)
        for epoch in range(2):
            state = capture(guest, prefix)
            if mode == 'none':
                assert state.instances('audio') == []
            else:
                assert state.get('audio', 0, 'windows_feedback') == (mode == 'windows')
                assert state.get('audio', 0, 'output_available') == 1
                assert state.get('audio', 0, 'queued_frames') == 0
            # capture() refuses overwrites. Remove only this test's completed
            # captures before exercising the reconstructed device after reset.
            state.state_path.unlink()
            state.ram_path.unlink()
            if epoch == 0:
                start = len(guest.stdout)
                guest.operation(RESET)
                guest.operation(PAUSE, 0)
                guest.expect(b'R', start=start, timeout=10)
        guest.operation(STOP)
        guest.finish()
        print(f'{mode}: device profile, reset and audio owner retirement passed', flush=True)
    finally:
        guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='audio-compat-', dir=ROOT / 'build') as directory:
        for mode in ('none', 'standard', 'windows'):
            check(args.binary.resolve(), Path(directory), mode)


if __name__ == '__main__':
    main()
