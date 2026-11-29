#!/usr/bin/env python3
"""Linux under skopjemu-apple-virt: shell, storage, networking, suspend, agents, shares.

Apple's Virtualization.framework has no PL011, so the guest's console is the
virtio console hvc0. The existing shell initramfs (shell.cpio) opens ttyAMA0;
this test appends a small cpio whose /init opens hvc0 instead (Linux unpacks
concatenated archives in order, so the later /init wins). The kernel needs
CONFIG_VIRTIO_PCI and CONFIG_VIRTIO_CONSOLE.
"""
import argparse
import http.server
import os
import plistlib
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_initramfs import entry, init_script
from monitor import Client

PROMPT = b"skopjemu-linux# "
# PREFIX.save byte 32 (after the magic): 1 ready to resume, 2 consumed
# (src/machines/apple_virt/suspend.yugo state_ready/state_consumed).
SAVE_STATE_OFFSET = 32
SAVE_READY, SAVE_CONSUMED = 1, 2
BOOT_SECONDS = 60
COMMAND_SECONDS = 30
MIB = 1024 * 1024

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--binary", type=Path, required=True)
parser.add_argument("--kernel", type=Path, required=True)
parser.add_argument("--initrd", type=Path, required=True, help="shell.cpio from build_linux_initramfs.py")
parser.add_argument("--image-tool", type=Path, help="skopjemu-img, for the QCOW2-over-NBD case")
parser.add_argument("--agent-initrd", type=Path, help="QEMU Guest Agent overlay from build_guest_agent_fixture.py")
parser.add_argument("--shared-fs-fixture", type=Path, help="directory from build_shared_fs_fixture.py --console hvc0")
args = parser.parse_args()


def passed(name):
    print(f"{name} PASS", flush=True)


def hvc0_overlay():
    # Inode numbers distinct from the base archive's.
    return entry("init", 0o100755, init_script("hvc0"), inode=9000) + entry("TRAILER!!!", 0, inode=9001)


class Guest:
    def __init__(self, work, extra, initrds=(), name="vm"):
        initrd = Path(work) / f"{name}.cpio"
        initrd.write_bytes(args.initrd.read_bytes() + hvc0_overlay() + b"".join(path.read_bytes() for path in initrds))
        self.control = Path(work) / f"{name}-control"
        self.process = subprocess.Popen([str(args.binary), "--kernel", str(args.kernel), "--initrd", str(initrd),
                                         "--monitor-dir", str(self.control), *extra],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.output = b""
        self.matched = 0  # each expectation searches only output after the previous match

    def expect(self, marker, seconds=COMMAND_SECONDS):
        deadline = time.monotonic() + seconds
        while marker not in self.output[self.matched:] and time.monotonic() < deadline:
            ready, _, _ = select.select([self.process.stdout], [], [], 0.2)
            if ready:
                data = os.read(self.process.stdout.fileno(), 65536)
                if not data:
                    break
                self.output += data
        found = self.output.find(marker, self.matched)
        assert found >= 0, (marker, self.output[-2000:], self.process.poll())
        self.matched = found + len(marker)

    def run(self, command, marker):
        # Input sent before the guest opens hvc0 is dropped by the console, so
        # commands go only after a prompt; markers are printed by the guest.
        self.process.stdin.write(command.encode() + b"\n")
        self.process.stdin.flush()
        self.expect(marker.encode())

    def boot(self):
        self.expect(PROMPT, BOOT_SECONDS)
        return self

    def power_off(self):
        self.process.stdin.write(b"poweroff -f\n")
        self.process.stdin.flush()
        out, err = self.process.communicate(timeout=COMMAND_SECONDS)
        assert self.process.returncode == 0, (self.process.returncode, err)

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def shell(work):
    guest = Guest(work, []).boot()
    try:
        guest.run("echo MACHINE-$(uname -m)", "MACHINE-aarch64")
        guest.run("cat /proc/cmdline", "console=hvc0")
        guest.power_off()
    finally:
        guest.kill()
    passed("Linux shell on hvc0 and guest power-off")


def storage(work):
    image = Path(work) / "data.raw"
    image.write_bytes(bytes(8 * MIB))
    for transport in ("image", "nbd"):
        marker = f"STORAGE-{transport}"
        guest = Guest(work, ["--disk", str(image), "--disk-writable", "--disk-transport", transport], name=transport).boot()
        try:
            guest.run(f"echo {marker} > /dev/vda; echo WROTE", "WROTE")
            guest.power_off()
        finally:
            guest.kill()
        assert image.read_bytes().startswith(marker.encode()), transport
    if args.image_tool:
        qcow = Path(work) / "data.qcow2"
        created = subprocess.run([str(args.image_tool), "create", "-f", "qcow2", str(qcow), "32M"], capture_output=True, timeout=60)
        assert created.returncode == 0, created.stderr
        guest = Guest(work, ["--disk", str(qcow), "--disk-writable"], name="qcow2").boot()
        try:
            guest.run("cat /sys/block/vda/size", "65536")
            guest.run("echo QCOW2-OVER-NBD > /dev/vda; echo WROTE", "WROTE")
            guest.power_off()
        finally:
            guest.kill()
        raw = Path(work) / "qcow2.raw"
        converted = subprocess.run([str(args.image_tool), "convert", "-O", "raw", str(qcow), str(raw)], capture_output=True, timeout=60)
        assert converted.returncode == 0 and raw.read_bytes().startswith(b"QCOW2-OVER-NBD"), converted.stderr
    passed("raw image and NBD transports persist guest writes" + (", QCOW2 over NBD" if args.image_tool else ""))


class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"SKOPJEMU-APPLE-VIRT-HOST-PAGE\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *arguments):
        pass


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def network(work):
    server = http.server.HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    forward = free_port()
    # Two user networks. The first has a custom subnet: its lease, host
    # address and the rule's default guest (the first lease, 10.9.8.15) all
    # follow it. VZ chooses where the guest finds each device, so interfaces
    # are matched by MAC: the first is random, the second explicit.
    second_mac = "02:00:00:00:00:33"
    guest = Guest(work, ["--net", "user,net=10.9.8.0/24,hostname=apple-guest",
                         "--net", f"user,net=10.0.3.0/24,mac={second_mac},id=second",
                         "--hostfwd", f"tcp:127.0.0.1:{forward}-:8022"], name="net").boot()
    try:
        with Client(guest.control) as client:
            networks = client.request({"command": "status"})["networks"]
        assert [(entry["id"], entry["mode"]) for entry in networks] == [("net0", "user"), ("second", "user")], networks
        assert networks[1]["mac"] == second_mac and networks[0]["mac"] != second_mac, networks
        for mac, address, host in ((networks[0]["mac"], "10.9.8.15", "10.9.8.2"), (second_mac, "10.0.3.15", "10.0.3.2")):
            guest.run(f"for i in /sys/class/net/eth*; do test \"$(cat $i/address)\" = {mac} && N=${{i##*/}}; done; "
                      "/bin/busybox udhcpc -i $N -q -n -s /etc/udhcpc.script >/dev/null 2>&1; "
                      "/bin/busybox ifconfig $N | /bin/busybox grep -o 'inet addr:[0-9.]*'", f"inet addr:{address}")
            guest.run(f"/bin/busybox wget -q -O - http://{host}:{server.server_address[1]}/", "SKOPJEMU-APPLE-VIRT-HOST-PAGE")
        guest.process.stdin.write(b"/bin/busybox nc -l -p 8022\n")
        guest.process.stdin.flush()
        time.sleep(1)
        with socket.create_connection(("127.0.0.1", forward), timeout=10) as connection:
            connection.sendall(b"HELLO-THROUGH-HOSTFWD\n")
            time.sleep(1)
        guest.expect(b"HELLO-THROUGH-HOSTFWD")
        # Ctrl-C (ETX) on the guest tty interrupts nc; pipes pass it through.
        guest.process.stdin.write(b"\x03")
        guest.process.stdin.flush()
        guest.expect(PROMPT)
        with Client(guest.control) as client:
            status = client.request({"command": "net.status"})["network"]
            assert status["available"], status
            assert status["user"]["ipv4"]["network"] == "10.9.8.0" and status["user"]["hostname"] == "apple-guest", status
            assert status["forwards"][0]["guest_address"] == "10.9.8.15", status
        guest.power_off()
    finally:
        guest.kill()
        server.shutdown()
    passed("user networks: two adapters by MAC, custom subnet DHCP, host access and --hostfwd")


def console_locked():
    # Undocumented IORegistry root property (absent from the SDK headers):
    # true while the login session's screen is locked. Test diagnostics only;
    # None when the host does not report it.
    try:
        output = subprocess.run(["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=10).stdout
        roots = plistlib.loads(output)
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException):
        return None
    root = roots[0] if isinstance(roots, list) and roots else roots
    return root.get("IOConsoleLocked") if isinstance(root, dict) else None


def locked_resume(work, prefix, adapters):
    # VZ cannot decrypt saved state while the screen is locked; failure must leave the save resumable.
    resumed = subprocess.run([str(args.binary), "--kernel", str(args.kernel), "--initrd", str(Path(work) / "before.cpio"),
                              *adapters, "--resume", str(prefix)], stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=COMMAND_SECONDS)
    assert resumed.returncode == 1 and b"The save was not consumed" in resumed.stderr, resumed
    assert Path(str(prefix) + ".save").read_bytes()[SAVE_STATE_OFFSET] == SAVE_READY
    raise AssertionError("resume was not verified: the screen is locked, and Virtualization.framework cannot "
                         "decrypt saved state until the user unlocks the Mac; rerun this test while unlocked "
                         "(the locked-screen failure message and the unconsumed save were checked)")


def suspend(work):
    prefix = Path(work) / "suspended"
    # Two adapters with random addresses: the save records both.
    adapters = ["--net", "user", "--net", "user,net=10.0.3.0/24"]
    guest = Guest(work, adapters, name="before").boot()
    try:
        guest.run("export MARK=kept; echo SET-$MARK", "SET-kept")
        with Client(guest.control) as client:
            saved_macs = [entry["mac"] for entry in client.request({"command": "status"})["networks"]]
            assert client.request({"command": "suspend", "path": str(prefix)})["completed"]
        guest.process.communicate(timeout=COMMAND_SECONDS)
        assert guest.process.returncode == 0
    finally:
        guest.kill()
    # Network settings are guest-visible: different ones refuse the resume
    # before Virtualization.framework restores anything, keeping the save.
    for different in (["--net", "user,hostname=other", "--net", "user,net=10.0.3.0/24"], ["--net", "user"]):
        changed = subprocess.run([str(args.binary), "--kernel", str(args.kernel), "--initrd", str(Path(work) / "before.cpio"),
                                  *different, "--resume", str(prefix)], stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=COMMAND_SECONDS)
        assert changed.returncode != 0 and b"same VM options" in changed.stderr, changed
    assert Path(str(prefix) + ".save").read_bytes()[SAVE_STATE_OFFSET] == SAVE_READY
    if console_locked():
        locked_resume(work, prefix, adapters)
    resumed = Guest(work, [*adapters, "--resume", str(prefix)], name="before")
    try:
        # The resumed shell is already at its prompt: no boot banner follows.
        time.sleep(2)
        if resumed.process.poll() is not None:
            raise AssertionError(("resume exited", resumed.process.returncode, console_locked(),
                                  resumed.process.stderr.read().decode(errors="replace")))
        resumed.run("echo AFTER-$MARK", "AFTER-kept")
        with Client(resumed.control) as client:
            assert [entry["mac"] for entry in client.request({"command": "status"})["networks"]] == saved_macs
        resumed.power_off()
    finally:
        resumed.kill()
    assert (Path(str(prefix) + ".save")).read_bytes()[SAVE_STATE_OFFSET] == SAVE_CONSUMED
    passed("suspend and resume keep guest state; the save is consumed")


def guest_agent(work):
    guest = Guest(work, ["--guest-agent", "--guest-exec"], initrds=(args.agent_initrd,), name="agent").boot()
    try:
        guest.run('for port in /sys/class/virtio-ports/*; do if [ "$(cat "$port/name")" = org.qemu.guest_agent.0 ]; '
                  'then /bin/busybox ln -sf /dev/${port##*/} /tmp/agent-port; fi; done; echo LINKED', "LINKED")
        guest.run("/bin/busybox mkdir -p /tmp/qga; /usr/bin/qemu-ga -m virtio-serial -p /tmp/agent-port -t /tmp/qga "
                  "-f /tmp/agent.pid -l /tmp/agent.log -d; echo STARTED", "STARTED")
        with Client(guest.control) as client:
            deadline = time.monotonic() + COMMAND_SECONDS
            while True:
                try:
                    client.request({"command": "guest.ping"})
                    break
                except Exception:
                    assert time.monotonic() < deadline, "guest agent did not answer"
                    time.sleep(1)
            result = client.request({"command": "guest.exec", "argv": ["/bin/busybox", "uname", "-m"]})
            assert result["exit_code"] == 0 and result["stdout_base64"] == "YWFyY2g2NAo=", result  # "aarch64\n"
        guest.power_off()
    finally:
        guest.kill()
    passed("QEMU Guest Agent over a named virtio-console port")


def shares(work):
    fixture = args.shared_fs_fixture
    readable = Path(work) / "readable"
    writable = Path(work) / "writable"
    readable.mkdir()
    writable.mkdir()
    (readable / "hello.txt").write_text("HOST-CONTENT\n")
    initrd = Path(work) / "shared.cpio"
    initrd.write_bytes((fixture / "init.cpio").read_bytes())
    process = subprocess.Popen([str(args.binary), "--kernel", str(fixture / "kernel"), "--initrd", str(initrd),
                                "--share", f"files={readable}", "--share-rw", f"output={writable}"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    guest = Guest.__new__(Guest)
    guest.process, guest.output, guest.matched = process, b"", 0
    try:
        guest.expect(b"shared-fs# ", BOOT_SECONDS)
        guest.run("mkdir -p /mnt/r /mnt/w; mount -t virtiofs files /mnt/r && mount -t virtiofs output /mnt/w && echo MOUNTED", "MOUNTED")
        guest.run("cat /mnt/r/hello.txt", "HOST-CONTENT")
        guest.run("echo GUEST-WROTE > /mnt/w/out.txt; (echo x > /mnt/r/no.txt) 2>/dev/null || echo REFUSED", "REFUSED")
        guest.run("umount /mnt/w; echo UNMOUNTED", "UNMOUNTED")
        guest.power_off()
    finally:
        guest.kill()
    assert (writable / "out.txt").read_text() == "GUEST-WROTE\n" and not (readable / "no.txt").exists()
    passed("virtio-fs shares: read-only and persistent")


def main():
    # /tmp keeps monitor socket paths within the 103-byte sockaddr_un limit.
    with tempfile.TemporaryDirectory(prefix="av-linux-", dir="/tmp") as work:
        shell(work)
        storage(work)
        network(work)
        if args.agent_initrd:
            guest_agent(work)
        if args.shared_fs_fixture:
            shares(work)
        # Run last: a locked screen prevents resume but must not skip the other cases.
        suspend(work)
    return 0


if __name__ == "__main__":
    sys.exit(main())
