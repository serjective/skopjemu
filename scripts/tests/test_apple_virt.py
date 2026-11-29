#!/usr/bin/env python3
"""skopjemu-apple-virt launcher tests with synthetic guests (no operating system).

The guests in tests/guests/vz_*.S are bare arm64 Linux Image headers:
vz_idle waits for interrupts forever and vz_poweroff requests PSCI SYSTEM_OFF.
They exercise the launcher, Apple's Virtualization.framework lifecycle and the
terminal contract without booting Linux. OS-level checks live in tests/os.
"""
import argparse
import os
import pty
import select
import socket
import signal
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client, MonitorError

ROOT = Path(__file__).resolve().parents[2]
GUESTS = ROOT / "build/guests"
# CTest SKIP_RETURN_CODE: the host cannot run Virtualization.framework VMs.
SKIP = 77
# Generous bounds for a loaded build host; VZ normally starts in milliseconds.
STARTUP_SECONDS = 10
EXIT_SECONDS = 20
USAGE_ERROR = 2
TIMEOUT_STATUS = 124

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--binary", type=Path, required=True)
args = parser.parse_args()
BINARY = str(args.binary.resolve())


def run(arguments, stdin=b"", timeout=EXIT_SECONDS, cwd=None):
    return subprocess.run([BINARY, *arguments], input=stdin, capture_output=True, timeout=timeout, cwd=cwd)


def guest(name):
    path = GUESTS / f"{name}.bin"
    if not path.exists():
        raise SystemExit(f"{path} is missing; build the guests target first")
    return str(path)


def passed(name):
    print(f"{name} PASS", flush=True)


def host_supported():
    probe = run(["--kernel", guest("vz_poweroff"), "--cpus", "1", "--ram-mib", "64"])
    if probe.returncode == 1 and b"does not support Virtualization.framework" in probe.stderr:
        return False
    return True


def usage_errors():
    cases = {
        "no boot source": [],
        "two boot sources": ["--kernel", "a", "--efi-vars", "b"],
        "share ownership": ["--kernel", "a", "--share-uid", "1000"],
        "headless display": ["--kernel", "a", "--display", "headless"],
        "sharp scaling": ["--kernel", "a", "--display", "cocoa", "--display-scaling", "sharp"],
        "exec without agent": ["--kernel", "a", "--guest-exec"],
        "forward without user network": ["--kernel", "a", "--net", "nat", "--hostfwd", "tcp::2222-:22"],
        "unknown option": ["--kernel", "a", "--backend", "hvf"],
    }
    for name, arguments in cases.items():
        result = run(arguments)
        assert result.returncode == USAGE_ERROR, (name, result.returncode, result.stderr)
        assert not result.stdout, (name, result.stdout)
    passed("usage errors exit 2")
    result = run(["--help"])
    assert result.returncode == 0 and b"Virtualization.framework" in result.stdout
    assert b"--kernel IMAGE" in result.stdout and b"--efi-vars STORE" in result.stdout
    passed("help")


def subcommands():
    with tempfile.TemporaryDirectory() as directory:
        store = Path(directory) / "efi.store"
        result = run(["efi-vars-create", str(store)])
        assert result.returncode == 0 and store.stat().st_size > 0, result.stderr
        again = run(["efi-vars-create", str(store)])
        assert again.returncode == 1 and again.stderr, "an existing variable store must not be replaced"
        identity = Path(directory) / "machine.id"
        result = run(["machine-id-create", str(identity)])
        assert result.returncode == 0 and identity.stat().st_size > 0, result.stderr
        assert oct(identity.stat().st_mode & 0o777) == oct(0o600)
        again = run(["machine-id-create", str(identity)])
        assert again.returncode == 1
        # The same identifier boots; an unrelated file is rejected by VZ.
        result = run(["--kernel", guest("vz_poweroff"), "--machine-id", str(identity)])
        assert result.returncode == 0, result.stderr
        bogus = Path(directory) / "bogus.id"
        bogus.write_bytes(b"not a property list")
        result = run(["--kernel", guest("vz_poweroff"), "--machine-id", str(bogus)])
        assert result.returncode == 1 and b"identifier" in result.stderr, result.stderr
    passed("efi-vars-create and machine identifiers")


def guest_power_off():
    result = run(["--kernel", guest("vz_poweroff")])
    assert result.returncode == 0 and not result.stdout and not result.stderr, (result.returncode, result.stderr)
    passed("guest power-off exits 0")


def missing_kernel():
    with tempfile.TemporaryDirectory() as directory:
        result = run(["--kernel", str(Path(directory) / "absent")])
    assert result.returncode == 1 and b"boot loader" in result.stderr, result.stderr
    passed("invalid boot loader reports Virtualization.framework's reason")


def timeout():
    started = time.monotonic()
    result = run(["--kernel", guest("vz_idle"), "--timeout-ms", "1500"])
    assert result.returncode == TIMEOUT_STATUS and b"timed out" in result.stderr, (result.returncode, result.stderr)
    assert time.monotonic() - started >= 1.5
    passed("timeout exits 124")


def shutdown_signals():
    for sent in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        process = subprocess.Popen([BINARY, "--kernel", guest("vz_idle")], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(1)
        process.send_signal(sent)
        stdout, stderr = process.communicate(timeout=EXIT_SECONDS)
        assert process.returncode == 0 and not stdout and not stderr, (sent, process.returncode, stderr)
    passed("SIGTERM, SIGINT and SIGHUP stop the VM and exit 0")


def pipe_input_is_transparent():
    # A pipe's Ctrl-A x is guest input, not a quit request: the idle guest
    # keeps running until the timeout.
    result = run(["--kernel", guest("vz_idle"), "--timeout-ms", "1500"], stdin=b"\x01x")
    assert result.returncode == TIMEOUT_STATUS, (result.returncode, result.stderr)
    passed("pipe input is never interpreted")


class Terminal:

    def __init__(self, arguments):
        self.master, self.slave = pty.openpty()
        self.before = termios.tcgetattr(self.slave)
        self.process = subprocess.Popen([BINARY, *arguments], stdin=self.slave,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.stderr = b""

    def expect(self, message, seconds=STARTUP_SECONDS):
        deadline = time.monotonic() + seconds
        while message not in self.stderr and time.monotonic() < deadline:
            ready, _, _ = select.select([self.process.stderr], [], [], 0.1)
            if ready:
                data = os.read(self.process.stderr.fileno(), 4096)
                assert data, (message, self.stderr, self.process.poll())
                self.stderr += data
        assert message in self.stderr, (message, self.stderr)

    def send(self, data):
        os.write(self.master, data)

    def retry(self, data, message, seconds=STARTUP_SECONDS):
        deadline = time.monotonic() + seconds
        while message not in self.stderr and time.monotonic() < deadline:
            self.send(data)
            ready, _, _ = select.select([self.process.stderr], [], [], 0.3)
            if ready:
                self.stderr += os.read(self.process.stderr.fileno(), 4096)
        assert message in self.stderr, (message, self.stderr)

    def finish(self):
        stdout, stderr = self.process.communicate(timeout=EXIT_SECONDS)
        self.stderr += stderr
        after = termios.tcgetattr(self.slave)
        # Darwin sets PENDIN while returning queued input to canonical processing.
        after[3] &= ~termios.PENDIN
        self.before[3] &= ~termios.PENDIN
        assert after == self.before, "terminal settings were not restored"
        return stdout

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        os.close(self.master)
        os.close(self.slave)


def terminal_controls():
    session = Terminal(["--kernel", guest("vz_idle")])
    try:
        session.expect(b"Skopjemu Apple Virtualization:")
        assert termios.tcgetattr(session.slave) != session.before, "the terminal was not made raw"
        # Requests during a VZ transition (starting, pausing, resuming) are
        # refused with an explanation, so retry each one until it is accepted.
        session.retry(b"\x01p", b"Paused")
        session.retry(b"\x01p", b"Running")
        session.retry(b"\x01r", b"Reset requested")
        session.send(b"\x01?")
        session.expect(b"Ctrl-A: x quit")
        session.send(b"\x01x")
        stdout = session.finish()
        assert session.process.returncode == 0 and not stdout, (session.process.returncode, session.stderr)
    finally:
        session.close()
    passed("TTY pause, resume, restart, help, quit and terminal restore")


def wait_for_state(client, state, seconds=STARTUP_SECONDS):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        status = client.request({"command": "status"})
        if status["state"] == state:
            return status
        time.sleep(0.1)
    raise AssertionError(f"state {state!r} not reached: {status}")


def monitor_controls():
    with tempfile.TemporaryDirectory() as parent:
        directory = Path(parent) / "control"
        process = subprocess.Popen([BINARY, "--kernel", guest("vz_idle"), "--monitor-dir", str(directory)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + STARTUP_SECONDS
            while not (directory / "control.sock").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            with Client(directory) as client:
                # Only the commands this machine implements are advertised.
                commands = set(client.commands)
                for name in ("status", "pause", "resume", "reset", "quit", "powerdown", "serial.write", "describe"):
                    assert name in commands, (name, commands)
                for name in ("screen.capture", "input.key", "memory.read", "fs.stats", "usb.attach", "capture"):
                    assert name not in commands, name
                status = wait_for_state(client, "running")
                assert status["machine"] == "apple-virt" and status["epoch"] == 1, status
                assert client.request({"command": "pause"})["completed"]
                assert client.request({"command": "status"})["state"] == "paused"
                assert client.request({"command": "resume"})["completed"]
                assert client.request({"command": "reset"})["completed"]
                assert wait_for_state(client, "running")["epoch"] == 2
                # The guest does not read its console; input is queued, not lost.
                assert client.request({"command": "serial.write", "data_base64": "aGVsbG8K"}) is not None
                try:
                    client.request({"command": "screen.capture", "path": str(Path(parent) / "x.ppm")})
                    raise AssertionError("screen.capture must be refused")
                except MonitorError:
                    pass
                client.request({"command": "quit"})
            stdout, stderr = process.communicate(timeout=EXIT_SECONDS)
            assert process.returncode == 0 and not stdout, (process.returncode, stderr)
            assert not directory.exists(), "the monitor directory must be removed on exit"
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    passed("monitor lifecycle, capability list and quit")


class Monitored:

    def __init__(self, directory, arguments, name="control"):
        self.directory = Path(directory) / name
        self.process = subprocess.Popen([BINARY, *arguments, "--monitor-dir", str(self.directory)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.monotonic() + STARTUP_SECONDS
        while not (self.directory / "control.sock").exists() and time.monotonic() < deadline:
            assert self.process.poll() is None, self.process.stderr.read()
            time.sleep(0.05)

    def client(self):
        return Client(self.directory)

    def running(self, client):
        try:
            return wait_for_state(client, "running")
        except (OSError, MonitorError, AssertionError) as error:
            if self.process.poll() is not None:
                raise AssertionError(f"launcher exited {self.process.returncode}: {self.process.stderr.read()!r}") from error
            raise

    def finish(self):
        stdout, stderr = self.process.communicate(timeout=EXIT_SECONDS)
        return self.process.returncode, stdout, stderr

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def suspend_and_resume():
    with tempfile.TemporaryDirectory() as directory:
        prefix = Path(directory) / "saved"
        launch = Monitored(directory, ["--kernel", guest("vz_idle")])
        try:
            with launch.client() as client:
                launch.running(client)
                assert client.request({"command": "suspend", "path": str(prefix)})["completed"]
            status, _, stderr = launch.finish()
            assert status == 0, stderr
        finally:
            launch.kill()
        save = prefix.with_suffix(".save")
        state = prefix.with_suffix(".vzstate")
        assert state.stat().st_size > 0 and oct(save.stat().st_mode & 0o777) == oct(0o600)
        # The 32-byte magic is followed by the state byte: 1 is ready.
        assert save.read_bytes()[32] == 1
        # Different options are refused before VZ sees the state.
        mismatch = run(["--kernel", guest("vz_idle"), "--cpus", "1", "--resume", str(prefix)])
        assert mismatch.returncode == 1 and b"same VM options" in mismatch.stderr, mismatch.stderr
        resumed = Monitored(directory, ["--kernel", guest("vz_idle"), "--resume", str(prefix)], name="control2")
        try:
            with resumed.client() as client:
                resumed.running(client)
                client.request({"command": "quit"})
            status, _, stderr = resumed.finish()
            assert status == 0, stderr
        finally:
            resumed.kill()
        assert save.read_bytes()[32] == 2, "a resumed save must be marked consumed"
        again = run(["--kernel", guest("vz_idle"), "--resume", str(prefix)])
        assert again.returncode == 1 and b"already resumed" in again.stderr, again.stderr
        # Unsupported state for suspend is refused while the guest keeps running.
        overlay = Path(directory) / "overlay.raw"
        overlay.write_bytes(bytes(1024 * 1024))
        launch = Monitored(directory, ["--kernel", guest("vz_idle"), "--disk", str(overlay), "--disk-ephemeral"], name="control3")
        try:
            with launch.client() as client:
                wait_for_state(client, "running")
                try:
                    client.request({"command": "suspend", "path": str(Path(directory) / "never")})
                    raise AssertionError("suspend with an ephemeral overlay must be refused")
                except MonitorError as error:
                    assert "ephemeral" in str(error), error
                assert client.request({"command": "status"})["state"] == "running"
                client.request({"command": "quit"})
            launch.finish()
        finally:
            launch.kill()
    passed("suspend, one-use resume, mismatch refusal and unsupported-state refusal")


def nbd_disk_and_network():
    with tempfile.TemporaryDirectory() as directory:
        image = Path(directory) / "disk.raw"
        image.write_bytes(bytes(4 * 1024 * 1024))
        launch = Monitored(directory, ["--kernel", guest("vz_idle"), "--disk", str(image), "--disk-writable",
                                       "--disk-transport", "nbd", "--net", "user"])
        try:
            with launch.client() as client:
                wait_for_state(client, "running")
                # VZ's NBD client connects when the machine starts, before any guest I/O.
                deadline = time.monotonic() + STARTUP_SECONDS
                while time.monotonic() < deadline:
                    disk = client.request({"command": "status"})["disks"][0]
                    if disk["connected"]:
                        break
                    time.sleep(0.1)
                assert disk["transport"] == "nbd" and disk["connected"] and disk["connections"] >= 1, disk
                network = client.request({"command": "net.status"})["network"]
                assert network["enabled"] and network["available"], network
                # Live forwarding: a host listener appears and disappears.
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
                client.request({"command": "net.forward.add", "rule": f"tcp:127.0.0.1:{port}-:22"})
                with socket.create_connection(("127.0.0.1", port), timeout=5):
                    pass
                client.request({"command": "net.forward.remove", "rule": f"tcp:127.0.0.1:{port}"})
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=2).close()
                    raise AssertionError("a removed forward must stop listening")
                except OSError:
                    pass
                client.request({"command": "quit"})
            status, _, stderr = launch.finish()
            assert status == 0, stderr
        finally:
            launch.kill()
        # The NBD export released its lock with the launcher; the native image
        # transport (VZ's own lock) can now open the same file writable.
        native = run(["--kernel", guest("vz_poweroff"), "--disk", str(image), "--disk-writable"])
        assert native.returncode == 0, native.stderr
        # Writable disks exclude each other across launchers and transports.
        holder = Monitored(directory, ["--kernel", guest("vz_idle"), "--disk", str(image), "--disk-writable"], name="holder")
        try:
            with holder.client() as client:
                wait_for_state(client, "running")
                for transport in ("nbd", "image"):
                    competing = run(["--kernel", guest("vz_poweroff"), "--disk", str(image), "--disk-writable",
                                     "--disk-transport", transport])
                    assert competing.returncode == 1 and b"in use" in competing.stderr, (transport, competing.stderr)
                client.request({"command": "quit"})
            holder.finish()
        finally:
            holder.kill()
    passed("NBD disk connection, user network status and live forwarding")


def main():
    if not host_supported():
        print("this host cannot run Virtualization.framework virtual machines; skipping")
        return SKIP
    usage_errors()
    subcommands()
    guest_power_off()
    missing_kernel()
    timeout()
    shutdown_signals()
    pipe_input_is_transparent()
    terminal_controls()
    monitor_controls()
    suspend_and_resume()
    nbd_disk_and_network()
    return 0


if __name__ == "__main__":
    sys.exit(main())
