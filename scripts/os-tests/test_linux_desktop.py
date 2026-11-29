#!/usr/bin/env python3
"""Exercise real Xorg/xterm through virtio input and published GPU pixels.

The supplied disk is copied; only the disposable copy receives test files. SSH
uses the host key learned on our owned serial connection, as in rootfs acceptance.
"""
import argparse
import json
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_rootfs import KERNEL_APPEND, file_hash
from test_forwarding import available_port, released
from test_gpu import read_ppm
from test_input import InputGuest, KEY_A, KEY_B, ENTER, ABSOLUTE, BUTTON, SCROLL, KEY, RELEASE, PAUSE, RELATIVE
from test_linux import ROOT
from test_linux_rootfs import boot_identity, ssh_command, READ_ONLY

RESIZE = 12  # Test-harness operation; preferred monitor size through Session.
CAPTURE = 11  # Test-harness operation; saves the immutable display mailbox frame.
WIDTH, HEIGHT = 1024, 768
ABSOLUTE_MAX = 32767  # Independent expected virtio absolute-axis maximum.
DESKTOP_READY = b"SKOPJEMU_DESKTOP_READY"
ACTION_TIMEOUT_SECONDS = 15
SESSION_TIMEOUT_MS = 150000
X_ENV = "DISPLAY=:0 XAUTHORITY=/root/.Xauthority "


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "kernel", "rootfs", "identity"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--e2fsck", type=Path)
    parser.add_argument("--pointer", choices=("absolute", "relative"), default="absolute")
    args = parser.parse_args()
    width, height = WIDTH, HEIGHT
    resized_modes = [(1280, 800), (800, 600), (1232, 713),
                     (2560, 1440), (2880, 1800), (1280, 800)]
    source_hash = file_hash(args.rootfs)
    mode = args.binary.parent.name + ("-relative" if args.pointer == "relative" else "")
    with tempfile.TemporaryDirectory(prefix="linux-desktop-", dir=ROOT / "build") as temporary:
        work = Path(temporary)
        disk, known_hosts, capture = work / "root.raw", work / "known_hosts", work / "capture.ppm"
        shutil.copyfile(args.rootfs, disk)
        port = available_port()
        guest = InputGuest([str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
                            "--ram-mib", "512", "--disk", str(disk), "--disk-writable",
                            "--net", "user", "--hostfwd", f"tcp::{port}-:22", "--rng", "host",
                            "--display", "headless", "--pointer", args.pointer, "--screenshot", str(capture),
                            "--append", KERNEL_APPEND, "--timeout-ms", str(SESSION_TIMEOUT_MS)])

        def ssh(command, **kwargs):
            guest.pump(0)
            return ssh_command(port, args.identity.resolve(), known_hosts, command, **kwargs)

        def wait_text(command, expected):
            deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
            while True:
                result = ssh(command).stdout
                if expected in result:
                    return result
                if time.monotonic() > deadline:
                    raise AssertionError((command, expected, result))
                guest.pump(0.05)

        def point(x, y):
            if args.pointer == "relative":
                # The test-only Xorg configuration below disables acceleration.
                # Reach the upper-left edge using displacement larger than the
                # 3072-pixel profile, then move by known counts. Xev/pixels
                # independently check the resulting position; the emulator never
                # converts to absolute.
                beyond_profile_edge = -4096
                guest.operation(RELATIVE, beyond_profile_edge, beyond_profile_edge)
                guest.operation(RELATIVE, x, y)
            else:
                guest.operation(ABSOLUTE, round(x * ABSOLUTE_MAX / (width - 1)),
                                round(y * ABSOLUTE_MAX / (height - 1)))

        def click():
            guest.operation(BUTTON, 0, 1)
            guest.operation(BUTTON, 0, 0)

        def capture_frame():
            start = len(guest.stderr)
            guest.operation(CAPTURE)
            guest.expect(b"INPUT_CAPTURED", diagnostic=True, start=start)
            result = read_ppm(capture)
            capture.unlink()  # The next request still exercises no-overwrite save().
            return result

        def picture():
            result = capture_frame()
            assert result[:2] == (width, height), result[:2]
            return result[2]

        def wait_pixels(test):
            deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
            while True:
                pixels = picture()
                if test(pixels):
                    return pixels
                if time.monotonic() > deadline:
                    raise AssertionError("expected Xorg pixels did not reach the display mailbox")
                guest.pump(0.05)

        def pixel(pixels, x, y):
            offset = (y * width + x) * 3
            return pixels[offset:offset + 3]

        def request_size(w, h, accepted=True):
            start = len(guest.stderr)
            guest.operation(RESIZE, w, h)
            message = b"DISPLAY_SIZE_ACCEPTED" if accepted else b"DISPLAY_SIZE_REJECTED"
            guest.expect(message, diagnostic=True, start=start)

        def check_monitor(w, h):
            edid = ssh("cat /sys/class/drm/card0-Virtual-1/edid").stdout
            assert len(edid) == 128 and sum(edid) % 256 == 0, edid.hex()
            assert edid[:8] == bytes.fromhex("00ffffffffffff00")
            assert (edid[56] | ((edid[58] & 0xf0) << 4),
                    edid[59] | ((edid[61] & 0xf0) << 4)) == (w, h)

        def wait_mode(w, h):
            nonlocal width, height
            deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
            while True:
                randr = ssh(X_ENV + "xrandr --query").stdout
                frame = capture_frame()
                if f"current {w} x {h},".encode() in randr and frame[:2] == (w, h):
                    width, height = w, h
                    check_monitor(w, h)
                    return
                if time.monotonic() > deadline:
                    raise AssertionError(("mode did not apply", (w, h), frame[:2], randr))
                guest.pump(0.1)

        def check_resized_pointer():
            # Root events expose independent X coordinates after each mode switch.
            ssh("killall xev 2>/dev/null || true")
            ssh(X_ENV + "xev -root -event mouse > /tmp/resize-xev.log 2>&1 < /dev/null &")
            x, y = width - 20, height - 20
            # Root mode has no startup window banner. Retry motion until this
            # independent client has selected events; process creation alone
            # does not mean X has installed its subscription yet.
            deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
            retry_offset = 0
            while True:
                # One different endpoint per retry survives absolute-motion
                # coalescing. Sending two moves back-to-back ending at x every
                # time can produce no X event after a late subscription.
                point(x - retry_offset, y)
                retry_offset = 1 - retry_offset
                guest.pump(0.1)
                events = ssh("cat /tmp/resize-xev.log").stdout
                if b"MotionNotify event" in events:
                    break
                if time.monotonic() > deadline:
                    raise AssertionError(("no resized pointer events", (width, height), events))
            coordinates = re.findall(rb"root:\((\d+),(\d+)\)", events)
            assert any(abs(int(px) - x) <= 2 and abs(int(py) - y) <= 2
                       for px, py in coordinates), events
            point(x, y)
            # Cursor commands clip at the new surface edge; moving away restores
            # its pixels. This also catches old-stride composition after modeset.
            wait_pixels(lambda p: any(pixel(p, px, py) != background
                        for py in range(y, height) for px in range(x, width)))
            point(5, 5)
            wait_pixels(lambda p: all(pixel(p, px, py) == background
                        for py in range(y, height) for px in range(x, width)))

        def typed_command(wait_for_focus=False):
            if wait_for_focus:
                ssh("killall xev 2>/dev/null || true")
                ssh(X_ENV + "xev -id $(cat /root/desktop-window) -event focus -event mouse "
                    "> /tmp/terminal-focus.log 2>&1 < /dev/null &")
                deadline = time.monotonic() + ACTION_TIMEOUT_SECONDS
                while True:
                    point(width - 5, height - 5)
                    guest.pump(0.05)
                    point(200, 200)
                    guest.pump(0.1)
                    events = ssh("cat /tmp/terminal-focus.log").stdout
                    # twm may retain xterm focus while the pointer is over the
                    # root window. In that case re-entry reports focus YES but
                    # does not generate a new FocusIn. Wait for either observed
                    # state, rather than requiring a transition that needn't occur.
                    entered_focused = any(event.startswith(b"EnterNotify event") and
                                          b"focus YES" in event
                                          for event in events.split(b"\n\n"))
                    if b"FocusIn event" in events or entered_focused:
                        break
                    if time.monotonic() > deadline:
                        raise AssertionError(("xterm did not gain focus after modeset", events))
            point(200, 200)
            click()
            guest.press(KEY_A)
            guest.press(KEY_B)
            guest.press(ENTER)

        try:
            host_key = boot_identity(guest)
            known_hosts.write_bytes(f"[127.0.0.1]:{port} ".encode() + host_key + b"\n")
            guest.expect(DESKTOP_READY, timeout=45)
            if args.pointer == "relative":
                # Disable acceleration on this disposable guest so one motion count produces one pixel.
                config = ssh("cat /etc/X11/skopjemu.conf").stdout
                anchor = b'    Identifier "Guest pointer"\n'
                assert config.count(anchor) == 1, config
                config = config.replace(anchor, anchor + b'    Option "AccelerationScheme" "none"\n')
                ssh("cat > /etc/X11/skopjemu.conf", data=config)
                start = len(guest.stdout)
                guest.send(b"reboot\n")
                guest.expect(READ_ONLY, start=start, timeout=20)
                assert boot_identity(guest, start) == host_key
                guest.expect(DESKTOP_READY, start=start, timeout=45)
            print("Desktop booted; checking Xorg, SSH and physical typing", flush=True)
            log = ssh("cat /var/log/Xorg.0.log").stdout
            assert b"glamor disabled" in log and b"enabled YES" in log, log[-2500:]
            assert b"Guest keyboard" in log and b"Guest pointer" in log
            assert b"1024x768 pixels" in ssh(X_ENV + "xdpyinfo").stdout
            assert b":6000" not in ssh("/bin/busybox netstat -ltn").stdout
            ssh("DISPLAY=:0 XAUTHORITY=/dev/null xdpyinfo", success=False)
            # Test-only command exists solely on the disposable disk. Its side
            # effect proves physical keys reached a real xterm shell, not serial.
            ssh("cat > /bin/ab && chmod 755 /bin/ab", data=(
                b"#!/bin/sh\necho AB >> /root/desktop-typed\necho $WINDOWID > /root/desktop-window\n"
                b"printf '\\033[32mVIRTIO KEYBOARD OK\\033[0m\\n'\nsync\n"))
            typed_command()
            wait_text("cat /root/desktop-typed 2>/dev/null || true", b"AB\n")
            # Focus and pause barriers must leave the application able to type.
            guest.operation(KEY, 2, 1)  # Fixture ID 2 is Left Shift.
            guest.operation(RELEASE)
            start = len(guest.stderr)
            guest.operation(PAUSE, 1)
            guest.expect(b"INPUT_PAUSED", diagnostic=True, start=start)
            guest.press(KEY_A)
            guest.operation(PAUSE, 0)
            guest.expect(b"INPUT_RUNNING", diagnostic=True, start=start)
            typed_command()
            wait_text("cat /root/desktop-typed", b"AB\nAB\n")

            # xev is an independent X client: no XTEST injection is used.
            ssh(X_ENV + "xev -geometry 240x140+700+580 -name Skopjemu-input-check "
                "-event mouse -event keyboard -event focus > /tmp/xev.log 2>&1 < /dev/null &")
            wait_text("cat /tmp/xev.log", b"Outer window")
            point(800, 650)
            click()
            # The window manager handles enter/focus asynchronously. Wait for
            # actual X focus before delivering keys to this independent client.
            wait_text("cat /tmp/xev.log", b"FocusIn event")
            guest.operation(SCROLL, -1, 1)
            guest.operation(SCROLL, 1, -1)
            guest.press(KEY_B)
            events = wait_text("cat /tmp/xev.log", b"keysym 0x62, b")
            for button in (1, 4, 5, 6, 7):
                assert f"button {button},".encode() in events, events
            assert b"ButtonRelease event" in events and b"MotionNotify event" in events, events
            print("X clients received keys, buttons and both wheels; checking pixels/cursor", flush=True)

            # Change root pixels through an ordinary X client and compare exact
            # RGB output after the driver's shadow/transfer/flush path.
            ssh(X_ENV + "xsetroot -solid '#3a5142' -cursor_name left_ptr")
            background = bytes((58, 81, 66))
            wait_pixels(lambda p: pixel(p, 1000, 740) == background)
            point(980, 710)
            painted = wait_pixels(lambda p: any(pixel(p, x, y) != background
                for y in range(710, 738) for x in range(980, 1000)))
            # The 64x64 cursor allocation is much larger than the arrow. Its
            # transparent padding must not become an opaque black rectangle.
            assert pixel(painted, 1010, 745) == background, "cursor alpha was lost"
            # Root cursor movement exercises the virtio cursor queue; restore its
            # former area to ensure the saved sprite does not leave a trail.
            point(990, 750)
            wait_pixels(lambda p: all(pixel(p, x, y) == background
                for y in range(710, 738) for x in range(980, 1000)))
            evidence = ROOT / "build" / f"{mode}-linux-desktop.ppm"
            evidence.write_bytes(f"P6\n{WIDTH} {HEIGHT}\n255\n".encode() + painted)
            (ROOT / "build" / f"{mode}-linux-desktop-xev.log").write_bytes(events)

            print("Checking EDID, paused resize coalescing and automatic Xorg modes", flush=True)
            check_monitor(width, height)
            # Invalid requests leave the monitor and framebuffer unchanged.
            request_size(0, 768, accepted=False)
            request_size(3073, 768, accepted=False)
            check_monitor(width, height)
            start = len(guest.stderr)
            guest.operation(PAUSE, 1)
            guest.expect(b"INPUT_PAUSED", diagnostic=True, start=start)
            paused = picture()
            request_size(800, 600)
            request_size(*resized_modes[0])
            assert picture() == paused, "resize changed guest pixels during pause"
            guest.operation(PAUSE, 0)
            guest.expect(b"INPUT_RUNNING", diagnostic=True, start=start)
            for w, h in resized_modes:
                request_size(w, h)
                wait_mode(w, h)
                check_resized_pointer()
            # Typing remains aligned after multiple guest resource reallocations.
            typed_command(wait_for_focus=True)
            wait_text("cat /root/desktop-typed", b"AB\nAB\nAB\n")

            start = len(guest.stdout)
            guest.send(b"reboot\n")
            guest.expect(READ_ONLY, start=start, timeout=20)
            assert boot_identity(guest, start) == host_key
            guest.expect(DESKTOP_READY, start=start, timeout=45)
            wait_mode(*resized_modes[-1]) # host monitor preference survives PSCI reboot
            assert ssh("cat /root/desktop-typed").stdout == b"AB\nAB\nAB\n"
            typed_command()
            wait_text("cat /root/desktop-typed", b"AB\nAB\nAB\nAB\n")
            start = len(guest.stdout)
            guest.send(b"poweroff\n")
            guest.expect(READ_ONLY, start=start, timeout=20)
            guest.finish()
            assert b"EXT4-fs error" not in guest.stdout and b"INPUT_OVERFLOW" not in guest.stderr
        except Exception:
            # Preserve visible state when a graphical assertion fails; the
            # disposable disk and capture path are removed during cleanup.
            try:
                w, h, pixels = capture_frame()
                (ROOT / "build" / f"{mode}-desktop-failure.ppm").write_bytes(
                    f"P6\n{w} {h}\n255\n".encode() + pixels)
            except Exception:
                pass  # retain the original failure if the VM already exited
            raise
        finally:
            (ROOT / "build" / f"{mode}-linux-desktop.log").write_bytes(guest.stdout)
            (ROOT / "build" / f"{mode}-linux-desktop.stderr").write_bytes(guest.stderr)
            guest.close()
        released(port)
        if args.e2fsck:
            subprocess.run([str(args.e2fsck.resolve()), "-f", "-n", str(disk)], check=True,
                           capture_output=True, timeout=30)
        assert file_hash(args.rootfs) == source_hash, "source desktop disk was modified"
    (ROOT / "build" / f"{mode}-linux-desktop.json").write_text(json.dumps({
        "result": "passed", "pointer": args.pointer, "kernel_sha256": file_hash(args.kernel),
        "source_rootfs_sha256": source_hash, "display": [WIDTH, HEIGHT], "resized_modes": resized_modes,
        "checks": ["Xorg software rendering", "xterm physical keyboard", "X11 buttons/wheels",
                   "cursor movement and clearing", "exact root pixels", "EDID and automatic RandR resize",
                   "resized pointer coordinates and cursor clipping", "paused coalescing and reboot mode", "pause/focus barriers",
                   "SSH authentication", "clean reboot/persistence/poweroff"],
    }, indent=2) + "\n")
    print(f"Linux {args.pointer} desktop: Xorg/xterm, physical keys, buttons/wheels, cursor, pixels, "
          "pause/focus, SSH, persistence, clean reboot/poweroff")


if __name__ == "__main__":
    main()
