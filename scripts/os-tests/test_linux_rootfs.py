#!/usr/bin/env python3
"""Test SSH and ext4 persistence on a disposable copy of a supplied root disk.

The client key must match the disk's authorized_keys. Trust the host public key
reported over our owned serial connection, then require that exact key on every
SSH connection. No user's SSH configuration, agent, or known_hosts is changed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_rootfs import KERNEL_APPEND, file_hash
from test_forwarding import available_port, released
from test_linux import Guest, ROOT

READY = b"SKOPJEMU_ROOTFS_READY"
PROMPT = b"skopjemu-root# "
READ_ONLY = b"SKOPJEMU_ROOTFS_READ_ONLY"
# Bound failures while allowing slower Debug execution and filesystem writes.
BOOT_TIMEOUT_SECONDS = 30
SSH_TIMEOUT_SECONDS = 25
CONNECT_TIMEOUT_SECONDS = 5
SESSION_TIMEOUT_MS = 120000
FILESYSTEM_CHECK_TIMEOUT_SECONDS = 30


def boot_identity(guest, start=0):
    guest.expect(READY, start=start, timeout=BOOT_TIMEOUT_SECONDS)
    guest.expect(PROMPT, start=start)
    report = bytes(guest.stdout[start:])
    match = re.search(rb"SKOPJEMU_SSH_HOST_KEY_BEGIN\r?\n(.*?)SKOPJEMU_SSH_HOST_KEY_END", report, re.S)
    assert match, report[-2500:]
    key = re.search(rb"^ssh-ed25519 ([A-Za-z0-9+/=]+)(?: |\r?$)", match[1], re.M)
    assert key, match[1]
    return b"ssh-ed25519 " + key[1]


def ssh_command(port, identity, known_hosts, command, *, data=None, options=(), success=True, user='root',
                timeout=SSH_TIMEOUT_SECONDS, on_wait=None):
    # A lifecycle command may close SSH before it can report an exit status.
    # success=None leaves that check to a caller that also observes the reboot
    # or shutdown over its independently owned serial/process connection.
    arguments = [
        "ssh", "-F", "/dev/null", "-T", "-p", str(port), "-i", str(identity),
        "-o", "IdentityAgent=none", "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"ConnectTimeout={CONNECT_TIMEOUT_SECONDS}",
        *options, f"{user}@127.0.0.1", command,
    ]
    if on_wait is None:
        result = subprocess.run(arguments, input=data, capture_output=True, timeout=timeout)
    else:
        # Full distributions can log while SSH is busy. Keep their owned serial
        # pipes draining instead of blocking the emulator's terminal frontend.
        with subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            deadline = time.monotonic() + timeout
            pending_input = data
            try:
                while True:
                    try:
                        stdout, stderr = process.communicate(input=pending_input, timeout=0.1)
                        result = subprocess.CompletedProcess(arguments, process.returncode, stdout, stderr)
                        break
                    except subprocess.TimeoutExpired:
                        # communicate retains its partially sent input internally.
                        pending_input = None
                        on_wait()
                        if time.monotonic() >= deadline:
                            process.kill()
                            stdout, stderr = process.communicate()
                            raise subprocess.TimeoutExpired(arguments, timeout, output=stdout, stderr=stderr)
            except BaseException:
                # Also bound cleanup if the serial/log callback itself fails.
                if process.poll() is None:
                    process.kill()
                    process.wait()
                raise
    if success is True:
        assert result.returncode == 0, (result.returncode, result.stderr)
    elif success is False:
        assert result.returncode != 0, result.stdout
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--kernel", type=Path, required=True)
    parser.add_argument("--rootfs", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--e2fsck", type=Path, help="also verify a clean filesystem after each shutdown")
    args = parser.parse_args()
    source_hash = file_hash(args.rootfs)
    logs = bytearray()
    diagnostics = bytearray()
    # A payload larger than several packets/virtqueues and containing every byte
    # catches truncation or accidental text handling in both transfer directions.
    payload = bytes(range(256)) * 1024 + b"SSH persistence\x00\xff\r\n"
    digest = hashlib.sha256(payload).hexdigest().encode()
    with tempfile.TemporaryDirectory(prefix="linux-rootfs-", dir=ROOT / "build") as temporary:
        work = Path(temporary)
        image, known_hosts = work / "root.raw", work / "known_hosts"
        shutil.copyfile(args.rootfs, image)
        wrong_key = work / "wrong_key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(wrong_key)], check=True)
        port = available_port()
        command = [str(args.binary.resolve()), "--kernel", str(args.kernel.resolve()),
                   "--disk", str(image), "--disk-writable", "--net", "user",
                   "--hostfwd", f"tcp::{port}-:22", "--rng", "host",
                   "--append", KERNEL_APPEND, "--timeout-ms", str(SESSION_TIMEOUT_MS)]
        host_key = None

        def ssh(text, **kwargs):
            return ssh_command(port, args.identity.resolve(), known_hosts, text, **kwargs)

        def verify_persistence():
            assert ssh("cat /root/persistence.bin").stdout == payload
            assert ssh("sha256sum /root/persistence.bin").stdout.split()[0] == digest

        # A guest reboot reuses the same machine session. A second process tests
        # storage and key persistence without relying on any in-memory state.
        for launch in range(3):
            if launch == 2:
                # A separately provisioned disk must not inherit another VM's
                # host identity or files. The supplied test image stays pristine.
                shutil.copyfile(args.rootfs, image)
            guest = Guest(command)
            try:
                key = boot_identity(guest)
                if host_key is None:
                    host_key = key
                    known_hosts.write_bytes(f"[127.0.0.1]:{port} ".encode() + key + b"\n")
                    assert ssh("uname -m; cat /proc/1/comm").stdout == b"aarch64\ninit\n"
                    denied = ssh_command(port, wrong_key, known_hosts, "true", success=False)
                    assert b"Permission denied (publickey)" in denied.stderr, denied.stderr
                    denied = ssh("true", options=("-o", "PubkeyAuthentication=no",
                                                  "-o", "PreferredAuthentications=password"), success=False)
                    assert b"Permission denied (publickey)" in denied.stderr, denied.stderr
                    ssh("cat > /root/persistence.bin && sync", data=payload)
                    verify_persistence()
                    start = len(guest.stdout)
                    guest.send(b"reboot\n")
                    guest.expect(READ_ONLY, start=start)
                    assert boot_identity(guest, start) == host_key, "host key changed on reboot"
                elif launch == 1:
                    assert key == host_key, "host key changed across processes"
                else:
                    assert key != host_key, "fresh disks reused a host private key"
                    known_hosts.write_bytes(f"[127.0.0.1]:{port} ".encode() + key + b"\n")
                    ssh("test ! -e /root/persistence.bin")
                if launch != 2:
                    verify_persistence()
                start = len(guest.stdout)
                guest.send(b"poweroff\n")
                guest.expect(READ_ONLY, start=start)
                guest.finish()
                assert not guest.stderr, guest.stderr
                assert b"EXT4-fs error" not in guest.stdout, guest.stdout[-2500:]
            finally:
                logs.extend(guest.stdout)
                diagnostics.extend(guest.stderr)
                (ROOT / "build" / f"{args.binary.parent.name}-linux-rootfs.log").write_bytes(logs)
                (ROOT / "build" / f"{args.binary.parent.name}-linux-rootfs.stderr").write_bytes(diagnostics)
                guest.close()
            released(port)
            if args.e2fsck:
                subprocess.run([str(args.e2fsck.resolve()), "-f", "-n", str(image)], check=True,
                               capture_output=True, timeout=FILESYSTEM_CHECK_TIMEOUT_SECONDS)
        assert file_hash(args.rootfs) == source_hash, "source disk was modified"
    (ROOT / "build" / f"{args.binary.parent.name}-linux-rootfs.json").write_text(json.dumps({
        "kernel_sha256": file_hash(args.kernel), "source_rootfs_sha256": source_hash,
        "transferred_bytes": len(payload), "payload_sha256": digest.decode(),
        "filesystem_check": str(args.e2fsck) if args.e2fsck else None,
        "result": "passed",
    }, indent=2) + "\n")
    print("Linux rootfs: pinned SSH identity, key-only login/rejection, binary transfer, "
          "clean reboot/poweroff, persistent files and host key across process relaunch, fresh-disk identity")


if __name__ == "__main__":
    main()
