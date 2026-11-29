#!/usr/bin/env python3
import argparse
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
p = argparse.ArgumentParser()
p.add_argument('--binary', type=Path, required=True)
args = p.parse_args()
results = []
for backend in ('interp', 'jit', 'hvf'):
    for optimization in (0, 2):
        image = ROOT / f'build/guests/monitor_O{optimization}.elf'
        process = subprocess.Popen([str(args.binary.resolve()), '--backend', backend,
            '--image', str(image), '--timeout-ms', '15000'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        output = bytearray()
        errors = bytearray()

        def until(token, start=0):
            deadline = time.monotonic() + 5
            while token not in output[start:] and time.monotonic() < deadline:
                streams, _, _ = select.select([process.stdout, process.stderr], [], [], 0.1)
                for stream in streams:
                    data = os.read(stream.fileno(), 4096)
                    (output if stream is process.stdout else errors).extend(data)
                if process.poll() is not None:
                    break
            assert token in output[start:], (backend, optimization, token, bytes(output), bytes(errors))
            assert not errors and b'GUEST TRAP' not in output, (bytes(output), bytes(errors))

        def send(data):
            process.stdin.write(data)
            process.stdin.flush()

        try:
            until(b'skopje> ')
            mark = len(output)
            send(b'tc')
            until(b'RAM checksum 0x43d64bc9eec23300\r\n', mark)
            until(b'timer: 3 interrupts handled\r\n', mark)
            mark = len(output)
            send(b'i')
            until(b'RX dropped 0x0000000000000000\r\n', mark)
            assert b'IRQs 0x0000000000000003' in output[mark:]
            match = re.search(rb'counter 0x([0-9a-f]+) frequency 0x([0-9a-f]+)', output[mark:])
            assert match and int(match[1], 16) > 0 and int(match[2], 16) > 0
            mark = len(output)
            send(b'z')
            until(b'unknown command; press ? for help\r\n', mark)
            mark = len(output)
            send(b'r')
            until(b'Skopjemu monitor (Yugolang)', mark)
            until(b'skopje> ', output.index(b'Skopjemu monitor (Yugolang)', mark))
            mark = len(output)
            send(b'i')
            until(b'RX dropped 0x0000000000000000\r\n', mark)
            assert b'IRQs 0x0000000000000000' in output[mark:]
            send(b'q')
            tail, diagnostics = process.communicate(timeout=3)
            output.extend(tail); errors.extend(diagnostics)
            assert process.returncode == 0 and not errors and b'bye\r\n' in output
            results.append({'backend': backend, 'guest_optimization': optimization,
                            'ok': True, 'transcript': output.decode()})
            print(f'{backend} monitor O{optimization}: combined IRQs, RAM, counters, reset, shutdown PASS', flush=True)
        finally:
            if process.poll() is None:
                process.kill(); process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
(ROOT / 'build' / (args.binary.parent.name+'-monitor.json')).write_text(json.dumps(results, indent=2)+'\n')
