#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import pty
import select
import subprocess

ROOT = Path(__file__).resolve().parents[2]
p = argparse.ArgumentParser(); p.add_argument('--binary', type=Path, required=True)
args = p.parse_args()
results = []
for backend in ('interp', 'jit', 'hvf'):
    for mode in ('psci', 'terminal'):
        master, slave = pty.openpty() if mode == 'terminal' else (None, None)
        process = subprocess.Popen([str(args.binary.resolve()), '--backend', backend,
            '--image', str(ROOT/'build/guests/psci_reset.elf'), '--timeout-ms', '5000'],
            stdin=slave if slave is not None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def ready(expected=b'R'):
            readable, _, _ = select.select([process.stdout], [], [], 3)
            assert readable and os.read(process.stdout.fileno(), 1) == expected, (backend, mode, process.poll())
        def send(data):
            if master is not None: os.write(master, data)
            else: process.stdin.write(data); process.stdin.flush()
        try:
            ready()
            # Firmware reset leaves queued q's; terminal reset must discard the
            # preceding q in its own unsubmitted input batch as well.
            send(b'rqq' if mode == 'psci' else b'q\x01r')
            ready()
            # Fresh input must be serviced. Any older q would shut down first;
            # this is a progress assertion, not a scheduler-dependent delay.
            send(b's'); ready(b'S')
            send(b'q')
            output, diagnostics = process.communicate(timeout=3)
            assert process.returncode == 0 and not output, (output, diagnostics)
            if mode == 'psci': assert not diagnostics
            else: assert b'Reset requested' in diagnostics
            results.append({'backend': backend, 'reset': mode, 'ok': True})
            print(f'{backend} {mode} reset input barrier PASS', flush=True)
        finally:
            if process.poll() is None: process.kill(); process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream: stream.close()
            if master is not None: os.close(master); os.close(slave)
(ROOT/'build'/(args.binary.parent.name+'-reset.json')).write_text(json.dumps(results, indent=2)+'\n')
