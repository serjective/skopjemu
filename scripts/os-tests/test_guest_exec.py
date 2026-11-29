#!/usr/bin/env python3
"""Opt-in guest command execution with the pinned upstream QEMU Guest Agent.

Uses the same Linux serial-shell initrd, BusyBox control overlay and pinned
qemu-ga as test_guest_agent.py. Expected outputs come from the BusyBox
commands themselves, not from the emulator's encoders.
"""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile
import json

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError, encode_bytes, decode_bytes
from test_linux import Guest, PROMPT, ROOT
from test_uefi import issue
from test_guest_agent import control_fixture, start_agent, await_status

OUTPUT_LIMIT = 64 * 1024  # guest_agent.maximum_exec_output_bytes


def execute(client, argv, **fields):
    reply = client.request(dict({'command': 'guest.exec', 'argv': argv}, **fields))
    reply['stdout'] = decode_bytes(reply.pop('stdout_base64'))
    reply['stderr'] = decode_bytes(reply.pop('stderr_base64'))
    return reply


def failure(client, argv, **fields):
    try:
        client.request(dict({'command': 'guest.exec', 'argv': argv}, **fields))
    except MonitorError as error:
        return str(error)
    raise AssertionError(f'guest.exec unexpectedly succeeded: {argv}')


def mcp_exec(monitor):
    process = subprocess.Popen([sys.executable, str(ROOT / 'scripts/vm/skopjemu_mcp.py'), '--attach', str(monitor),
                                '--allow', 'observe,exec'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    def rpc(identifier, method, params):
        process.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': identifier, 'method': method, 'params': params}) + '\n')
        process.stdin.flush()
        return json.loads(process.stdout.readline())['result']
    rpc(1, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}})
    names = {entry['name'] for entry in rpc(2, 'tools/list', {})['tools']}
    assert 'guest_exec' in names, names
    result = rpc(3, 'tools/call', {'name': 'guest_exec', 'arguments': {'argv': ['/bin/busybox', 'echo', 'MCP'], 'timeout_ms': 10000}})
    assert not result['isError'] and result['content'][1]['text'] == 'stdout:\nMCP\n', result
    process.stdin.close()
    assert process.wait(timeout=10) == 0


def run(args):
    with tempfile.TemporaryDirectory(prefix='guest-exec-', dir=ROOT / 'build') as directory:
        directory = Path(directory)
        initrd = directory / 'agent.cpio'
        initrd.write_bytes(args.initrd.read_bytes() + args.agent_initrd.read_bytes() + control_fixture())
        monitor = directory / 'monitor'
        guest = Guest([str(args.binary.resolve()), '--machine', 'virt-aarch64-v2', '--kernel', str(args.kernel.resolve()),
                       '--initrd', str(initrd), '--guest-agent', '--guest-exec', '--monitor-dir', str(monitor),
                       '--timeout-ms', '180000'])
        try:
            guest.expect(PROMPT, timeout=45)
            with Client(monitor) as client:
                await_status(guest, client, lambda status: status['driver_ready'])
                start_agent(guest)
                status = await_status(guest, client, lambda status: status['ready'])
                assert status['exec_allowed'] and status['exec_pid'] is None, status

                echoed = execute(client, ['/bin/busybox', 'echo', 'Macedonia'])
                assert echoed['exited'] and echoed['exit_code'] == 0 and echoed['signal'] is None, echoed
                assert echoed['stdout'] == b'Macedonia\n' and echoed['stderr'] == b'' and not echoed['host_truncated']
                assert client.request({'command': 'guest.status'})['guest']['exec_pid'] == echoed['pid']

                mixed = execute(client, ['/bin/sh', '-c', 'echo out; echo err >&2; exit 3'])
                assert (mixed['exit_code'], mixed['stdout'], mixed['stderr']) == (3, b'out\n', b'err\n'), mixed
                stdin = execute(client, ['/bin/busybox', 'cat'], input_base64=encode_bytes(b'Skopje\x00\xff'))
                assert stdin['stdout'] == b'Skopje\x00\xff', stdin
                # QGA passes env as the complete environment of the new process.
                environment = execute(client, ['/bin/sh', '-c', 'echo "$GREETING"'], env=['GREETING=zdravo'])
                assert environment['stdout'] == b'zdravo\n', environment
                signalled = execute(client, ['/bin/sh', '-c', 'kill -9 $$'])
                assert signalled['signal'] == 9 and signalled['exit_code'] is None, signalled

                # seq 1 20000 prints 108894 bytes; the host keeps the first 64 KiB.
                large = execute(client, ['/bin/busybox', 'seq', '1', '20000'])
                assert large['exit_code'] == 0 and large['host_truncated'] and len(large['stdout']) == OUTPUT_LIMIT
                assert large['stdout'] == b''.join(b'%d\n' % n for n in range(1, 20001))[:OUTPUT_LIMIT]

                missing = failure(client, ['/no/such/program'])
                assert 'error' in missing or 'failed' in missing, missing
                for invalid in ({'argv': []}, {'argv': ['/bin/env'], 'env': ['NOEQUALS']},
                                {'argv': ['/bin/true'], 'timeout_ms': 0}, {'argv': ['/bin/true'], 'input_base64': '!'}):
                    try:
                        client.request(dict({'command': 'guest.exec'}, **invalid))
                        raise AssertionError(f'invalid exec accepted: {invalid}')
                    except MonitorError as error:
                        assert error.code == 'invalid-command', (invalid, error.code)

                # QGA cannot kill guest-exec processes: a timeout says so.
                timed_out = failure(client, ['/bin/busybox', 'sleep', '30'], timeout_ms=1000)
                assert 'may still be running' in timed_out, timed_out
                pid = client.request({'command': 'guest.status'})['guest']['exec_pid']
                assert pid is not None and pid != large['pid']
                assert f'{pid}'.encode() in issue(guest, '/bin/busybox ps')
                # The agent stays usable after the timeout.
                assert execute(client, ['/bin/busybox', 'true'])['exit_code'] == 0
                mcp_exec(monitor)

                # A guest policy that blocks guest-exec is honoured, not bypassed.
                issue(guest, 'kill $(cat /tmp/agent.pid)')
                await_status(guest, client, lambda status: not status['connected'])
                start_agent(guest, blocked='guest-exec')
                await_status(guest, client, lambda status: status['ready'])
                assert 'disabled' in failure(client, ['/bin/busybox', 'true'])
                client.request({'command': 'quit'})
            guest.finish()
        finally:
            guest.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--kernel', type=Path, required=True)
    parser.add_argument('--initrd', type=Path, required=True)
    parser.add_argument('--agent-initrd', type=Path, required=True)
    args = parser.parse_args()
    # The launch flag is explicit and depends on the agent channel.
    result = subprocess.run([str(args.binary.resolve()), '--guest-exec', '--image', str(ROOT / 'build/guests/spin.elf')],
                            capture_output=True, timeout=10)
    assert result.returncode != 0 and b'--guest-exec requires --guest-agent' in result.stderr, result
    run(args)
    print('guest exec checks passed')


if __name__ == '__main__':
    main()
