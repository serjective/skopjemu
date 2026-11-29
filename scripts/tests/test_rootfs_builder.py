#!/usr/bin/env python3
import base64
import io
from pathlib import Path
import struct
import tarfile
import tempfile
import unittest

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_linux_rootfs import archive_inputs, build_image, needed_libraries, public_key


def elf_fixture(dependency=None):
    # Independent ELF64/AArch64 headers; these fixtures describe dependencies
    # only and deliberately contain no runnable instruction stream.
    header_bytes, program_header_bytes = 64, 56
    data = bytearray(header_bytes)
    data[:7] = b"\x7fELF\x02\x01\x01"  # ELF64, little endian, current version.
    struct.pack_into("<H", data, 18, 183)  # EM_AARCH64 in e_machine.
    struct.pack_into("<Q", data, 32, header_bytes)  # e_phoff.
    struct.pack_into("<HH", data, 54, program_header_bytes, 0 if dependency is None else 2)
    if dependency is not None:
        dynamic_offset = header_bytes + 2 * program_header_bytes
        dynamic_bytes = 4 * 16  # Four Elf64_Dyn tag/value pairs.
        strings_offset = dynamic_offset + dynamic_bytes
        strings = b"\0" + dependency.encode() + b"\0"
        virtual_base = 0x400000  # Deliberately different from file offsets.
        total_bytes = strings_offset + len(strings)
        # PT_LOAD=1 and PF_R=4; PT_DYNAMIC=2 maps the dependency table.
        data.extend(struct.pack("<II6Q", 1, 4, 0, virtual_base, 0, total_bytes, total_bytes, 1))
        data.extend(struct.pack("<II6Q", 2, 4, dynamic_offset, virtual_base + dynamic_offset,
                                0, dynamic_bytes, dynamic_bytes, 8))
        # DT_NEEDED=1, DT_STRTAB=5, DT_STRSZ=10, DT_NULL=0 (ELF gABI).
        data.extend(struct.pack("<8Q", 1, 1, 5, virtual_base + strings_offset, 10, len(strings), 0, 0))
        data.extend(strings)
    return bytes(data)


# A syntactically valid public key used only to inspect packaging. No matching
# private key is provided or used for guest authentication.
PUBLIC = b"ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(32)) + b" fixture\n"


class RootfsBuilderTests(unittest.TestCase):
    def test_archive_ownership_and_identity(self):
        binary = elf_fixture()
        first, hashes = archive_inputs(binary, binary, binary, None, {}, PUBLIC)
        second, _ = archive_inputs(binary, binary, binary, None, {}, PUBLIC)
        self.assertEqual(first, second)
        with tarfile.open(fileobj=io.BytesIO(first)) as archive:
            for entry in archive.getmembers():
                self.assertEqual((entry.uid, entry.gid), (0, 0))
            self.assertEqual(archive.getmember("root/.ssh").mode, 0o700)
            self.assertEqual(archive.getmember("root/.ssh/authorized_keys").mode, 0o600)
            self.assertEqual(archive.getmember("tmp").mode, 0o1777)
            console = archive.getmember("dev/console")
            self.assertTrue(console.ischr())
            self.assertEqual((console.devmajor, console.devminor), (5, 1))
            self.assertEqual(archive.getmember("sbin/init").linkname, "/bin/busybox")
            self.assertNotIn("etc/dropbear/dropbear_ed25519_host_key", archive.getnames())
            self.assertNotIn("root/.ssh/id_ed25519", archive.getnames())
        self.assertIn("etc/init.d/rcS", hashes)

    def test_dependency_uses_virtual_address_and_rejects_missing_library(self):
        binary = elf_fixture("libabsent.so")
        self.assertEqual(needed_libraries(binary), ["libabsent.so"])
        with self.assertRaisesRegex(ValueError, "missing --library for libabsent.so"):
            archive_inputs(binary, binary, binary, None, {}, PUBLIC)
        with self.assertRaises(ValueError):
            needed_libraries(binary[:-1])

    def test_rejects_wrong_architecture_and_unsafe_library_destination(self):
        binary = elf_fixture()
        wrong_arch = bytearray(binary)
        struct.pack_into("<H", wrong_arch, 18, 62)  # EM_X86_64, not AArch64.
        with self.assertRaisesRegex(ValueError, "AArch64"):
            archive_inputs(wrong_arch, binary, binary, None, {}, PUBLIC)
        for path in ("/lib/a.so", "lib/../etc/passwd", "etc/passwd"):
            with self.assertRaisesRegex(ValueError, "destinations"):
                archive_inputs(binary, binary, binary, None, {path: binary}, PUBLIC)

    def test_rejects_private_or_multiple_keys(self):
        for data in (b"-----BEGIN OPENSSH PRIVATE KEY-----\n", PUBLIC + PUBLIC,
                     b"ssh-ed25519 YWJj\n", b"command=bad " + PUBLIC):
            with self.assertRaises(ValueError):
                public_key(data)

    def test_output_collision_does_not_run_formatter(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "root.raw"
            output.write_bytes(b"existing guest data")
            with self.assertRaises(FileExistsError):
                build_image(b"", {}, output, Path("/nonexistent/mke2fs"))
            self.assertEqual(output.read_bytes(), b"existing guest data")
            output.unlink()
            output.symlink_to("missing-target")
            with self.assertRaises(FileExistsError):
                build_image(b"", {}, output, Path("/nonexistent/mke2fs"))
            self.assertTrue(output.is_symlink())


if __name__ == "__main__":
    unittest.main()
