#!/usr/bin/env python3
import hashlib
import io
import struct
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_desktop import (DEFAULT_LOCK, desktop_archive, load_lock,
                                 read_archive, resolve_file, validate_entries, verify_package)
from test_rootfs_builder import PUBLIC, elf_fixture
from build_guest_agent_fixture import dependencies


def archive(rows):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as result:
        for name, kind, value in rows:
            entry = tarfile.TarInfo(name)
            entry.type, entry.mode = kind, 0o755
            payload = value if kind == tarfile.REGTYPE else b""
            entry.size = len(payload)
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                entry.linkname = value
            result.addfile(entry, io.BytesIO(payload))
    return output.getvalue()


class DesktopBuilderTests(unittest.TestCase):
    def test_compiler_hard_links_are_confined_and_flattened_only_when_requested(self):
        payload = archive([('bin/tool', tarfile.REGTYPE, b'program'),
                           ('bin/alias', tarfile.LNKTYPE, 'bin/tool')])
        with self.assertRaisesRegex(ValueError, 'unsupported archive entry'):
            read_archive(payload, apk=True)
        entries = read_archive(payload, apk=True, allow_hardlinks=True)
        self.assertTrue(entries['bin/alias'][0].isfile())
        self.assertEqual(entries['bin/alias'][1], b'program')
        for target in ('../outside', '/absolute', 'missing', 'bin/alias'):
            with self.assertRaises(ValueError):
                read_archive(archive([('bin/alias', tarfile.LNKTYPE, target)]), allow_hardlinks=True)
    def test_lock_and_tampered_package(self):
        lock = load_lock(DEFAULT_LOCK)
        self.assertGreater(len(lock["packages"]), 0)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "package.apk"
            path.write_bytes(b"payload")
            package = {"bytes": 7, "sha256": hashlib.sha256(b"payload").hexdigest()}
            verify_package(path, package)
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "does not match lock"):
                verify_package(path, package)

    def test_paths_links_and_parent_directories(self):
        for name in ("../escape", "/absolute", "usr/../escape"):
            with self.assertRaisesRegex(ValueError, "unsafe archive path"):
                read_archive(archive([(name, tarfile.REGTYPE, b"data")]))
        entries = read_archive(archive([
            ("usr", tarfile.DIRTYPE, b""),
            ("usr/lib", tarfile.SYMTYPE, "../../outside"),
        ]))
        with self.assertRaises(ValueError):
            validate_entries(entries)
        entries = read_archive(archive([
            ("a", tarfile.SYMTYPE, "b"), ("b", tarfile.SYMTYPE, "a"),
        ]))
        with self.assertRaisesRegex(ValueError, "cycle"):
            resolve_file(entries, "a")
        entries = read_archive(archive([
            ("usr", tarfile.SYMTYPE, "/other"), ("usr/file", tarfile.REGTYPE, b"data"),
        ]))
        with self.assertRaisesRegex(ValueError, "real directory"):
            validate_entries(entries)

    def test_missing_elf_dependency(self):
        entries = read_archive(archive([
            ("bin", tarfile.DIRTYPE, b""),
            ("bin/app", tarfile.REGTYPE, elf_fixture("libabsent.so")),
        ]))
        with self.assertRaisesRegex(ValueError, "missing ELF dependency"):
            validate_entries(entries)

    def test_agent_library_paths_require_an_exact_opt_in_without_dependencies(self):
        # Reuse the independent ELF64 fixture's string table, changing its
        # DT_NEEDED entry into DT_RPATH=15 or DT_RUNPATH=29 (ELF gABI).
        dynamic_offset = 64 + 2 * 56  # ELF64 header and two program headers.
        for tag in (15, 29):
            binary = bytearray(elf_fixture("/usr/lib/llvm20"))
            struct.pack_into("<Q", binary, dynamic_offset, tag)
            with self.assertRaisesRegex(ValueError, "custom library search paths"):
                dependencies(binary, "aarch64")
            self.assertEqual(dependencies(binary, "aarch64", allowed_runpaths=("/usr/lib/llvm20",)), [])
            with self.assertRaisesRegex(ValueError, "unapproved library search path"):
                dependencies(binary, "aarch64", allowed_runpaths=("/usr/lib",))

    def test_offline_assembly_is_deterministic_and_preserves_recovery(self):
        binary = elf_fixture()
        payload = archive([
            (".PKGINFO", tarfile.REGTYPE, b"not a guest file"),
            (".post-install", tarfile.REGTYPE, b"exit 99"),
            *((directory, tarfile.DIRTYPE, b"") for directory in
              ("bin", "lib", "usr", "usr/bin", "usr/sbin")),
            *((name, tarfile.REGTYPE, binary) for name in
              ("bin/busybox", "lib/ld-musl-aarch64.so.1", "usr/bin/dropbearkey", "usr/sbin/dropbear")),
        ])
        package = {"name": "fixture", "version": "1", "bytes": len(payload),
                   "sha256": hashlib.sha256(payload).hexdigest()}
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            (cache / "fixture-1.apk").write_bytes(payload)
            # Prove the build path cannot quietly fetch missing inputs.
            with patch("build_linux_desktop.urlopen", side_effect=AssertionError("network in build")):
                first, hashes = desktop_archive({"packages": [package]}, cache, PUBLIC)
                second, _ = desktop_archive({"packages": [package]}, cache, PUBLIC)
        self.assertEqual(first, second)
        entries = read_archive(first)
        self.assertNotIn(".post-install", entries)
        self.assertNotIn("etc/dropbear/dropbear_ed25519_host_key", entries)
        self.assertIn(b"ttyAMA0::respawn", entries["etc/inittab"][1])
        self.assertIn(b"tty1::once", entries["etc/inittab"][1])
        self.assertIn(b"/etc/init.d/stop-desktop\nkillall dropbear", entries["etc/init.d/rcK"][1])
        self.assertEqual(entries["root/.ssh/authorized_keys"][0].mode, 0o600)
        self.assertIn("etc/X11/skopjemu.conf", hashes)


if __name__ == "__main__":
    unittest.main()
