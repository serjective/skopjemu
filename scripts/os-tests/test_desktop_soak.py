#!/usr/bin/env python3
"""Sustain a real desktop in one production-presenter process across clean reboots.

This is an opt-in stability test, not an FPS benchmark or a proof of leak freedom.
The source disk is copied. Memory is sampled externally and at matching idle
checkpoints after a warmup cycle visits every mode and lifecycle operation.
"""
import argparse
import json
import math
import platform
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_rootfs import KERNEL_APPEND, file_hash
import desktop_control
from desktop_control import DesktopControl, X_ENV, ACTION_TIMEOUT_SECONDS
from test_forwarding import available_port, released
from test_input import InputGuest, KEY, KEY_A, KEY_B, LEFT_SHIFT, ENTER
from test_linux import ROOT
from test_linux_rootfs import boot_identity, READ_ONLY

MIB = 1024 * 1024
PS_RSS_UNIT_BYTES = 1024  # Darwin ps(1): rss is resident-set size in 1024-byte units
DEFAULT_CYCLES = 12
DEFAULT_ACTIVE_SECONDS = 30  # active scrolling per measured cycle, excluding transitions
WARMUP_ACTIVE_SECONDS = 2  # visit every operation once before measuring idle growth
DEFAULT_REBOOT_EVERY = 3
DEFAULT_RSS_GROWTH_MIB = 64  # diagnostic tolerance after warmup, not an architectural limit
PROBE_INTERVAL_SECONDS = 2  # sample input/serial/RSS throughout each active phase
IDLE_SETTLE_SECONDS = 2  # matching post-xterm state; lets asynchronous cleanup run
PAUSE_OBSERVE_SECONDS = 0.25  # observe frozen ticks/pixels beyond ordinary frontend waits
BOOT_READY_SECONDS = 45
CYCLE_OVERHEAD_ALLOWANCE_SECONDS = 120  # bounded SSH/modeset/reboot failure allowance
BURST_LINES = 8
BURST_DELAY_SECONDS = 0.02
HEARTBEAT_LINES = 64  # UART progress every eight bursts, independent of the host display
IDLE_SIZE = (1024, 768)
SMALL_SIZE = (800, 600)
COALESCED_SIZE = (1232, 713)  # deliberately non-tile-aligned preference overwritten while paused
LARGE_SIZE = (1920, 1080)
MARKER_RGB = bytes((186, 35, 69))  # XTerm color1 selected with ANSI SGR 41
DESKTOP_READY = b"SKOPJEMU_DESKTOP_READY"
X11_SHIFT_MASK = 1 << 0  # X11/X.h ShiftMask in core pointer-event modifier state


def observed_shift(events):
    for event in events.split(b"\n\n"):
        if event.startswith(b"MotionNotify event"):
            state = re.search(rb"state 0x([0-9a-f]+),", event)
            if state and int(state[1], 16) & X11_SHIFT_MASK:
                return True
    return False


def memory_summary(checkpoints, limit_bytes):
    assert len(checkpoints) >= 2 and limit_bytes >= 0
    baseline = checkpoints[0]["rss_bytes"]  # cycle zero is a full, shorter warmup
    values = [point["rss_bytes"] for point in checkpoints]
    assert all(value > 0 for value in values), "invalid resident-set sample"
    growth = max(0, max(values[1:]) - baseline)
    # Ordinary least squares is descriptive only; a finite run cannot establish
    # the absence of a leak. The explicit envelope is the sole memory pass gate.
    center = (len(values) - 1) / 2
    slope = sum((i - center) * value for i, value in enumerate(values)) / sum(
        (i - center) ** 2 for i in range(len(values)))
    return dict(baseline_bytes=baseline, final_bytes=values[-1], max_growth_bytes=growth,
                slope_bytes_per_cycle=slope, limit_bytes=limit_bytes, within_limit=growth <= limit_bytes)


def workload_script():
    # Parent reads actual physical-key events from the PTY while a child prints.
    # Unexpected lines (including uppercase from stuck Shift) fail the host probe.
    # ESC is octal 033; SGR 41/0 and EL color/fill/reset the final marker row.
    return f"""#!/bin/sh
stty -echo
echo "$WINDOWID" > /tmp/soak-window
touch /tmp/soak-ready
while [ ! -e /tmp/soak-go ]; do sleep {BURST_DELAY_SECONDS}; done
(
    line=0
    printf '\\nSK_SOAK_START_%s\\n' "$1" > /dev/ttyAMA0
    while [ ! -e /tmp/soak-stop ]; do
        printf 'soak %08d | abcdefghijklmnopqrstuvwxyz 0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ\\n' "$line"
        line=$((line + 1))
        if [ $((line % {BURST_LINES})) -eq 0 ]; then sleep {BURST_DELAY_SECONDS}; fi
        if [ $((line % {HEARTBEAT_LINES})) -eq 0 ]; then
            printf '\\nSK_SOAK_TICK_%s_%s\\n' "$1" "$line" > /dev/ttyAMA0
        fi
    done
    printf '\\033[41mSOAK_COMPLETE\\033[K\\033[0m\\n'
    printf '\\nSK_SOAK_DONE_%s\\n' "$1" > /dev/ttyAMA0
) < /dev/null &
ack=0
while IFS= read -r typed; do
    if [ "$typed" = ab ]; then
        ack=$((ack + 1))
        printf '\\nSK_SOAK_KEY_%s_%s\\n' "$1" "$ack" > /dev/ttyAMA0
    else
        printf '\\nSK_SOAK_BAD_%s_%s\\n' "$1" "$typed" > /dev/ttyAMA0
    fi
done
"""


class Workload:
    def __init__(self, control, report, output):
        self.control, self.guest = control, control.guest
        self.report, self.output = report, output
        self.size = IDLE_SIZE
        self.token, self.terminal, self.ack = "", None, 0
        self.started = time.monotonic()
        self.phase = "boot"

    def save(self):
        (self.output / "results.json").write_text(json.dumps(self.report, indent=2) + "\n")

    def state(self):
        state = self.control.status()
        assert state["dropped"] == 0, "guest serial output was dropped"
        assert state["buffers_enabled"] == 0 and state["buffers_pending"] == 0, "use the production tile presenter"
        assert b"SK_SOAK_BAD_" not in self.guest.stdout, "unexpected typed line or stuck modifier"
        return state

    def rss(self, label):
        assert self.guest.process.poll() is None, "cannot sample an exited VM"
        result = subprocess.run(["/bin/ps", "-o", "rss=", "-p", str(self.guest.process.pid)],
                                capture_output=True, check=True, timeout=5)
        value = result.stdout.strip()
        assert value.isdigit() and int(value) > 0, ("invalid ps rss", result.stdout)
        sample = dict(label=label, elapsed_seconds=time.monotonic() - self.started,
                      rss_bytes=int(value) * PS_RSS_UNIT_BYTES)
        self.report["rss_samples"].append(sample)
        return sample["rss_bytes"]

    def resize(self, size):
        self.phase = f"resize {size}"
        self.control.request_size(*size)
        self.control.wait_mode(*size)
        self.control.checkpoint()
        self.size = size
        self.report["verified_modes"] += 1

    def open_terminal(self, token):
        self.token, self.ack = token, 0
        self.control.ssh("rm -f /tmp/soak-ready /tmp/soak-go /tmp/soak-stop /tmp/soak-window")
        # Fixed 9x15 font, 100x35 cells, top-left +50+50. It is intentionally
        # clipped at 800x600, and fully visible in the 1024 idle/final-marker mode.
        terminal = self.control.ssh(X_ENV + "xterm -geometry 100x35+50+50 -fn 9x15 "
            "-bg '#101820' -fg '#e8eef2' -xrm 'XTerm*color1: #ba2345' "
            "-xrm 'XTerm*cursorBlink: false' -T Desktop-soak "
            f"-e /bin/sh /tmp/soak-workload.sh {token} > /tmp/soak-xterm.log 2>&1 < /dev/null & echo $!").stdout.strip()
        assert terminal.isdigit(), terminal
        self.terminal = terminal.decode()
        self.control.wait_text("test -e /tmp/soak-ready && echo ready || true", b"ready")
        self.control.focus(*self.size, window_file="/tmp/soak-window")
        start = len(self.guest.stdout)
        self.control.ssh("touch /tmp/soak-go")
        self.guest.expect(f"SK_SOAK_START_{token}\r\n".encode(), start=start)

    def probe(self, label):
        self.phase = label
        start = len(self.guest.stdout)
        began = time.monotonic_ns()
        for key in (KEY_A, KEY_B, ENTER):
            self.guest.press(key)
        self.ack += 1
        marker = f"SK_SOAK_KEY_{self.token}_{self.ack}\r\n".encode()
        self.guest.expect(marker, start=start)
        key_ns = time.monotonic_ns() - began
        serial_ns = self.control.serial_roundtrip(f"{self.token}_{self.ack}")
        state = self.state()
        assert state["running"], "worker stopped during input probe"
        self.report["probes"].append(dict(label=label, key_ns=key_ns, serial_ns=serial_ns,
                                          epoch=state["epoch"]))
        self.rss(label)

    def active(self, seconds, label):
        self.phase = label
        start = len(self.guest.stdout)
        revision = self.state()["source_revision"]
        deadline = time.monotonic() + seconds
        while True:
            self.probe(label)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.control.drain_for(min(PROBE_INTERVAL_SECONDS, remaining))
        assert self.state()["source_revision"] > revision, "scanout stopped publishing while scrolling"
        assert f"SK_SOAK_TICK_{self.token}_".encode() in self.guest.stdout[start:], "scroll writer stopped"

    def hold_shift(self):
        # Xterm consumes key events in a child window; a parent-window observer
        # cannot see them. Core pointer events independently carry Xorg's current
        # modifier state, proving Shift was processed before pause/reset.
        observer = self.control.ssh(X_ENV + "xev -id $(cat /tmp/soak-window) -event mouse "
            "> /tmp/soak-keys.log 2>&1 < /dev/null & echo $!").stdout.strip()
        assert observer.isdigit(), observer
        self.guest.operation(KEY, LEFT_SHIFT, 1)
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        while True:
            self.control.point(210, 210, *self.size)
            self.control.drain_for(0.05)
            self.control.point(200, 200, *self.size)
            self.control.drain_for(0.05)
            events = self.control.ssh("cat /tmp/soak-keys.log").stdout
            if observed_shift(events):
                break
            assert time.monotonic() < deadline, ("Xorg never observed held Shift", events[-4000:])
        self.control.ssh("kill " + observer.decode())

    def pause_resize(self):
        self.phase = "pause with held Shift and coalesced monitor requests"
        self.hold_shift()
        paused = self.control.pause(True)
        frozen = self.control.capture()
        self.control.request_size(*COALESCED_SIZE)
        self.control.request_size(*LARGE_SIZE)
        self.control.drain_for(PAUSE_OBSERVE_SECONDS)
        after = self.state()
        assert after["paused"] and after["ticks"] == paused["ticks"], "guest clock advanced while paused"
        assert self.control.capture() == frozen, "scanout changed while paused"
        self.control.pause(False)
        self.control.wait_mode(*LARGE_SIZE)
        self.control.checkpoint()
        self.size = LARGE_SIZE
        self.report["verified_modes"] += 1
        self.control.focus(*self.size, window_file="/tmp/soak-window")
        self.probe("after pause with no Shift key-up")

    def finish_writer(self):
        self.phase = "final scrolling pixels"
        start = len(self.guest.stdout)
        self.control.ssh("touch /tmp/soak-stop")
        self.guest.expect(f"SK_SOAK_DONE_{self.token}\r\n".encode(), start=start)
        deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
        while True:
            width, height, pixels = self.control.capture()
            assert (width, height) == IDLE_SIZE
            colored = sum(pixels[i:i + 3] == MARKER_RGB for i in range(0, len(pixels), 3))
            # A substantial part of the 900px-wide marker row, independent of
            # glyph shapes and cursor placement, must be visible in guest pixels.
            if colored > 4000:
                break
            assert time.monotonic() < deadline, "final scrolling marker never reached scanout"
            self.control.drain_for(0.05)
        self.control.checkpoint()

    def close_terminal(self):
        self.control.ssh("kill " + self.terminal)
        self.terminal = None

    def idle_checkpoint(self, cycle):
        self.phase = "matching idle memory checkpoint"
        assert self.size == IDLE_SIZE and self.terminal is None
        self.control.point(5, 5, *self.size)
        self.control.drain_for(IDLE_SETTLE_SECONDS)
        self.control.checkpoint()
        self.control.serial_roundtrip(f"idle_{cycle}")
        state = self.state()
        sample = dict(cycle=cycle, epoch=state["epoch"], rss_bytes=self.rss(f"idle_{cycle}"))
        self.report["checkpoints"].append(sample)
        return sample

    def reboot(self, cycle, host_key):
        self.phase = "clean guest reboot with held Shift"
        self.hold_shift()
        epoch = self.state()["epoch"]
        self.control.ssh(f"printf '%s\\n' '{cycle}' > /root/soak-cycle; sync")
        start = len(self.guest.stdout)
        began = time.monotonic()
        self.guest.send(b"reboot\n")
        self.guest.expect(READ_ONLY, start=start, timeout=20)
        assert boot_identity(self.guest, start) == host_key, "SSH host key changed across reboot"
        self.guest.expect(DESKTOP_READY, start=start, timeout=BOOT_READY_SECONDS)
        self.control.wait_mode(*IDLE_SIZE)  # persistent host preference must survive reset
        # /tmp is tmpfs in this fixture; every epoch needs a fresh test script.
        self.control.ssh("cat > /tmp/soak-workload.sh", data=workload_script().encode())
        assert self.control.ssh("cat /root/soak-cycle").stdout.strip() == str(cycle).encode()
        assert self.state()["epoch"] == epoch + 1, "clean reboot did not start exactly one new epoch"
        self.terminal = None  # old X clients died with the old guest epoch
        self.open_terminal(f"reboot{cycle}")
        self.probe("after clean reboot with no Shift key-up")
        self.finish_writer()
        self.close_terminal()
        self.report["reboots"].append(dict(cycle=cycle, epoch=epoch + 1,
                                          elapsed_seconds=time.monotonic() - began))

    def cycle(self, number, seconds, reboot_every, host_key):
        self.open_terminal(f"cycle{number}")
        self.resize(SMALL_SIZE)
        self.control.focus(*self.size, window_file="/tmp/soak-window")
        self.active(seconds / 3, "small mode scrolling")
        self.pause_resize()
        self.active(seconds / 3, "large mode scrolling")
        self.resize(IDLE_SIZE)
        self.control.focus(*self.size, window_file="/tmp/soak-window")
        self.active(seconds / 3, "idle-size scrolling")
        self.finish_writer()
        if number % reboot_every == 0:
            self.reboot(number, host_key)
        else:
            self.close_terminal()
        sample = self.idle_checkpoint(number)
        self.report["completed_cycles"] = number
        self.save()
        print(f"Cycle {number}: epoch {sample['epoch']}, idle RSS {sample['rss_bytes'] / MIB:.1f} MiB", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "kernel", "rootfs", "identity", "e2fsck", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--cycles", type=int, default=DEFAULT_CYCLES)
    parser.add_argument("--active-seconds", type=float, default=DEFAULT_ACTIVE_SECONDS)
    parser.add_argument("--reboot-every", type=int, default=DEFAULT_REBOOT_EVERY)
    parser.add_argument("--max-rss-growth-mib", type=float, default=DEFAULT_RSS_GROWTH_MIB)
    args = parser.parse_args()
    if args.output.exists() or not 1 <= args.cycles <= 100 or not 1 <= args.reboot_every <= args.cycles:
        parser.error("output must be new, cycles 1..100 and reboot-every 1..cycles")
    if not math.isfinite(args.active_seconds) or not 2 <= args.active_seconds <= 300:
        parser.error("active-seconds must be 2..300")
    if not math.isfinite(args.max_rss_growth_mib) or args.max_rss_growth_mib < 0:
        parser.error("max-rss-growth-mib must be finite and nonnegative")
    args.output.mkdir(parents=True)
    hashes = {name: file_hash(getattr(args, name)) for name in ("binary", "kernel", "rootfs")}
    harness_paths = [Path(__file__), Path(desktop_control.__file__)]
    harness_hashes = {path.name: file_hash(path) for path in harness_paths}
    report = dict(status="running", host=platform.platform(), sha256=hashes,
                  harness_sha256=harness_hashes, max_rss_growth_mib=args.max_rss_growth_mib,
                  cycles=args.cycles, active_seconds=args.active_seconds, reboot_every=args.reboot_every,
                  completed_cycles=0, verified_modes=0, probes=[], rss_samples=[], checkpoints=[], reboots=[])
    overall_start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="desktop-soak-", dir=ROOT / "build") as temporary:
        work = Path(temporary)
        disk, known_hosts = work / "root.raw", work / "known_hosts"
        shutil.copyfile(args.rootfs, disk)
        port = available_port()
        timeout_ms = int(((args.cycles + 1) * (args.active_seconds + CYCLE_OVERHEAD_ALLOWANCE_SECONDS)
                          + BOOT_READY_SECONDS) * 1000)
        guest = InputGuest([str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
            "--ram-mib", "512", "--disk", str(disk), "--disk-writable", "--net", "user",
            "--hostfwd", f"tcp::{port}-:22", "--rng", "host", "--display", "cocoa",
            "--screenshot", str(work / "capture.ppm"), "--append", KERNEL_APPEND, "--timeout-ms", str(timeout_ms)])
        control = DesktopControl(guest, port, args.identity.resolve(), known_hosts, work / "capture.ppm")
        run = Workload(control, report, args.output)
        run.save()
        try:
            host_key = boot_identity(guest)
            known_hosts.write_bytes(f"[127.0.0.1]:{port} ".encode() + host_key + b"\n")
            guest.expect(DESKTOP_READY, timeout=BOOT_READY_SECONDS)
            control.ssh("cat > /tmp/soak-workload.sh", data=workload_script().encode())
            # Warm the largest mode and one complete VM/Xorg teardown/reboot
            # before setting a matching-phase resident-memory baseline.
            run.cycle(0, WARMUP_ACTIVE_SECONDS, args.reboot_every, host_key)
            for cycle in range(1, args.cycles + 1):
                run.cycle(cycle, args.active_seconds, args.reboot_every, host_key)
                report["memory"] = memory_summary(report["checkpoints"], int(args.max_rss_growth_mib * MIB))
                assert report["memory"]["within_limit"], "idle RSS exceeded the configured post-warmup envelope"
            run.phase = "clean shutdown and filesystem check"
            start = len(guest.stdout)
            guest.send(b"poweroff\n")
            guest.expect(READ_ONLY, start=start, timeout=20)
            guest.finish()
            assert b"EXT4-fs error" not in guest.stdout and b"INPUT_OVERFLOW" not in guest.stderr
            released(port)
            fsck = subprocess.run([str(args.e2fsck.resolve()), "-f", "-n", str(disk)],
                                  capture_output=True, timeout=30)
            (args.output / "fsck.log").write_bytes(fsck.stdout + fsck.stderr)
            fsck.check_returncode()
            assert all(file_hash(getattr(args, name)) == digest for name, digest in hashes.items()), "input changed"
            assert all(file_hash(path) == harness_hashes[path.name] for path in harness_paths), "harness changed during soak"
            report["status"] = "passed"
        except BaseException as error:
            report.update(status="failed", phase=run.phase, error=f"{type(error).__name__}: {error}")
            try:
                width, height, pixels = control.capture()
                (args.output / "failure.ppm").write_bytes(f"P6\n{width} {height}\n255\n".encode() + pixels)
            except Exception:
                pass  # retain the original failure if the VM or frontend has exited
            raise
        finally:
            guest.close()
            deadline = time.monotonic() + 2  # bounded drain of closed diagnostic pipes
            while guest.streams and time.monotonic() < deadline:
                guest.pump(0.05)
            (args.output / "serial.log").write_bytes(guest.stdout)
            (args.output / "stderr.log").write_bytes(guest.stderr)
            if report["status"] != "passed":
                shutil.copyfile(disk, args.output / "failed-root.raw")
            report["elapsed_seconds"] = time.monotonic() - overall_start
            run.save()
    print(f"Desktop soak passed: {args.cycles} cycles, {len(report['reboots'])} clean reboots, "
          f"idle RSS growth {report['memory']['max_growth_bytes'] / MIB:.1f} MiB", flush=True)


if __name__ == "__main__":
    main()
