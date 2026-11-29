import re
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_gpu import read_ppm
from test_input import ABSOLUTE, BUTTON, PAUSE
from test_linux_rootfs import ssh_command

# Four-u32 stdin records in tests/machines/virt/desktop_bench.yugo. InputGuest owns IDs 0..6.
CAPTURE, RESIZE, PROFILE_START, PROFILE_READ, CHECKPOINT, STATUS = range(11, 17)
X_ENV = "DISPLAY=:0 XAUTHORITY=/root/.Xauthority "
ACTION_TIMEOUT_SECONDS = 30  # allow guest modesetting and slower Debug execution
ABSOLUTE_MAX = 32767  # portable input's display-independent 15-bit coordinate range


def parse_status(log):
    begin, end = b"DESKTOP_STATUS_BEGIN", b"DESKTOP_STATUS_END"
    assert log.count(begin) == 1 and log.count(end) == 1, "incomplete/duplicate desktop status"
    fields = re.findall(rb"(\w+)=0x([0-9a-f]+)", log.split(begin, 1)[1].split(end, 1)[0])
    result = {}
    for name, value in fields:
        name = name.decode()
        assert name not in result, f"duplicate desktop status field: {name}"
        result[name] = int(value, 16)
    required = {"paused", "running", "epoch", "ticks", "dropped", "source_revision",
                "presented_revision", "buffers_enabled", "buffers_pending"}
    assert required <= result.keys(), "missing desktop status fields"
    assert result["paused"] in (0, 1) and result["running"] in (0, 1)
    assert result["paused"] + result["running"] <= 1, "inconsistent worker state"
    return result


class DesktopControl:
    def __init__(self, guest, port, identity, known_hosts, capture):
        self.guest, self.port = guest, port
        self.identity, self.known_hosts, self.capture_path = identity, known_hosts, capture

    def ssh(self, command, **kwargs):
        self.guest.pump(0)
        return ssh_command(self.port, self.identity, self.known_hosts, command, **kwargs)

    def wait_text(self, command, marker):
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        while True:
            output = self.ssh(command).stdout
            if marker in output:
                return output
            assert time.monotonic() < deadline, (command, marker, output)
            self.guest.pump(0.05)

    def drain_for(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.guest.pump(max(0, min(0.05, deadline - time.monotonic())))
            assert self.guest.process.poll() is None, "desktop process exited during workload"

    def capture(self):
        start = len(self.guest.stderr)
        self.guest.operation(CAPTURE)
        self.guest.expect(b"INPUT_CAPTURED", diagnostic=True, start=start)
        image = read_ppm(self.capture_path)
        self.capture_path.unlink()  # retain the screenshot API's no-overwrite contract
        return image

    def begin_profile(self):
        start = len(self.guest.stderr)
        self.guest.operation(PROFILE_START)
        self.guest.expect(b"PROFILE_STARTED", diagnostic=True, start=start)

    def profile_log(self):
        start = len(self.guest.stderr)
        self.guest.operation(PROFILE_READ)
        self.guest.expect(b"PROFILE_END", diagnostic=True, start=start)
        return self.guest.stderr[start:]

    def checkpoint(self):
        start = len(self.guest.stderr)
        self.guest.operation(CHECKPOINT)
        self.guest.expect(b"DISPLAY_CHECKPOINT", diagnostic=True, start=start)

    def status(self):
        start = len(self.guest.stderr)
        self.guest.operation(STATUS)
        self.guest.expect(b"DESKTOP_STATUS_END", diagnostic=True, start=start)
        return parse_status(self.guest.stderr[start:])

    def pause(self, enabled):
        start = len(self.guest.stderr)
        self.guest.operation(PAUSE, int(enabled))
        marker = b"INPUT_PAUSE_REQUESTED" if enabled else b"INPUT_RESUME_REQUESTED"
        self.guest.expect(marker, diagnostic=True, start=start)
        # The command receipt acknowledges control state, not worker quiescence.
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        while True:
            state = self.status()
            if state["paused" if enabled else "running"]:
                return state
            assert time.monotonic() < deadline, "worker did not reach requested pause state"
            self.guest.pump(0.01)

    def request_size(self, width, height):
        start = len(self.guest.stderr)
        self.guest.operation(RESIZE, width, height)
        self.guest.expect(b"DISPLAY_SIZE_ACCEPTED", diagnostic=True, start=start)

    def wait_mode(self, width, height):
        self.wait_text(X_ENV + "xrandr --query", f"current {width} x {height},".encode())
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        while self.capture()[:2] != (width, height):
            assert time.monotonic() < deadline, "new mode never reached scanout"
            self.guest.pump(0.05)

    def serial_roundtrip(self, token):
        assert re.fullmatch(r"[A-Za-z0-9_]+", token), "unsafe serial marker"
        start = len(self.guest.stdout)
        began = time.monotonic_ns()
        # Echo contains the format and token separately, so only guest execution
        # can produce this complete acknowledgment. Units include host pipe reads.
        self.guest.send(f"printf '\\nSK_SERIAL_%s\\n' '{token}'\n".encode())
        self.guest.expect(f"SK_SERIAL_{token}\r\n".encode(), start=start)
        return time.monotonic_ns() - began

    def point(self, x, y, width, height):
        self.guest.operation(ABSOLUTE, x * ABSOLUTE_MAX // (width - 1), y * ABSOLUTE_MAX // (height - 1))

    def focus(self, width, height, *, window_file="/tmp/scroll-window"):
        # Callers supply fixed fixture paths, never untrusted guest strings.
        assert re.fullmatch(r"/tmp/[a-z-]+", window_file)
        observer = self.ssh(X_ENV + f"xev -id $(cat {window_file}) -event focus -event mouse "
                            "> /tmp/desktop-focus.log 2>&1 < /dev/null & echo $!").stdout.strip()
        assert observer.isdigit(), observer
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        while True:
            # These fixture terminals start at +50+50. The bottom-right corner
            # can remain inside a clipped terminal after shrinking the guest.
            self.point(5, 5, width, height)
            self.guest.pump(0.05)
            self.point(200, 200, width, height)
            self.guest.pump(0.1)
            events = self.ssh("cat /tmp/desktop-focus.log").stdout
            # twm can retain focus over the root window; re-entry then reports
            # focus YES without a new FocusIn event.
            focused = any(event.startswith(b"EnterNotify event") and b"focus YES" in event
                          for event in events.split(b"\n\n"))
            if b"FocusIn event" in events or focused:
                break
            assert time.monotonic() < deadline, ("xterm never gained focus", events[-4000:])
        self.guest.operation(BUTTON, 0, 1)
        self.guest.operation(BUTTON, 0, 0)
        self.ssh("kill " + observer.decode())
