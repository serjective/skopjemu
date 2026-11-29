#!/usr/bin/env python3
"""Exercise a real optional swtpm with independent TPM2 wire packets and NV state."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
NO_SESSIONS, SESSIONS = 0x8001, 0x8002  # TPM_ST_* packet tags
OWNER = 0x40000001  # TPM_RH_OWNER
PASSWORD = 0x40000009  # TPM_RS_PW, empty authorization for this isolated fixture
NV_INDEX = 0x01500016  # ordinary owner-controlled test NV index
SHA256 = 0x000B  # TPM_ALG_SHA256
NV_OWNER_WRITE, NV_OWNER_READ, NV_NO_DA = 1 << 1, 1 << 17, 1 << 25
STARTUP, RANDOM, PCR_READ, PCR_EXTEND = 0x144, 0x17B, 0x17E, 0x182
NV_DEFINE, NV_WRITE, NV_READ, NV_UNDEFINE = 0x12A, 0x137, 0x14E, 0x122


def packet(code, body=b'', handles=()):
    tag = NO_SESSIONS
    if handles:
        tag = SESSIONS
        authorization = struct.pack('>IHBH', PASSWORD, 0, 0, 0)
        body = struct.pack('>' + 'I' * len(handles), *handles) + struct.pack('>I', len(authorization)) + authorization + body
    return struct.pack('>HII', tag, 10 + len(body), code) + body


def responses(blob):
    result = []
    while blob:
        tag, size, code = struct.unpack_from('>HII', blob)
        assert tag in (NO_SESSIONS, SESSIONS) and 10 <= size <= len(blob), blob
        assert code == 0, f'TPM response code {code:#x}'
        data = blob[10:size]
        if tag == SESSIONS:
            parameter_size, = struct.unpack_from('>I', data)
            # Password response: nonceSize0, continueSession=1, hmacSize0.
            assert data[4 + parameter_size:] == b'\0\0\x01\0\0', data
            data = data[4:4 + parameter_size]
        result.append(data)
        blob = blob[size:]
    return result


def pcr_digest(response):
    update, selections = struct.unpack_from('>II', response)
    algorithm, selected_bytes = struct.unpack_from('>HB', response, 8)
    assert selections == 1 and algorithm == SHA256 and selected_bytes == 3
    assert response[11:14] == b'\x01\0\0'  # PCR0 only
    count, size = struct.unpack_from('>IH', response, 14)
    assert count == 1 and size == 32 and len(response) == 20 + size
    return response[20:]


class Sidecar:
    def __init__(self, binary, directory):
        self.data, self.control = directory / 'data', directory / 'ctrl'
        self.log = (directory / 'swtpm.log').open('ab')
        self.process = subprocess.Popen([
            str(binary.resolve()), 'socket', '--tpm2', '--tpmstate', f'dir={directory},mode=0600',
            '--server', f'type=unixio,path={self.data},mode=0600',
            '--ctrl', f'type=unixio,path={self.control},mode=0600',
            '--flags', 'startup-none',
        ], stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + 5
        while not (self.data.exists() and self.control.exists()):
            assert self.process.poll() is None, (directory / 'swtpm.log').read_text()
            assert time.monotonic() < deadline, 'swtpm did not create sockets'
            time.sleep(.01)

    def close(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            raise AssertionError('swtpm did not terminate')
        finally:
            self.log.close()
            # An external crash may leave only these private fixture sockets.
            self.data.unlink(missing_ok=True)
            self.control.unlink(missing_ok=True)


def run(driver, sidecar, directory, commands, checkpoint=None):
    path = directory / 'commands.bin'
    path.write_bytes(b''.join(commands))
    completed = subprocess.run([str(driver.resolve()), str(sidecar.data), str(sidecar.control), str(path), *(checkpoint or ())],
                               capture_output=True, timeout=15)
    assert completed.returncode == 0, completed.stderr
    replies = responses(completed.stdout)
    assert len(replies) == len(commands)
    return replies


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--driver', type=Path, required=True)
    parser.add_argument('--swtpm', type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='tpm-', dir=ROOT / 'build') as name:
        directory = Path(name)
        sidecar = Sidecar(args.swtpm, directory)
        startup = packet(STARTUP, struct.pack('>H', 0))  # TPM_SU_CLEAR
        read = packet(PCR_READ, struct.pack('>IHB', 1, SHA256, 3) + b'\x01\0\0')
        measured = hashlib.sha256(b'Skopjemu TPM acceptance').digest()
        extend = packet(PCR_EXTEND, struct.pack('>IH', 1, SHA256) + measured, handles=(0,))
        persistent = b'Skopje67'
        public = struct.pack('>IHIHH', NV_INDEX, SHA256, NV_OWNER_WRITE | NV_OWNER_READ | NV_NO_DA, 0, len(persistent))
        define = packet(NV_DEFINE, struct.pack('>HH', 0, len(public)) + public, handles=(OWNER,))
        write = packet(NV_WRITE, struct.pack('>H', len(persistent)) + persistent + bytes(2), handles=(OWNER, NV_INDEX))
        nv_read = packet(NV_READ, struct.pack('>HH', len(persistent), 0), handles=(OWNER, NV_INDEX))
        try:
            replies = run(args.driver, sidecar, directory, [startup, packet(RANDOM, struct.pack('>H', 16)), read, extend, read, define, write, nv_read])
            assert replies[0] == b'' and replies[1][:2] == b'\0\x10' and len(replies[1]) == 18
            assert pcr_digest(replies[2]) == bytes(32)
            assert pcr_digest(replies[4]) == hashlib.sha256(bytes(32) + measured).digest()
            assert replies[7] == struct.pack('>H', len(persistent)) + persistent
            # A new adapter power-cycles the same process. PCRs reset; NV remains.
            replies = run(args.driver, sidecar, directory, [startup, read, nv_read])
            assert pcr_digest(replies[1]) == bytes(32)
            assert replies[2] == struct.pack('>H', len(persistent)) + persistent
        finally:
            sidecar.close()
        # Restart the external process too, proving NV persisted to its private
        # state files rather than merely remaining in adapter/process memory.
        sidecar = Sidecar(args.swtpm, directory)
        try:
            replies = run(args.driver, sidecar, directory, [startup, read, nv_read, packet(NV_UNDEFINE, handles=(OWNER, NV_INDEX))])
            assert pcr_digest(replies[1]) == bytes(32)
            assert replies[2] == struct.pack('>H', len(persistent)) + persistent
        finally:
            sidecar.close()
        # Unlike a power cycle, persistent resume retains volatile PCR state
        # without guest Startup or re-executing PCR_Extend in the new process.
        sidecar = Sidecar(args.swtpm, directory)
        state_file = directory / 'suspended-tpm'
        try:
            replies = run(args.driver, sidecar, directory, [startup, extend, read], ['save', str(state_file)])
            expected = pcr_digest(replies[-1])
            assert expected == hashlib.sha256(bytes(32) + measured).digest()
        finally:
            sidecar.close()
        sidecar = Sidecar(args.swtpm, directory)
        try:
            replies = run(args.driver, sidecar, directory, [read], ['restore', str(state_file)])
            assert pcr_digest(replies[0]) == expected
        finally:
            sidecar.close()
        report = {'swtpm_version': subprocess.check_output([str(args.swtpm.resolve()), '--version'], text=True).strip(),
                  'passed': ['startup', 'random', 'SHA256 PCR read/extend', 'adapter power cycle', 'NV persistence across process restart', 'volatile PCR continuity across suspend/process restart']}
        (ROOT / 'build/tpm-backend.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report))


if __name__ == '__main__':
    main()
