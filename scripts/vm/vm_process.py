from contextlib import contextmanager, ExitStack
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import termios
import time

from vm_config import ConfigError

# Host process responsiveness budgets, in seconds; never a guest boot deadline.
POLL_SECONDS = 0.05
TPM_START_SECONDS = 5
TPM_STOP_SECONDS = 5
VM_STOP_SECONDS = 15


def diagnostic(message):
    print(f'skopjemu-vm: {message}', file=sys.stderr, flush=True)


@contextmanager
def launch_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ConfigError(f'launch lock is not a regular file: {path}')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ConfigError(f'VM or TPM state is already in use (lock: {path})') from error
        yield
    finally:
        os.close(descriptor)


@contextmanager
def guard_images(profile):
    # Check before even touching TPM sockets. Keep these locks through TPM
    # startup, then hand off to the emulator's own inode-based image locks.
    with ExitStack() as guards:
        for path, exclusive in profile.guarded_images():
            stream = guards.enter_context(path.open('rb'))
            operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
            try:
                fcntl.flock(stream, operation | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ConfigError(f'guest file is already in use: {path}') from error
        yield


def socket_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(info.st_mode):
        raise ConfigError(f'refusing to remove a non-socket TPM endpoint: {path}')
    return info.st_dev, info.st_ino


def discard_stale_sockets(tpm):
    identities = {}
    # Probe both endpoints before removing either. An active or unresponsive
    # engine belongs to someone else; never adopt or shut it down implicitly.
    for path in (tpm.data, tpm.control):
        identity = socket_identity(path)
        if identity is None:
            continue
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(POLL_SECONDS)
            try:
                connection.connect(str(path))
            except (ConnectionRefusedError, FileNotFoundError):
                identities[path] = identity
            else:
                raise ConfigError(f'an external TPM is already listening: {path}')
    for path, identity in identities.items():
        if socket_identity(path) == identity:
            path.unlink()
        else:
            raise ConfigError(f'TPM endpoint changed during startup: {path}')


def stop_process(process, seconds, label):
    if process is None or process.poll() is not None:
        return False
    process.terminate()
    try:
        process.wait(timeout=seconds)
        return False
    except subprocess.TimeoutExpired:
        diagnostic(f'{label} did not stop within {seconds}s; killing the owned process')
        process.kill()
        process.wait()
        return True


class TpmProcess:
    def __init__(self, config, run):
        self.config = config
        self.run = run
        self.process = None
        self.log = None
        self.endpoints = {}
        self.cleanup_error = None

    def start(self):
        discard_stale_sockets(self.config)
        self.log = (self.run / 'swtpm.log').open('xb')
        command = [
            str(self.config.binary), 'socket', '--tpm2',
            '--tpmstate', f'dir={self.config.state},mode=0600',
            '--server', f'type=unixio,path={self.config.data},mode=0600',
            '--ctrl', f'type=unixio,path={self.config.control},mode=0600',
            '--flags', 'startup-none',
        ]
        # The TPM must outlive a terminal signal until the VM releases it.
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                        stdout=self.log, stderr=self.log, start_new_session=True)
        deadline = time.monotonic() + TPM_START_SECONDS
        while self.process.poll() is None:
            for path in (self.config.data, self.config.control):
                identity = socket_identity(path)
                if identity is not None:
                    self.endpoints[path] = identity
            if len(self.endpoints) == 2:
                return
            if time.monotonic() >= deadline:
                break
            time.sleep(POLL_SECONDS)
        raise ConfigError(f'TPM failed to start; see {self.run / "swtpm.log"}')

    def close(self):
        forced = stop_process(self.process, TPM_STOP_SECONDS, 'TPM')
        if self.log:
            self.log.close()
        # Remove only sockets observed from our own engine, never state files
        # or an endpoint replaced by another process.
        for path, identity in self.endpoints.items():
            try:
                current = socket_identity(path)
                if current == identity:
                    path.unlink()
                elif current is not None:
                    raise ConfigError(f'TPM endpoint was replaced; leaving it intact: {path}')
            except (ConfigError, OSError) as error:
                self.cleanup_error = str(error)
                diagnostic(self.cleanup_error)
        if self.process and self.process.returncode not in (0, -signal.SIGTERM):
            self.cleanup_error = f'TPM exited with status {self.process.returncode}'
            diagnostic(self.cleanup_error)
        return forced


@contextmanager
def shutdown_signals():
    requested = []

    def request(number, frame):
        if not requested:
            requested.append(number)

    previous = {number: signal.signal(number, request)
                for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield requested
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextmanager
def terminal_fallback():
    # Yugo restores the terminal on normal exits. Retain a host-side fallback
    # for a crash or forced kill, when its destructor cannot run.
    saved = termios.tcgetattr(0) if os.isatty(0) else None
    try:
        yield
    finally:
        if saved is not None:
            termios.tcsetattr(0, termios.TCSANOW, saved)


def write_record(path, record):
    with path.open('x') as output:
        json.dump(record, output, indent=2)
        output.write('\n')


def launch(profile, action):
    with ExitStack() as locks:
        locks.enter_context(launch_lock(profile.lock))
        if profile.tpm:
            # Profiles sharing the same TPM remain mutually exclusive even if
            # they have distinct runtime directories, disks and profile files.
            locks.enter_context(launch_lock(profile.tpm.state / '.skopjemu.lock'))
        with shutdown_signals() as requested, terminal_fallback():
            return run_owned_processes(profile, action, requested)


def run_owned_processes(profile, action, requested):
    guest = None
    tpm = None
    run = None
    forced_vm = False
    forced_tpm = False
    failure = None
    exit_code = 1
    try:
        with guard_images(profile):
            profile.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
            # mkdtemp is exclusive and private; evidence never replaces a
            # previous run and a final screenshot always has a fresh path.
            run = Path(tempfile.mkdtemp(prefix='run-', dir=profile.runtime))
            if profile.tpm:
                tpm = TpmProcess(profile.tpm, run)
                tpm.start()
            command = profile.command(run)
            write_record(run / 'launch.json', {
                'profile': str(profile.source), 'name': profile.name, 'action': action,
                'command': command, 'launcher_pid': os.getpid(),
            })
        if not requested:
            # Inherit all three streams. Yugo owns raw terminal mode, Ctrl-A
            # escapes, byte-transparent pipes, signals and terminal restoration.
            guest = subprocess.Popen(command)
            diagnostic(f'{profile.name}: PID {guest.pid}; run record: {run}')
            stop_deadline = None
            while guest.poll() is None:
                if tpm and tpm.process.poll() is not None:
                    raise ConfigError('TPM exited while the VM was running')
                if requested and stop_deadline is None:
                    guest.terminate()
                    stop_deadline = time.monotonic() + VM_STOP_SECONDS
                if stop_deadline is not None and time.monotonic() >= stop_deadline:
                    forced_vm = stop_process(guest, 0, 'VM')
                time.sleep(POLL_SECONDS)
            exit_code = guest.returncode if guest.returncode >= 0 else 128 - guest.returncode
        if requested:
            exit_code = 128 + requested[0]
    except BaseException as error:
        failure = str(error)
        raise
    finally:
        # Never stop the TPM while an owned VM could still be using it. A host
        # stop is not a Windows shutdown: use guest shutdown for filesystem flush.
        forced_vm = stop_process(guest, VM_STOP_SECONDS, 'VM') or forced_vm
        if tpm:
            forced_tpm = tpm.close()
        if run:
            write_record(run / 'result.json', {
                'guest_exit_code': guest.returncode if guest else None,
                'requested_signal': requested[0] if requested else None,
                'forced_vm_stop': forced_vm, 'forced_tpm_stop': forced_tpm,
                'error': failure, 'tpm_cleanup_error': tpm.cleanup_error if tpm else None,
            })
    # A TPM forced kill can lose persistent state even if the guest exited
    # cleanly. Report the cleanup failure instead of silently returning success.
    cleanup_failed = forced_vm or forced_tpm or (tpm and tpm.cleanup_error is not None)
    return 1 if cleanup_failed else exit_code
