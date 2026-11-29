#!/usr/bin/env python3
import fcntl
import os
from pathlib import Path
import signal
import socket
import sys
import termios
import time
import tty


def record(event):
    with Path(os.environ['SK_LAUNCH_TEST_EVENTS']).open('a') as stream:
        stream.write(event + '\n')


def value(flag):
    return sys.argv[sys.argv.index(flag) + 1]


if len(sys.argv) > 1 and sys.argv[1] == 'socket':
    record('tpm-start')
    endpoints = []
    for option in ('--server', '--ctrl'):
        fields = dict(field.split('=', 1) for field in value(option).split(','))
        endpoint = socket.socket(socket.AF_UNIX)
        endpoint.bind(fields['path'])
        endpoint.listen()
        endpoints.append(endpoint)
        if os.environ.get('SK_LAUNCH_TEST_TPM') == 'partial':
            # Publish one endpoint before failing, as a failed engine can do.
            time.sleep(0.15)
            sys.exit(9)

    def tpm_stop(number, frame):
        record('tpm-stop')
        sys.exit(0)

    signal.signal(signal.SIGTERM, tpm_stop)
    if os.environ.get('SK_LAUNCH_TEST_TPM') == 'stubborn':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if os.environ.get('SK_LAUNCH_TEST_TPM') == 'dies':
        time.sleep(0.3)
        record('tpm-died')
        sys.exit(9)
    while True:
        time.sleep(0.05)
else:
    # Model the emulator's independent image locks. The launcher must hand off
    # its preflight locks before execution, while retaining its process locks.
    files = []
    for option in ('--uefi-vars', '--disk'):
        if option in sys.argv:
            stream = open(value(option), 'rb')
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            files.append(stream)
    record('guest-start')
    mode = os.environ.get('SK_LAUNCH_TEST_GUEST', 'echo')
    if mode == 'tty-crash':
        tty.setraw(0)
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == 'hold':
        def guest_stop(number, frame):
            # Observe that the TPM remains alive until guest cleanup completes.
            if '--tpm-control' in sys.argv:
                with socket.socket(socket.AF_UNIX) as connection:
                    connection.connect(value('--tpm-control'))
            record('guest-stop')
            sys.exit(0)

        signal.signal(signal.SIGTERM, guest_stop)
        print('READY', flush=True)
        while True:
            time.sleep(0.05)
    sys.stdout.buffer.write(sys.stdin.buffer.read())
    sys.stdout.buffer.flush()
    print('guest diagnostic', file=sys.stderr)
    record('guest-stop')
    sys.exit(7 if mode == 'exit7' else 0)
