#!/usr/bin/env python3
"""Opt-in Release Linux shell, persistent IDE, local networking and PS/2 checks.

Uses a disposable copy of build_pc_linux_fixture.py's pinned disk. The first
boot uses the production CLI; the second optionally uses the production session
behind a test-only input frontend. Host networking uses local loopback servers.
"""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import shutil
import shlex
import socketserver
import struct
import threading
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest
from test_input import KEY, BUTTON, SCROLL, RELATIVE, KEY_A

PROMPT = b"skopjemu-pc# "
READY = b"SKOPJEMU_PC_DISK_SHELL_READY"
PAYLOAD = hashlib.shake_256(b"PC Linux device acceptance v1").digest(1024 * 1024)
PAYLOAD_HASH = hashlib.sha256(PAYLOAD).hexdigest()
# Linux input_event keeps native unsigned-long timestamps, even with musl's
# 32-bit time64 ABI: 24 bytes on x64 and 16 on i686 (linux/input.h).
EVENT_FORMAT = {"x86_64": "<QQHHi", "i686": "<IIHHi"}
READ_SYSCALL = {"x86_64": 0, "i686": 3}
EV_SYN, EV_KEY, EV_REL = 0, 1, 2  # Linux input-event-codes.h event types.
SYN_DROPPED = 3  # Evdev overrun: earlier events no longer form a complete stream.
LINUX_KEY_A, BTN_LEFT = 30, 0x110
REL_X, REL_Y, REL_WHEEL = 0, 1, 8
KEY_REPEAT = 2  # EV_KEY value for typematic repeats, not a new press.
BOOT_SECONDS = 600
COMMAND_SECONDS = 90


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LoggedGuest(Guest):
    def __init__(self, command, output, *, framed=False, arch="x86_64",
                 boot_seconds=BOOT_SECONDS, command_seconds=COMMAND_SECONDS):
        output.mkdir()
        self.output = output
        self.framed = framed
        self.arch = arch
        self.boot_seconds = boot_seconds
        self.command_seconds = command_seconds
        self.application_shell = None
        self.sequence = 0
        self.started = time.monotonic()
        self.command_line = command
        self.positions = [0, 0]
        super().__init__(command)
        (output / "process.json").write_text(json.dumps({"command": command,
            "pid": self.process.pid, "exit_code": None}, indent=2) + "\n")

    def pump(self, timeout=0.1):
        super().pump(timeout)
        for index, (name, data) in enumerate((("serial.log", self.stdout), ("stderr.log", self.stderr))):
            with (self.output / name).open("ab") as stream:
                stream.write(data[self.positions[index]:])
            self.positions[index] = len(data)

    def send(self, data):
        if self.framed:
            data = b"".join(struct.pack("<4I", 0, byte, 0, 0) for byte in data)
        super().send(data)

    def operation(self, operation, a=0, b=0):
        assert self.framed
        super().send(struct.pack("<4I", operation, a & 0xffffffff, b & 0xffffffff, 0))

    def expect(self, marker, *, start=0, diagnostic=False, timeout=10):
        deadline = time.monotonic() + timeout
        source = self.stderr if diagnostic else self.stdout
        while marker not in source[start:]:
            self.pump()
            if b"Kernel panic" in self.stdout:
                raise AssertionError("Linux panicked; see " + str(self.output / "serial.log"))
            if time.monotonic() >= deadline or (self.process.poll() is not None and not self.streams):
                raise AssertionError((marker, self.process.poll(), bytes(self.stdout[-2500:]), bytes(self.stderr)))

    def command(self, text, *, timeout=None):
        if timeout is None:
            timeout = self.command_seconds
        if self.application_shell:
            text = f"PATH={self.application_shell.rsplit('/', 1)[0]} {self.application_shell} -ec {shlex.quote(text)}"
        self.sequence += 1
        marker = f"PC_COMMAND_{self.sequence}="
        start = len(self.stdout)
        self.send((text + f'; result=$?; printf "\\n{marker}%s\\n" "$result"\n').encode())
        self.expect(("\r\n" + marker).encode(), start=start, timeout=timeout)
        self.expect(PROMPT, start=start, timeout=timeout)
        report = bytes(self.stdout[start:])
        assert ("\r\n" + marker + "0\r\n").encode() in report, report
        return report

    def boot(self, *, start=0):
        self.application_shell = None
        self.expect(READY, start=start, timeout=self.boot_seconds)
        self.expect(PROMPT, start=start, timeout=self.boot_seconds)
        report = self.command("cat /proc/mounts; uname -m; readlink /sys/block/sda/device/driver")
        assert re.search(rb"(?:/dev/sda|/dev/root) / ext4 rw[, ]", report), report
        assert ("\r\n" + self.arch + "\r\n").encode() in report and b"/drivers/sd\r\n" in report, report

    def shutdown(self):
        self.send(b"sync; poweroff -f\n")
        deadline = time.monotonic() + self.command_seconds
        while self.process.poll() is None or self.streams:
            self.pump()
            if time.monotonic() > deadline:
                raise AssertionError("Linux did not power off")
        assert self.process.returncode == 0, self.stderr
        assert b"reboot: Power down" in self.stdout and b"Kernel panic" not in self.stdout

    def close(self):
        super().close()
        record = {"command": self.command_line, "pid": self.process.pid, "exit_code": self.process.returncode,
                  "elapsed_seconds": time.monotonic() - self.started}
        (self.output / "process.json").write_text(json.dumps(record, indent=2) + "\n")


class HttpHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)


class UploadHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(COMMAND_SECONDS)
        data = bytearray()
        while len(data) < len(PAYLOAD):
            part = self.request.recv(min(65536, len(PAYLOAD) - len(data)))
            if not part:
                break
            data.extend(part)
        actual = hashlib.sha256(data).hexdigest()
        self.server.uploads.append(actual)
        self.request.sendall(actual.encode() + b"\n")


class DnsHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data, connection = self.request
        question = b"\x0aacceptance\x04test\x00\x00\x01\x00\x01"
        if len(data) < 12 or data[12:] != question:
            self.server.errors.append(data.hex())
            return
        # Standard successful recursive-response flags, one question/answer;
        # answer name points back to the question, TTL 60 seconds, 10.0.2.2.
        header = data[:2] + struct.pack("!5H", 0x8180, 1, 1, 0, 0)
        answer = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + bytes((10, 0, 2, 2))
        connection.sendto(header + question + answer, self.client_address)
        self.server.queries += 1


def network(guest, http, upload, dns):
    guest.command("udhcpc -i eth0 -q -n -t 5 -T 2 -s /etc/udhcpc.script")
    config = guest.command("ifconfig eth0; cat /etc/resolv.conf")
    assert b"10.0.2.15" in config and b"nameserver 10.0.2.3" in config, config
    guest.command("ping -c 2 -W 5 10.0.2.2")
    answer = guest.command(f"nslookup -type=A acceptance.test 10.0.2.2:{dns.server_address[1]}")
    assert b"acceptance.test" in answer and b"10.0.2.2" in answer, answer
    report = guest.command(f"wget -q -O /tmp/packet http://10.0.2.2:{http.server_port}/data && sha256sum /tmp/packet")
    assert PAYLOAD_HASH.encode() in report, report
    report = guest.command(f"nc -w 30 10.0.2.2 {upload.server_address[1]} </tmp/packet")
    assert PAYLOAD_HASH.encode() in report and upload.uploads == [PAYLOAD_HASH], report
    assert dns.queries > 0 and not dns.errors, dns.errors


def input_devices(guest):
    report = guest.command('for p in /sys/class/input/event*; do echo "$p:$(cat $p/device/name)"; done')
    devices = {}
    for path, name in re.findall(rb"(/sys/class/input/event\d+):([^\r\n]+)", report):
        if b"keyboard" in name.lower():
            devices["keyboard"] = "/dev/input/" + path.decode().rsplit("/", 1)[1]
        elif b"mouse" in name.lower():
            devices["mouse"] = "/dev/input/" + path.decode().rsplit("/", 1)[1]
    assert devices.keys() == {"keyboard", "mouse"}, report
    return devices


def arm(guest, path):
    # An open descriptor alone is insufficient: cold exec can let repeats fill
    # evdev's bounded queue before the reader runs. Wait for native read(0,...)
    # to block on the device, then inject input. Read one event per write so no
    # copy utility batching hides readiness behind a full transfer buffer.
    event_bytes = struct.calcsize(EVENT_FORMAT[guest.arch])
    syscall = READ_SYSCALL[guest.arch]
    guest.command(f"exec 3<{path}; dd bs={event_bytes} <&3 >/tmp/events 2>/tmp/reader-errors & reader=$!; "
                  'while read call fd rest </proc/$reader/syscall; do '
                  f'[ "$call:$fd" = "{syscall}:0x0" ] && break; sleep 0.01; done; '
                  f'[ "$call:$fd" = "{syscall}:0x0" ]')


def collect(guest):
    report = guest.command("sleep 1; kill $reader; wait $reader 2>/dev/null; exec 3<&-; "
                           "echo PC_EVENTS_BEGIN; od -An -v -tx1 /tmp/events; echo PC_EVENTS_END")
    match = re.search(rb"\r\nPC_EVENTS_BEGIN\r\n(.*?)\r\nPC_EVENTS_END\r\n", report, re.S)
    assert match, report
    data = bytes.fromhex(match[1].decode())
    event_format = EVENT_FORMAT[guest.arch]
    assert data and len(data) % struct.calcsize(event_format) == 0, data
    events = [(kind, code, value) for _, _, kind, code, value in struct.iter_unpack(event_format, data)]
    assert not any((kind, code) == (EV_SYN, SYN_DROPPED) for kind, code, _ in events), "evdev capture overran"
    return events


def key_transitions(events):
    return [(code, value) for kind, code, value in events if kind == EV_KEY and value != KEY_REPEAT]


def input_check(guest):
    devices = input_devices(guest)
    arm(guest, devices["keyboard"])
    # A normal press/release pair preserves both queued transitions. Holding a
    # repeating key throughout shell commands instead measures the capture
    # process's ability to drain evdev during cold compilation and scheduling.
    guest.operation(KEY, KEY_A, 1)
    guest.operation(KEY, KEY_A, 0)
    events = collect(guest)
    assert key_transitions(events) == [(LINUX_KEY_A, 1), (LINUX_KEY_A, 0)], events
    arm(guest, devices["mouse"])
    guest.operation(RELATIVE, 23, -17)
    guest.command("sleep 1")
    guest.operation(BUTTON, 0, 1)
    guest.command("sleep 1")
    guest.operation(BUTTON, 0, 0)
    guest.operation(SCROLL, 0, 2)
    events = collect(guest)
    assert sum(value for kind, code, value in events if (kind, code) == (EV_REL, REL_X)) == 23, events
    assert sum(value for kind, code, value in events if (kind, code) == (EV_REL, REL_Y)) == -17, events
    assert key_transitions(events) == [(BTN_LEFT, 1), (BTN_LEFT, 0)], events
    assert sum(value for kind, code, value in events if (kind, code) == (EV_REL, REL_WHEEL)) == 2, events
    return devices


def applications(guest, manifest):
    compat = manifest.get("compat_i686")
    if guest.arch != "i686" and not compat:
        return None
    if compat:
        guest.application_shell = "/opt/i686/bin/sh"
    expected = (compat or manifest)["busybox_sha256"]
    report = guest.command("sha256sum /proc/self/exe")
    assert (expected + "  /proc/self/exe").encode() in report, report
    # Independent result checks cover exec, fork/wait, pipes, file I/O, sorting,
    # hashing and a shell signal handler. Static musl also exercises i386 TLS.
    report = guest.command("printf '3\\n1\\n2\\n' | sort -n | sha256sum")
    expected_sort = hashlib.sha256(b"1\n2\n3\n").hexdigest()
    assert expected_sort.encode() in report, report
    guest.command("sh -ec 'trap \"echo PC_I686_SIGNAL_OK\" USR1; kill -USR1 $$; "
                  "sleep 0.01 & child=$!; wait $child' > /tmp/i686-process && "
                  "grep -qx PC_I686_SIGNAL_OK /tmp/i686-process")
    return {"arch": "i686", "busybox_sha256": expected, "compatibility": bool(compat)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("binary", "input-binary", "fixture", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--backend", choices=("interp", "jit"), default="jit")
    parser.add_argument("--clock", choices=("realtime", "deterministic"), default="realtime")
    parser.add_argument("--deterministic-step-ns", type=int, default=1)
    parser.add_argument("--quiet-boot", action="store_true",
                        help="use Linux loglevel=3 to reduce polling UART work; shell checks stay unchanged")
    parser.add_argument("--boot-seconds", type=int, default=BOOT_SECONDS)
    parser.add_argument("--command-seconds", type=int, default=COMMAND_SECONDS)
    parser.add_argument("--skip-input", action="store_true",
                        help="run storage/network/application/lifecycle checks using only the production CLI")
    parser.add_argument("--resume-from", type=Path,
                        help="reuse a completed first boot with identical executables/fixture; copy its disk")
    args = parser.parse_args()
    if args.boot_seconds <= 0 or args.command_seconds <= 0:
        parser.error("boot and command deadlines must be positive seconds")
    if not 1 <= args.deterministic_step_ns <= 1000:
        parser.error("--deterministic-step-ns must be 1..1000")
    if args.clock != "deterministic" and args.deterministic_step_ns != 1:
        parser.error("--deterministic-step-ns requires --clock deterministic")
    args.output.mkdir(parents=True, exist_ok=False)
    fixture = args.fixture.resolve()
    manifest = json.loads((fixture / "manifest.json").read_text())
    guest_options = dict(arch=manifest.get("arch", "x86_64"), boot_seconds=args.boot_seconds,
                         command_seconds=args.command_seconds)
    for name, field in (("bzImage", "kernel_sha256"), ("init.cpio", "initrd_sha256"), ("root.raw", "rootfs_sha256")):
        if digest(fixture / name) != manifest[field]:
            raise ValueError(f"fixture changed: {name}; rebuild into a new directory")
    disk = args.output.resolve() / "root.raw"
    append = manifest["kernel_append"] + (" loglevel=3" if args.quiet_boot else "")
    common = ["--kernel", str(fixture / "bzImage"), "--initrd", str(fixture / "init.cpio"),
              "--append", append, "--backend", args.backend, "--clock", args.clock,
              "--disk", str(disk), "--disk-writable", "--net", "user", "--timeout-ms",
              str((3 * args.boot_seconds + 40 * args.command_seconds) * 1000)]
    if args.deterministic_step_ns != 1:
        common.extend(("--deterministic-step-ns", str(args.deterministic_step_ns)))
    record = {"passed": False, "backend": args.backend, "clock": args.clock, "fixture": manifest,
              "kernel_append": append,
              "deterministic_step_ns": args.deterministic_step_ns,
              "binary_sha256": digest(args.binary), "input_binary_sha256": digest(args.input_binary)}
    if args.resume_from:
        previous_path = args.resume_from.resolve()
        previous = json.loads((previous_path / "result.json").read_text())
        for field in ("backend", "fixture", "binary_sha256", "input_binary_sha256"):
            assert previous[field] == record[field], f"resume identity changed: {field}"
        assert previous.get("clock", "realtime") == args.clock, "resume clock changed"
        assert previous.get("deterministic_step_ns", 1) == args.deterministic_step_ns, "resume step duration changed"
        assert previous.get("kernel_append", manifest["kernel_append"]) == append, "resume command line changed"
        process = json.loads((previous_path / "first/process.json").read_text())
        serial = (previous_path / "first/serial.log").read_bytes()
        assert process["exit_code"] == 0 and b"reboot: Power down" in serial and b"Kernel panic" not in serial
        assert previous["ide_transfer_mode"] == "MWDMA2" and previous["network"]["uploads"] == [PAYLOAD_HASH]
        assert previous["network"]["payload_sha256"] == PAYLOAD_HASH and previous["network"]["dns_queries"] > 0
        if manifest.get("arch") == "i686" or manifest.get("compat_i686"):
            expected = manifest.get("compat_i686", manifest)["busybox_sha256"]
            assert previous["applications"]["busybox_sha256"] == expected, "i686 application checks missing"
        assert digest(previous_path / "root.raw") == previous["disk_after_sha256"], "resume disk changed"
        shutil.copyfile(previous_path / "root.raw", disk)
        record.update(resumed_from=str(previous_path), network=previous["network"], ide_transfer_mode="MWDMA2")
        record["applications"] = previous.get("applications")
    else:
        shutil.copyfile(fixture / "root.raw", disk)
    try:
        if not args.resume_from:
            with ThreadingHTTPServer(("127.0.0.1", 0), HttpHandler) as http, \
                    socketserver.ThreadingTCPServer(("127.0.0.1", 0), UploadHandler) as upload, \
                    socketserver.ThreadingUDPServer(("127.0.0.1", 0), DnsHandler) as dns:
                upload.uploads, dns.errors, dns.queries = [], [], 0
                servers = (http, upload, dns)
                threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
                for thread in threads:
                    thread.start()
                try:
                    guest = LoggedGuest([str(args.binary.resolve()), *common], args.output / "first", **guest_options)
                    try:
                        guest.boot()
                        print("Disk-backed Linux shell ready", flush=True)
                        mode = guest.command("cat /sys/class/ata_device/dev1.0/xfer_mode")
                        assert b"\r\nXFER_MW_DMA_2\r\n" in mode, mode
                        record["ide_transfer_mode"] = "MWDMA2"
                        record["applications"] = applications(guest, manifest)
                        network(guest, http, upload, dns)
                        guest.command("cp /tmp/packet /root/persistent-data; sync; sha256sum /root/persistent-data")
                        record["network"] = {"payload_sha256": PAYLOAD_HASH, "dns_queries": dns.queries,
                                             "uploads": upload.uploads}
                        guest.shutdown()
                        assert not guest.stderr, guest.stderr
                    finally:
                        guest.close()
                finally:
                    for server in servers:
                        server.shutdown()
                    for thread in threads:
                        thread.join()
        reopen_binary = args.binary if args.skip_input else args.input_binary
        guest = LoggedGuest([str(reopen_binary.resolve()), *common], args.output / "reopen",
                            framed=not args.skip_input, **guest_options)
        try:
            guest.boot()
            report = guest.command("sha256sum /root/persistent-data")
            assert PAYLOAD_HASH.encode() in report, report
            record["input"] = None if args.skip_input else input_check(guest)
            record["reopen_applications"] = applications(guest, manifest)
            print("Persistent disk and requested input/application checks passed", flush=True)
            start = len(guest.stdout)
            guest.send(b"sync; reboot -f\n")
            guest.boot(start=start)
            record["reboot_applications"] = applications(guest, manifest)
            report = guest.command("sha256sum /root/persistent-data")
            assert PAYLOAD_HASH.encode() in report, report
            guest.command("echo PC_RESET_SHELL_OK")
            guest.shutdown()
            record["passed"] = True
        finally:
            guest.close()
    finally:
        record["disk_after_sha256"] = digest(disk)
        (args.output / "result.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"PC Linux device acceptance passed: {args.output}")


if __name__ == "__main__":
    main()
