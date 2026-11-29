#!/usr/bin/env python3
"""Linux PL031 discovery, UTC boot, alarm IRQ, pause and reset acceptance."""
import argparse
from pathlib import Path
import re
import time
from test_linux import Guest, PROMPT, ROOT

RTC_SYSFS = "/sys/class/rtc/rtc0"
BOOT_TIMEOUT_SECONDS = 20
ALARM_WAIT_SECONDS = 3  # Alarm is armed two RTC seconds ahead.
PAUSE_SECONDS = 2.2  # More than two one-second RTC edges.
SESSION_TIMEOUT_MS = 60000  # Bound failed Linux boot/alarm/reset sequences.
GUEST_SET_TIME_SECONDS = 946684800  # 2000-01-01 UTC, distinct from the host date.


def command(guest, text, marker=b"RTC_COMMAND_DONE"):
    start = len(guest.stdout)
    guest.send(text.encode() + b"; echo " + marker + b"\n")
    guest.expect(b"\r\n" + marker + b"\r\n", start=start)
    guest.expect(PROMPT, start=start)
    return bytes(guest.stdout[start:])


def seconds(guest):
    report = command(guest, f"cat {RTC_SYSFS}/since_epoch; /bin/busybox date +%s")
    values = re.findall(rb"\r\n(\d{9,10})(?=\r\n)", report)
    assert len(values) == 2, report
    rtc, system = map(int, values)
    assert abs(rtc - system) <= 1, (rtc, system)
    return rtc


def check_boot(guest, host_before, start=0):
    guest.expect(b"SKOPJEMU_LINUX_READY", start=start, timeout=BOOT_TIMEOUT_SECONDS)
    guest.expect(PROMPT, start=start)
    report = command(guest, f"cat {RTC_SYSFS}/name; cat {RTC_SYSFS}/hctosys")
    assert b"rtc-pl031 9010000.rtc\r\n1\r\n" in report, report
    current = seconds(guest)
    assert int(host_before) - 1 <= current <= int(time.time()) + 1, current


def alarm_count(guest):
    report = command(guest, "cat /proc/interrupts")
    match = re.search(rb"\d+:\s+(\d+)\s+GICv3\s+34\s+Level\s+rtc-pl031", report)
    assert match, report
    return int(match[1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--initrd", type=Path, required=True)
    args = parser.parse_args()
    host_before = time.time()
    guest = Guest([str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
                   "--initrd", str(args.initrd.resolve()), "--timeout-ms", str(SESSION_TIMEOUT_MS)], tty=True)
    try:
        check_boot(guest, host_before)
        count = alarm_count(guest)
        report = command(guest, f"echo 0 > {RTC_SYSFS}/wakealarm && echo +2 > {RTC_SYSFS}/wakealarm && "
                         f"cat {RTC_SYSFS}/wakealarm")
        assert re.search(rb"\r\n\d{10}\r\n", report), report
        command(guest, f"sleep {ALARM_WAIT_SECONDS}")
        assert alarm_count(guest) == count + 1
        command(guest, "sleep 1")
        assert alarm_count(guest) == count + 1, "alarm did not remain acknowledged"

        before = seconds(guest)
        diagnostic = len(guest.stderr)
        guest.send(b"\x01p")
        guest.expect(b"Paused", start=diagnostic, diagnostic=True)
        deadline = time.monotonic() + PAUSE_SECONDS
        while time.monotonic() < deadline:
            guest.pump(0.02)
        guest.send(b"\x01p")
        guest.expect(b"Running", start=diagnostic, diagnostic=True)
        assert 0 <= seconds(guest) - before <= 1, "RTC advanced while paused"

        # Change only the guest's clock and copy it to its emulated RTC. Reset
        # must sample fresh host UTC, not retain this old epoch or a stale alarm.
        report = command(guest, "/bin/busybox date -u -s '2000-01-01 00:00:00' >/dev/null && "
                         "/bin/busybox hwclock -w -u -f /dev/rtc0 && echo RTC_SET")
        assert b"\r\nRTC_SET\r\n" in report, report
        assert GUEST_SET_TIME_SECONDS <= seconds(guest) <= GUEST_SET_TIME_SECONDS + 2
        for reset in (b"reboot -f\n", b"\x01r"):
            start, host_before = len(guest.stdout), time.time()
            guest.send(reset)
            check_boot(guest, host_before, start)
            assert alarm_count(guest) == 0
        guest.send(b"poweroff -f\n")
        guest.finish()
        assert b"failed" not in guest.stderr, guest.stderr
        print("Linux RTC: PL031/rtc0, host UTC boot, alarm INTID34/clear, pause, set-time, guest/host reset")
    finally:
        (ROOT / "build" / f"{args.binary.parent.name}-linux-rtc.log").write_bytes(guest.stdout)
        guest.close()


if __name__ == "__main__":
    main()
