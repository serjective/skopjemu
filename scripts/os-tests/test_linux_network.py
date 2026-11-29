#!/usr/bin/env python3
"""Deterministic virtio-net acceptance against loopback-only host services.

No Internet, elevated network privileges, host interface changes or port
forwarding. DHCP/ARP/ICMP and TCP cross the actual libslirp/virtio/Linux path.
"""
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socketserver
import subprocess
import tempfile
import threading
import time

from test_linux import Guest, PROMPT, ROOT

# Large enough to wrap 128-entry rings many times. The nonperiodic pattern also
# detects packet reordering, duplicated/missing bytes and partial-buffer errors.
PAYLOAD = hashlib.shake_256(b"Skopjemu virtio-net acceptance").digest(1024 * 1024)
DIGEST = hashlib.sha256(PAYLOAD).hexdigest().encode()


class Traffic:
    def __init__(self):
        self.pause_started = threading.Event()
        self.pause_release = threading.Event()
        self.reset_started = threading.Event()
        self.reset_closed = threading.Event()
        self.errors = []
        self.uploads = []


class HttpHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        traffic = self.server.traffic
        self.connection.settimeout(5)
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        chunk_bytes = 4096 # host test pacing, unrelated to network MTU
        try:
            for offset in range(0, len(PAYLOAD), chunk_bytes):
                self.wfile.write(PAYLOAD[offset:offset + chunk_bytes])
                self.wfile.flush()
                if offset == 0 and self.path == "/pause":
                    traffic.pause_started.set()
                    if not traffic.pause_release.wait(timeout=10):
                        raise AssertionError("pause test never released server")
                if self.path == "/reset":
                    traffic.reset_started.set()
                    time.sleep(0.01)
        except (BrokenPipeError, ConnectionResetError):
            if self.path == "/reset":
                traffic.reset_closed.set()
            else:
                traffic.errors.append("unexpected HTTP disconnect: " + self.path)
        except Exception as error:
            traffic.errors.append(repr(error))


class UploadHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        data = bytearray()
        try:
            while len(data) < len(PAYLOAD):
                part = self.request.recv(min(65536, len(PAYLOAD) - len(data)))
                if not part:
                    raise AssertionError("truncated guest upload")
                data.extend(part)
            digest = hashlib.sha256(data).hexdigest().encode()
            self.server.traffic.uploads.append(digest)
            self.request.sendall(digest + b"\n")
        except Exception as error:
            self.server.traffic.errors.append(repr(error))


def command(guest, text, expected, timeout=20):
    start = len(guest.stdout)
    guest.send(text.encode() + b"\n")
    guest.expect(expected, start=start, timeout=timeout)
    guest.expect(PROMPT, start=start, timeout=timeout)
    return bytes(guest.stdout[start:])


def await_event(guest, event, timeout=5):
    deadline = time.monotonic() + timeout
    while not event.is_set():
        guest.pump(0.05)
        if time.monotonic() >= deadline:
            raise AssertionError("host service did not observe expected traffic")


def configure(guest):
    command(guest, "/bin/busybox udhcpc -i eth0 -q -n -t 3 -T 1 -s /etc/udhcpc.script && echo DHCP_OK",
            b"\r\nDHCP_OK\r\n")
    report = command(guest, "/bin/busybox ifconfig eth0; cat /etc/resolv.conf; echo CONFIG_DONE", b"\r\nCONFIG_DONE\r\n")
    assert b"10.0.2.15" in report and b"MTU:1500" in report, report
    assert b"02:53:4B:00:00:01" in report and b"nameserver 10.0.2.3" in report, report


def download(port, path="data"):
    return f"/bin/busybox wget -q -O /tmp/packet http://10.0.2.2:{port}/{path} && /bin/busybox sha256sum /tmp/packet"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--initrd", type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    for options in (["--net", "tap"], ["--net", "user", "--net", "user"], ["--net"]):
        result = subprocess.run([binary, *options], capture_output=True, timeout=3)
        assert result.returncode == 2, result.stderr
    traffic = Traffic()
    with ThreadingHTTPServer(("127.0.0.1", 0), HttpHandler) as http, \
            socketserver.ThreadingTCPServer(("127.0.0.1", 0), UploadHandler) as upload, \
            tempfile.TemporaryDirectory(prefix="linux-network-", dir=ROOT / "build") as temporary:
        http.traffic = upload.traffic = traffic
        threads = [threading.Thread(target=server.serve_forever) for server in (http, upload)]
        for thread in threads:
            thread.start()
        http_port, upload_port = http.server_port, upload.server_address[1]
        # Exercise two real virtio devices together; slot/IRQ identity must not
        # depend on attachment order or how many queues the device has.
        disk = Path(temporary) / "read-only.raw"
        disk.write_bytes(PAYLOAD)
        guest = Guest([binary, "--kernel", str(args.kernel.resolve()), "--initrd", str(args.initrd.resolve()),
                       "--net", "user", "--disk", str(disk), "--timeout-ms", "90000"], tty=True)
        try:
            guest.expect(PROMPT)
            configure(guest)
            command(guest, "/bin/busybox ping -c 2 -W 2 10.0.2.2", b"2 packets received")
            command(guest, download(http_port), DIGEST)
            command(guest, f"/bin/busybox nc -w 10 10.0.2.2 {upload_port} </tmp/packet", DIGEST)
            assert traffic.uploads == [DIGEST], traffic.uploads
            command(guest, "/bin/busybox sha256sum /dev/vda", DIGEST)
            report = command(guest, "cat /proc/interrupts; echo IRQ_DONE", b"\r\nIRQ_DONE\r\n")
            for intid in (48, 49):
                assert re.search(rb"\d+:\s+[1-9]\d*\s+GICv3\s+" + str(intid).encode() + rb"\s+Level\s+virtio", report), report

            start = len(guest.stdout)
            guest.send(download(http_port, "pause").encode() + b"\n")
            await_event(guest, traffic.pause_started)
            diagnostic = len(guest.stderr)
            guest.send(b"\x01p")
            guest.expect(b"Paused", start=diagnostic, diagnostic=True, timeout=3)
            traffic.pause_release.set()
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                guest.pump(0.05)
            assert DIGEST not in guest.stdout[start:], "guest completed RX while paused"
            guest.send(b"\x01p")
            guest.expect(b"Running", start=diagnostic, diagnostic=True, timeout=3)
            guest.expect(DIGEST, start=start, timeout=20)
            guest.expect(PROMPT, start=start)

            start = len(guest.stdout)
            guest.send(download(http_port, "reset").encode() + b"\n")
            await_event(guest, traffic.reset_started)
            diagnostic = len(guest.stderr)
            guest.send(b"\x01p")
            guest.expect(b"Paused", start=diagnostic, diagnostic=True, timeout=3)
            guest.send(b"\x01r")
            guest.expect(b"SKOPJEMU_LINUX_READY", start=start)
            guest.expect(PROMPT, start=start)
            await_event(guest, traffic.reset_closed)
            configure(guest)
            command(guest, download(http_port), DIGEST)
            start = len(guest.stdout)
            guest.send(b"reboot -f\n")
            guest.expect(b"SKOPJEMU_LINUX_READY", start=start)
            guest.expect(PROMPT, start=start)
            configure(guest)
            command(guest, download(http_port), DIGEST)
            guest.send(b"poweroff -f\n")
            guest.finish()
            assert not traffic.errors, traffic.errors
            assert b"failed" not in guest.stderr and b"truncated" not in guest.stderr, guest.stderr
            assert disk.read_bytes() == PAYLOAD
        finally:
            traffic.pause_release.set()
            (ROOT / "build" / f"{args.binary.parent.name}-linux-network.log").write_bytes(guest.stdout)
            guest.close()
            for server in (http, upload):
                server.shutdown()
            for thread in threads:
                thread.join()
    print("Linux networking: DHCP, MAC/MTU, gateway ping, TCP RX/TX hashes, block coexistence, INTID49, pause/resume, host/guest reset")


if __name__ == "__main__":
    main()
