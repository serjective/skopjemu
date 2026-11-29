#!/usr/bin/env python3
"""Exercise the published VM manager via its CLI, child processes and monitor."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import unittest

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_linux import Guest, ROOT
from test_pc_monitor import echo_bios

LEGACY = [sys.executable, str(ROOT / "scripts/vm/vm.py")]


class ManagerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="mg-", dir=ROOT / "build")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.profile = self.root / "test.json"
        for name in ("emu", "tpm-bin"):
            shutil.copyfile(ROOT / "tests/fixtures/launcher_process.py", self.root / name)
            (self.root / name).chmod(0o700)
        for name in ("code.fd", "vars.fd", "disk.raw", "installer.iso", "data.iso", "shell.cpio",
                     "Image", "pc rom.bin", "vga rom.bin", "éfi 🐧.store"):
            (self.root / name).write_bytes(bytes(512))  # One logical disk sector serves as dummy input.
        (self.root / "bundle").mkdir()
        (self.root / "tpm").mkdir()
        self.events = self.root / "events"
        self.environment = dict(os.environ, SK_LAUNCH_TEST_EVENTS=str(self.events))
        self.arm = {
            "version": 1, "name": "Arm VM", "machine": "virt-aarch64-v2", "binary": "emu",
            "cpu": {"count": 4, "pmu": "cycles"}, "memory_mib": 4096,
            "firmware": {"code": "code.fd", "variables": "vars.fd"},
            "disk": {"path": "disk.raw", "interface": "nvme", "mode": "persistent"},
            "display": {"backend": "cocoa", "adapter": "ramfb", "pointer": "absolute"},
            "network": {"mode": "user"}, "usb": True,
            "tpm": {"backend": "swtpm", "binary": "tpm-bin", "state": "tpm"},
            "runtime": {"directory": "runs"}, "media": {"installer": "installer.iso"},
        }
        self.save(self.arm)

    def save(self, data):
        self.profile.write_text(json.dumps(data), encoding="utf-8")

    def invoke(self, *args, launcher=None, payload=b"", env=None, cwd=None, timeout=15):
        command = [*(launcher or [str(self.manager)]), *map(str, args)]
        return subprocess.run(command,
                              input=payload, capture_output=True, cwd=cwd or self.root,
                              env=self.environment | (env or {}), timeout=timeout)

    def success(self, *args, **kwargs):
        result = self.invoke(*args, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        return result.stdout

    def plan(self, *args, **kwargs):
        return json.loads(self.success(*args, **kwargs))

    def test_legacy_preview_parity(self):
        self.arm["usb_disk"] = {"path": "data.iso", "format": "raw"}
        self.arm["network"] = {
            "mode": "user", "device": "usb-net", "mac": "02:11:22:33:44:55",
            "forwards": ["tcp::2222-:22"],
            "settings": {"dnssearch": ["foo.example", "bar.example"], "host-loopback": False},
        }
        self.arm["shares"] = [{"tag": "shared", "path": "bundle", "mode": "persistent"}]
        self.save(self.arm)
        apple = {
            "version": 1, "name": "Apple VM", "machine": "apple-virt", "binary": "emu",
            "boot": {"efi_variables": "éfi 🐧.store"}, "cpu": {"count": 2},
            "disk": {"path": "disk.raw", "mode": "ephemeral", "transport": "nbd"},
            "network": {"mode": "dgram", "local": "/tmp/mg-a", "remote": "/tmp/mg-b",
                        "mac": "02:11:22:33:44:55"},
            "display": {"backend": "cocoa", "resolution": "1920x1080"},
            "runtime": {"directory": "runs"}, "media": {"installer": "installer.iso", "cdrom": "data.iso"},
        }
        for suffix in [".save", ".ram", ".vzstate"]:
            (self.root / f"checkpoint{suffix}").write_bytes(b"checkpoint fixture")
        for data in [self.arm, apple]:
            self.save(data)
            for command in [
                ("check", self.profile),
                ("install", self.profile, "--dry-run", "--net", "none"),
                ("resume", self.profile, "checkpoint", "--dry-run", "--no-cdrom", "--net", "none"),
            ]:
                with self.subTest(machine=data["machine"], action=command[0]):
                    if command[0] == "resume" and "shares" in data:
                        self.save({key: value for key, value in data.items() if key != "shares"})
                    old = self.plan(*command, launcher=LEGACY)
                    new = self.plan(*command)
                    for key in ("profile", "command", "lock", "runtime", "tpm_state", "final_screenshot"):
                        self.assertEqual(new[key], old[key], key)
        self.assertFalse((self.root / "runs").exists())
        self.assertFalse(self.events.exists())

    def test_validation(self):
        self.profile.write_text('{"machine":"apple-virt","machine":"apple-virt"}')
        self.assertIn(b"duplicate JSON field", self.invoke("check", self.profile).stderr)

        self.profile.write_text(json.dumps(self.arm).replace('"mode": "user"', '"mode": "none", "mode": "user"'))
        self.assertIn(b"duplicate JSON field", self.invoke("check", self.profile, "--net=none").stderr)

        self.arm["network"]["unexpected"] = ""
        self.save(self.arm)
        self.assertIn(b"network.unexpected", self.invoke("check", self.profile).stderr)
        del self.arm["network"]["unexpected"]

        self.arm["version"] = 2
        self.save(self.arm)
        self.assertIn(b"version", self.invoke("check", self.profile).stderr)
        self.arm["version"] = 1

        alias = self.root / "vars-alias.fd"
        os.link(self.root / "vars.fd", alias)
        self.arm["disk"]["path"] = alias.name
        self.save(self.arm)
        self.assertIn(b"alias", self.invoke("check", self.profile).stderr)

    def test_saved_profile_boot_sources(self):
        arm_v1 = self.arm | {
            "machine": "virt-aarch64-v1", "cpu": {"count": 1, "pmu": "none"},
            "memory_mib": 512, "usb": False, "tpm": None, "disk": None, "media": {},
        }
        boot_cases = [
            (arm_v1, {"--firmware": "code.fd", "--uefi-vars": "vars.fd"}),
            (self.arm, {"--firmware": "code.fd", "--uefi-vars": "vars.fd"}),
            ({"machine": "apple-virt", "boot": {"efi_variables": "éfi 🐧.store"}},
             {"--efi-vars": "éfi 🐧.store"}),
            ({"machine": "apple-virt", "boot": {"kernel": "Image", "initrd": "shell.cpio"}},
             {"--kernel": "Image", "--initrd": "shell.cpio"}),
            ({"machine": "apple-virt", "boot": {"macos_bundle": "bundle"}},
             {"--macos-bundle": "bundle"}),
            ({"machine": "pc-x86-v1", "boot": {"bios": "pc rom.bin", "vga_bios": "vga rom.bin"}},
             {"--bios": "pc rom.bin", "--vga-bios": "vga rom.bin"}),
            ({"machine": "pc-x86-v1", "boot": {"kernel": "Image", "append": "console=ttyS0"}},
             {"--kernel": "Image"}),
        ]
        common = {"version": 1, "binary": "emu", "name": 'José "test" 🐧',
                  "runtime": {"directory": "runs"}}
        for settings, paths in boot_cases:
            with self.subTest(machine=settings["machine"], boot=paths):
                self.save(common | settings)
                saved = self.profile.read_bytes()
                preview = self.plan("check", self.profile, cwd="/")
                self.assertEqual(preview["name"], settings.get("name", common["name"]))
                command = preview["command"]
                for flag, path in paths.items():
                    self.assertEqual(command[command.index(flag) + 1], str(self.root / path))
                self.assertEqual(self.profile.read_bytes(), saved)
        self.assertFalse((self.root / "runs").exists())

    def test_create_is_not_a_command(self):
        destination = self.root / "new.json"
        result = self.invoke("create", destination)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(b"unknown command", result.stderr)
        self.assertNotIn(b"skopjemu-mgnt create", self.success("--help"))
        self.assertFalse(destination.exists())

    def test_check_resolves_binary_locator(self):
        link = self.root / "published-emu"
        link.symlink_to("emu")
        self.save({
            "version": 1, "name": "PC", "machine": "pc-x86-v1", "binary": link.name,
            "boot": {"bios": "pc rom.bin"}, "runtime": {"directory": "runs"},
        })
        self.assertEqual(self.plan("check", self.profile)["command"][0], str(self.root / "emu"))
        link.unlink()
        link.symlink_to("tpm-bin")
        self.assertEqual(self.plan("check", self.profile)["command"][0], str(self.root / "tpm-bin"))

    def test_streams_and_results(self):
        payload = bytes(range(256)) * 8
        result = self.invoke("run", self.profile, payload=payload, env={"SK_LAUNCH_TEST_GUEST": "exit7"})
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout, payload)
        self.assertIn(b"guest diagnostic", result.stderr)
        self.assertEqual(self.events.read_text().splitlines(), ["tpm-start", "guest-start", "guest-stop", "tpm-stop"])
        run, = (self.root / "runs").glob("run-*")
        self.assertEqual(json.loads((run / "result.json").read_bytes())["guest_exit_code"], 7)
        self.assertTrue((run / "swtpm.log").is_file())
        self.assertEqual(list((self.root / "tpm").iterdir()), [self.root / "tpm/.skopjemu.lock"])

    def test_process_lock_interoperability_and_signal(self):
        for owner, contender in [([str(self.manager)], LEGACY), (LEGACY, [str(self.manager)])]:
            process = subprocess.Popen([*owner, "run", str(self.profile)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       env=self.environment | {"SK_LAUNCH_TEST_GUEST": "hold"})
            try:
                self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                self.assertEqual(process.stdout.readline(), b"READY\n")
                result = self.invoke("run", self.profile, launcher=contender)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b"already in use", result.stderr)
                self.arm["runtime"]["directory"] = "alternate-runs"
                self.save(self.arm)
                result = self.invoke("run", self.profile, launcher=contender)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b".skopjemu.lock", result.stderr)
            finally:
                self.arm["runtime"]["directory"] = "runs"
                self.save(self.arm)
                process.terminate()
                _, errors = process.communicate(timeout=8)
            self.assertEqual(process.returncode, 143, errors)
        self.assertEqual(self.events.read_text().splitlines(),
                         ["tpm-start", "guest-start", "guest-stop", "tpm-stop"] * 2)

    def test_startup_and_sidecar_failure_cleanup(self):
        with (self.root / "vars.fd").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn(b"guest file is already in use", self.invoke("run", self.profile).stderr)
        self.assertFalse(self.events.exists())

        external = self.root / "tpm/ctrl"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(external))
            listener.listen()
            self.assertIn(b"external TPM", self.invoke("run", self.profile).stderr)
            self.assertTrue(external.is_socket())
            self.assertFalse(self.events.exists())
        external.unlink()

        for mode in ("partial", "dies"):
            result = self.invoke("run", self.profile, env={"SK_LAUNCH_TEST_TPM": mode, "SK_LAUNCH_TEST_GUEST": "hold"})
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse((self.root / "tpm/data").exists())
            self.assertFalse(external.exists())
        self.assertIn(b"TPM exited while", result.stderr)

    def test_stale_tpm_socket_kind(self):
        endpoint = self.root / "tpm/ctrl"
        data = self.root / "tpm/data"
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(data))

        os.mkfifo(endpoint)
        result = self.invoke("run", self.profile)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"non-socket TPM endpoint", result.stderr)
        self.assertTrue(endpoint.is_fifo())
        self.assertTrue(data.is_socket())
        self.assertFalse(self.events.exists())
        endpoint.unlink()

        endpoint.symlink_to(data.name)
        result = self.invoke("run", self.profile)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"non-socket TPM endpoint", result.stderr)
        self.assertTrue(endpoint.is_symlink())
        self.assertTrue(data.is_socket())
        self.assertFalse(self.events.exists())
        endpoint.unlink()

        self.success("run", self.profile)
        self.assertFalse(data.exists())
        self.assertFalse(endpoint.exists())

    def test_terminal_after_guest_crash(self):
        master, slave = pty.openpty()
        try:
            before = termios.tcgetattr(slave)
            result = subprocess.run([str(self.manager), "run", str(self.profile)], stdin=slave, capture_output=True,
                                    env=self.environment | {"SK_LAUNCH_TEST_GUEST": "tty-crash"}, timeout=10)
            self.assertEqual(result.returncode, 137, result.stderr)
            after = termios.tcgetattr(slave)
            # Darwin may set PENDIN when cooked input is restored.
            before[3] &= ~termios.PENDIN
            after[3] &= ~termios.PENDIN
            self.assertEqual(after, before)
        finally:
            os.close(master)
            os.close(slave)

    def test_pc_folder_profile_and_live_cd_sources(self):
        rom = self.root / "media-rom.bin"
        echo_bios(rom)
        folder = self.root / "folder files"
        folder.mkdir()
        (folder / "readme.txt").write_text("folder CD")
        iso = self.root / "blocks.iso"
        iso.write_bytes(b"X" * 2048)
        for index, binary in enumerate(self.pc_binaries):
            profile = self.root / f"media-{index}.json"
            target = self.root / f"media-control-{index}"
            data = {"version": 1, "name": "Media", "machine": "pc-x86-v1", "binary": str(binary),
                    "boot": {"bios": rom.name}, "memory_mib": 16, "monitor": target.name,
                    "runtime": {"directory": f"media-{index}.runs"},
                    "folder_drive": {"path": folder.name, "media": "cdrom"}}
            profile.write_text(json.dumps(data))
            command = self.plan("check", profile)["command"]
            self.assertEqual(command[command.index("--folder-drive") + 1], str(folder))
            self.assertEqual(command[command.index("--folder-media") + 1], "cdrom")
            guest = Guest([str(self.manager), "run", str(profile)])
            try:
                guest.expect(b"R")
                status = self.plan("monitor", target, "cdrom.status")["cdrom"]
                self.assertEqual(status["source"]["kind"], "folder")
                self.assertTrue(status["loaded"])
                for path, kind in ((iso, "image"), (folder, "folder"), (iso, "image")):
                    self.assertTrue(self.plan("monitor", target, "cdrom.replace", path, kind)["completed"])
                    status = self.plan("monitor", target, "cdrom.status")["cdrom"]
                    self.assertEqual(status["source"]["kind"], kind)
                    self.assertEqual(status["source"]["path"], str(path))
                failed = self.invoke("monitor", target, "cdrom.replace", self.root / "missing.iso")
                self.assertNotEqual(failed.returncode, 0)
                self.assertEqual(self.plan("monitor", target, "cdrom.status")["cdrom"]["source"]["path"], str(iso))
                self.assertTrue(self.plan("monitor", target, "cdrom.eject")["completed"])
                self.assertFalse(self.plan("monitor", target, "cdrom.status")["cdrom"]["loaded"])
                self.assertTrue(self.plan("monitor", target, "cdrom.insert", folder, "folder")["completed"])
                self.plan("monitor", target, "reset")
                self.assertEqual(self.plan("monitor", target, "cdrom.status")["cdrom"]["source"]["kind"], "folder")
                self.plan("monitor", target, "quit")
                guest.finish()
            finally:
                guest.close()
                for stream in (guest.process.stdin, guest.process.stdout, guest.process.stderr):
                    stream.close()
            data["media"] = {"cdrom": iso.name}
            profile.write_text(json.dumps(data))
            self.assertNotEqual(self.invoke("check", profile).returncode, 0)

    def test_pc_bios_and_monitor(self):
        rom = self.root / "pc rom.bin"
        echo_bios(rom)
        for index, binary in enumerate(self.pc_binaries):
            target = self.root / f"control-{index}"
            profile = self.root / f"pc-{index}.json"
            with self.subTest(binary=binary):
                profile.write_text(json.dumps({
                    "version": 1, "name": "PC BIOS", "machine": "pc-x86-v1", "binary": str(binary),
                    "boot": {"bios": rom.name}, "memory_mib": 16, "monitor": target.name,
                    "media": {"installer": "installer.iso"},
                    "runtime": {"directory": f"pc-{index}.runs"},
                }), encoding="utf-8")
                normal = self.plan("check", profile)["command"]
                self.assertNotIn("--cdrom", normal)
                install = self.plan("install", profile, "--dry-run")["command"]
                self.assertEqual(install[install.index("--boot") + 1], "cdrom")
                guest = Guest([str(self.manager), "run", str(profile)])
                try:
                    guest.expect(b"R")
                    self.assertEqual(self.plan("monitor", profile, "status")["state"], "running")
                    self.assertIn(b"unavailable", self.invoke("monitor", target, "suspend", "pc-saved").stderr)
                    self.plan("monitor", target, "pause")
                    self.assertEqual(self.plan("monitor", target, "status")["state"], "paused")
                    old_epoch = self.plan("monitor", target, "status")["epoch"]
                    self.plan("monitor", target, "reset")
                    self.assertGreater(self.plan("monitor", target, "status")["epoch"], old_epoch)
                    self.plan("monitor", profile, "resume")
                    self.assertTrue(self.plan("monitor", target, "quit")["accepted"])
                    guest.finish()
                finally:
                    guest.close()
                    for stream in (guest.process.stdin, guest.process.stdout, guest.process.stderr):
                        stream.close()
                self.assertFalse(target.exists())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--x86", type=Path, required=True)
    parser.add_argument("--x64", type=Path, required=True)
    arguments, unittest_arguments = parser.parse_known_args()
    ManagerTests.manager = arguments.binary.resolve()
    ManagerTests.pc_binaries = (arguments.x86.resolve(), arguments.x64.resolve())
    unittest.main(argv=[sys.argv[0], *unittest_arguments])
