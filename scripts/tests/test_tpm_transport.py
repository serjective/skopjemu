#!/usr/bin/env python3
"""Fault-inject the optional socket adapter; this mock is not a TPM implementation."""
import argparse
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
BUFFER_BYTES = 3968  # CRB locality page minus its 128-byte register area
# Independent swtpm control protocol IDs (tpm_ioctl.h), all network byte order.
CAPABILITIES, INIT, ESTABLISHED, LOCALITY, CANCEL, STOP, BUFFER_SIZE = 1, 2, 4, 5, 9, 14, 17
CAPABILITY_BITS = (1 << 0) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 10) | (1 << 13)
COMMAND = struct.pack('>HIIH', 0x8001, 12, 0x17B, 16)  # TPM_ST_NO_SESSIONS, TPM2_GetRandom(16)
RESPONSE = struct.pack('>HIIH', 0x8001, 28, 0, 16) + bytes(range(16))


def receive(stream, count):
    result = b''
    while len(result) < count:
        part = stream.recv(count - len(result))
        assert part, 'driver disconnected before its complete request'
        result += part
    return result


def fragment(stream, data):
    # Split every size field and payload across host poll iterations.
    for byte in data:
        stream.sendall(bytes([byte]))
        time.sleep(.002)


def serve(control_listener, data_listener, scenario, errors):
    try:
        with control_listener.accept()[0] as control:
            control.settimeout(5)
            assert receive(control, 4) == struct.pack('>I', CAPABILITIES)
            capabilities = CAPABILITY_BITS if scenario != 'missing-capability' else 0
            fragment(control, struct.pack('>II', 0, capabilities))
            if scenario == 'missing-capability':
                return
            assert receive(control, 4) == struct.pack('>I', STOP)
            if scenario == 'control-disconnect':
                control.sendall(bytes(2))  # incomplete status, not a valid acknowledgement
                return
            fragment(control, struct.pack('>I', 1 if scenario == 'control-reject' else 0))
            if scenario == 'control-reject':
                return
            assert receive(control, 8) == struct.pack('>II', BUFFER_SIZE, BUFFER_BYTES)
            size = BUFFER_BYTES if scenario != 'buffer-mismatch' else BUFFER_BYTES - 1
            fragment(control, struct.pack('>IIII', 0, size, 1024, 65536))
            if scenario == 'buffer-mismatch':
                return
            assert receive(control, 8) == struct.pack('>II', INIT, 0)
            fragment(control, bytes(4))
            assert receive(control, 5) == struct.pack('>IB', LOCALITY, 0)
            fragment(control, bytes(4))
            assert receive(control, 4) == struct.pack('>I', ESTABLISHED)
            fragment(control, bytes(8))
            with data_listener.accept()[0] as data:
                data.settimeout(5)
                assert receive(data, len(COMMAND)) == COMMAND
                if scenario.startswith('cancel-'):
                    assert receive(control, 4) == struct.pack('>I', CANCEL)
                    # A complete TPM response may precede the control reply.
                    # The adapter must consume both before accepting another command.
                    fragment(data, RESPONSE)
                    if scenario == 'cancel-disconnect':
                        control.sendall(bytes(2))
                        return
                    if scenario == 'cancel-timeout':
                        assert control.recv(1) == b''  # bounded driver timeout closes the stream
                        return
                    fragment(control, struct.pack('>I', 1 if scenario == 'cancel-reject' else 0))
                    if scenario == 'cancel-reject':
                        return
                elif scenario in ('short-length', 'oversized-length'):
                    length = 9 if scenario == 'short-length' else BUFFER_BYTES + 1
                    fragment(data, struct.pack('>HII', 0x8001, length, 0))
                    return
                elif scenario == 'response-disconnect':
                    fragment(data, RESPONSE[:15])
                    return
                else:
                    fragment(data, RESPONSE)
                # Reuse the sockets, proving no stale cancellation/status bytes
                # leak into the next response and exactly one completion occurs.
                assert receive(data, len(COMMAND)) == COMMAND
                if scenario == 'cancel-fragmented':
                    assert receive(control, 4) == struct.pack('>I', CANCEL)
                    fragment(control, bytes(4))
                fragment(data, RESPONSE)
    except BaseException as error:
        errors.append(error)


def check(driver, scenario, diagnostic=None):
    with tempfile.TemporaryDirectory(prefix='tpm-wire-', dir=ROOT / 'build') as name:
        directory = Path(name)
        with socket.socket(socket.AF_UNIX) as control, socket.socket(socket.AF_UNIX) as data:
            control_path, data_path = directory / 'ctrl', directory / 'data'
            control.bind(str(control_path))
            data.bind(str(data_path))
            for listener in (control, data):
                listener.listen(1)
                listener.settimeout(5)
            commands = directory / 'commands.bin'
            commands.write_bytes(COMMAND * 2)
            errors = []
            worker = threading.Thread(target=serve, args=(control, data, scenario, errors), daemon=True)
            worker.start()
            command = [str(driver.resolve()), str(data_path), str(control_path), str(commands)]
            if scenario.startswith('cancel-'):
                command.append('cancel')
            result = subprocess.run(command, capture_output=True, timeout=8)
            worker.join(timeout=6)
            assert not worker.is_alive() and not errors, (scenario, errors)
            if diagnostic:
                assert result.returncode != 0 and diagnostic in result.stderr, (scenario, result)
                assert not result.stdout, (scenario, 'partial/failed response escaped', result.stdout)
            else:
                assert result.returncode == 0 and result.stdout == RESPONSE * 2, (scenario, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--driver', type=Path, required=True)
    args = parser.parse_args()
    cases = {
        'fragmented': None,
        'cancel-fragmented': None,
        'missing-capability': b'lacks required',
        'control-disconnect': b'closed its control socket',
        'control-reject': b'rejected a control request',
        'buffer-mismatch': b'cannot use the CRB buffer size',
        'short-length': b'invalid length',
        'oversized-length': b'invalid length',
        'response-disconnect': b'closed response socket',
        'cancel-reject': b'rejected cancellation',
        'cancel-disconnect': b'closed control socket during cancellation',
        'cancel-timeout': b'cancellation timed out',
    }
    for scenario, diagnostic in cases.items():
        check(args.driver, scenario, diagnostic)
    print(f'swtpm transport: {len(cases)} fragmentation, cancellation and failure cases passed')


if __name__ == '__main__':
    main()
