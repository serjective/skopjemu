#!/usr/bin/env python3
"""Ubuntu cloud image through skopjemu-apple-virt's UEFI boot.

Uses the private Ubuntu fixture from build_ubuntu_guest.py:
its manifest names the original QCOW2 cloud image, which this test serves over
NBD as an ephemeral overlay, so the image is never changed. The cidata seed is
attached as a read-only USB disk and configures key-only SSH for "skopje" on
the network interface whose MAC address it names. Apple's EFI firmware boots
the image's own bootloader from a fresh VZ variable store.
"""
import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client

# A first boot runs cloud-init: generous, but bounded.
SSH_SECONDS = 240
POWER_OFF_SECONDS = 90

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--binary", type=Path, required=True)
parser.add_argument("--fixture", type=Path, required=True, help="build_ubuntu_guest.py output directory")
args = parser.parse_args()


def passed(name):
    print(f"{name} PASS", flush=True)


def ssh(port, key, command, timeout=30):
    return subprocess.run(["ssh", "-i", str(key), "-p", str(port), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                           "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
                           "skopje@127.0.0.1", command], capture_output=True, timeout=timeout)


def main():
    manifest = json.loads((args.fixture / "manifest.json").read_text())
    image = Path(manifest["image"]["path"])
    seed = args.fixture / "seed.iso"
    key = args.fixture / "id_ed25519"
    network = json.loads((args.fixture / "seed/network-config").read_text())
    mac = next(iter(network["ethernets"].values()))["match"]["macaddress"]
    with tempfile.TemporaryDirectory(prefix="av-uefi-", dir="/tmp") as work:
        store = Path(work) / "efi.store"
        created = subprocess.run([str(args.binary), "efi-vars-create", str(store)], capture_output=True, timeout=30)
        assert created.returncode == 0, created.stderr
        with __import__("socket").socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        control = Path(work) / "control"
        process = subprocess.Popen([str(args.binary), "--efi-vars", str(store), "--disk", str(image), "--disk-ephemeral",
                                    "--cdrom", str(seed), "--net", "user", "--mac", mac, "--hostfwd", f"tcp:127.0.0.1:{port}-:22",
                                    "--cpus", "4", "--ram-mib", "2048", "--monitor-dir", str(control)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + SSH_SECONDS
            while True:
                assert process.poll() is None, process.stderr.read()
                result = ssh(port, key, "uname -m; nproc; lsblk -dno NAME,TRAN")
                if result.returncode == 0:
                    break
                assert time.monotonic() < deadline, ("SSH never became available", result.stderr)
                time.sleep(3)
            lines = result.stdout.decode().split()
            assert lines[0] == "aarch64" and lines[1] == "4", lines
            assert "vda" in lines and "virtio" in lines and "usb" in lines, lines
            passed("Ubuntu boots through Apple's EFI from QCOW2 over NBD; SSH through --hostfwd")
            with Client(control) as client:
                status = client.request({"command": "status"})
                assert status["disks"][0]["transport"] == "nbd" and status["disks"][0]["failures"] == 0, status
                client.request({"command": "powerdown"})
            _, stderr = process.communicate(timeout=POWER_OFF_SECONDS)
            assert process.returncode == 0, stderr
            passed("monitor powerdown shuts the guest down; the launcher exits 0")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
