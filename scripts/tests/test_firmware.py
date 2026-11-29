#!/usr/bin/env python3
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_uefi import verify_build_paths

ROOT = Path(__file__).resolve().parents[2]
# Builder sources used by firmware/firmware.py for pinned inputs and paths,
# at the same repository-relative folder in the disposable copy.
FIRMWARE_BUILDERS = Path("scripts/firmware")
BUILDER_SCRIPTS = ("build_uefi.py", "build_powerpc_firmware.py", "uefi_logo.m")
# Independent of build_uefi.FLASH_BANK_BYTES: the Arm virt platform maps two
# 64-MiB pflash banks, and --firmware/--uefi-vars require that size.
ARMVIRT_BANK_BYTES = 64 * 1024 * 1024
EDK2_VARIANTS = ("armvirt", "armvirt-secure", "armvirt-secure-2880x1800")


def run_verifier(tree, *arguments):
    return subprocess.run([sys.executable, str(tree / "firmware/firmware.py"), *arguments],
                          capture_output=True, text=True, timeout=120)


def copy_tree(destination):
    (destination / FIRMWARE_BUILDERS).mkdir(parents=True)
    for name in BUILDER_SCRIPTS:
        shutil.copyfile(ROOT / FIRMWARE_BUILDERS / name, destination / FIRMWARE_BUILDERS / name)
    (destination / "assets").mkdir()
    shutil.copyfile(ROOT / "assets/skopjemu.png", destination / "assets/skopjemu.png")
    shutil.copytree(ROOT / "firmware", destination / "firmware")
    return destination


def flip_first_byte(path):
    data = bytearray(path.read_bytes())
    data[0] ^= 0xff
    path.write_bytes(bytes(data))


def append_line(path):
    with path.open("a") as stream:
        stream.write("+edited without rebuilding the image\n")


def expect_failure(scratch, name, damage, *messages):
    tree = copy_tree(scratch / name)
    damage(tree / "firmware")
    result = run_verifier(tree, "verify")
    assert result.returncode == 1, (name, result)
    for message in messages:
        assert message in result.stderr, (name, message, result.stderr)


def main():
    with tempfile.TemporaryDirectory(prefix="skopjemu-firmware-paths-") as temporary:
        workspace = Path(temporary)
        modules = workspace / "AARCH64"
        nested = modules / "SecurityPkg"
        nested.mkdir(parents=True)
        try:
            verify_build_paths(modules, workspace)
        except SystemExit as error:
            assert "no firmware modules found" in str(error)
        else:
            raise AssertionError("empty module directory passed build-path validation")
        module = nested / "driver.efi"
        module.write_bytes(b"MZ\0Driver.dll\0./MdePkg/Library/BaseLib/SafeString.c\0")
        assert verify_build_paths(modules, workspace) == 1
        for prefix in (str(workspace), "/Users/build-fixture", "/home/build-fixture", "C:\\Users\\build-fixture"):
            for encoding in ("utf-8", "utf-16-le"):
                module.write_bytes((prefix + "/source.c").encode(encoding))
                try:
                    verify_build_paths(modules, workspace)
                except SystemExit as error:
                    assert "host build path remains" in str(error)
                else:
                    raise AssertionError((prefix, encoding))
    result = run_verifier(ROOT, "verify")
    assert result.returncode == 0, result
    with tempfile.TemporaryDirectory(prefix="skopjemu-firmware-") as temporary:
        scratch = Path(temporary)
        pristine = copy_tree(scratch / "pristine")
        assert run_verifier(pristine, "verify").returncode == 0
        (pristine / "firmware/.DS_Store").write_bytes(b'Finder folder metadata')
        assert run_verifier(pristine, "verify").returncode == 0

        expect_failure(scratch, "image", lambda f: flip_first_byte(f / "edk2/armvirt/QEMU_EFI.fd"),
                       "edk2/armvirt/QEMU_EFI.fd: SHA-256 differs from manifest",
                       "edk2/armvirt/QEMU_EFI.fd: padded bank differs from manifest")
        # Every variant applies the display patch, so all three must be rebuilt.
        expect_failure(scratch, "edk2-patch", lambda f: append_line(f / "edk2/patches/edk2-ramfb-modes.patch"),
                       *[f"edk2/{variant}: built without the current ramfb-modes patch" for variant in EDK2_VARIANTS])
        expect_failure(scratch, "edk2-build-paths", lambda f: append_line(f / "edk2/patches/edk2-build-paths.patch"),
                       *[f"edk2/{variant}: built without the current build-path patch" for variant in EDK2_VARIANTS])
        def add_host_path(firmware):
            image = firmware / "edk2/armvirt/QEMU_EFI.fd"
            with image.open("ab") as stream:
                stream.write(b"/Users/build-fixture/source.c\0")
        expect_failure(scratch, "edk2-host-path", add_host_path,
                       "edk2/armvirt/QEMU_EFI.fd: contains a host home-directory path")
        expect_failure(scratch, "logo-artwork", lambda f: flip_first_byte(f.parent / "assets/skopjemu.png"),
                       *[f"edk2/{variant}: built without the current logo artwork/converter" for variant in EDK2_VARIANTS])
        expect_failure(scratch, "logo-converter", lambda f: append_line(f.parent / FIRMWARE_BUILDERS / "uefi_logo.m"),
                       *[f"edk2/{variant}: built without the current logo artwork/converter" for variant in EDK2_VARIANTS])
        # Only the TPM variants apply the CRB discovery patch.
        def crb_patch_changed(firmware):
            append_line(firmware / "edk2/patches/edk2-crb.patch")
        expect_failure(scratch, "crb-patch", crb_patch_changed,
                       "edk2/armvirt-secure: CRB patch does not match the TPM profile",
                       "edk2/armvirt-secure-2880x1800: CRB patch does not match the TPM profile")
        crb_result = run_verifier(scratch / "crb-patch", "verify")
        assert "edk2/armvirt: CRB" not in crb_result.stderr, crb_result.stderr
        expect_failure(scratch, "openbios-patch",
                       lambda f: append_line(f / "openbios/patches/openbios-hfs-filetype.patch"),
                       "openbios: built without the current openbios-hfs-filetype.patch")
        expect_failure(scratch, "seabios", lambda f: flip_first_byte(f / "seabios/bios-256k.bin"),
                       "seabios/bios-256k.bin: contents differ from manifest")
        expect_failure(scratch, "licence", lambda f: (f / "edk2/licenses/openssl-LICENSE").unlink(),
                       "missing firmware/edk2/licenses/openssl-LICENSE")
        expect_failure(scratch, "stray", lambda f: (f / "seabios/extra.bin").write_bytes(b"\0"),
                       "unverified file: firmware/seabios/extra.bin")

        prepared = scratch / "prepared"
        result = run_verifier(pristine, "prepare", "--output", str(prepared), "--variant", "armvirt")
        assert result.returncode == 0 and result.stdout.count(": written") == 2, result
        variant = pristine / "firmware/edk2/armvirt"
        manifest = json.loads((variant / "manifest.json").read_text())
        for volume, bank, key in (("QEMU_EFI.fd", "code.fd", "code_sha256"),
                                  ("QEMU_VARS.fd", "vars-template.fd", "variables_sha256")):
            raw = (variant / volume).read_bytes()
            padded = (prepared / "edk2/armvirt" / bank).read_bytes()
            assert len(padded) == ARMVIRT_BANK_BYTES, (bank, len(padded))
            assert padded[:len(raw)] == raw and padded[len(raw):] == b"\xff" * (ARMVIRT_BANK_BYTES - len(raw))
            assert hashlib.sha256(padded).hexdigest() == manifest[key], bank
        assert not (prepared / "edk2/armvirt-secure").exists()
        repeat = run_verifier(pristine, "prepare", "--output", str(prepared), "--variant", "armvirt")
        assert repeat.returncode == 0 and repeat.stdout.count(": current") == 2, repeat
    print("Firmware inventory, tamper detection and ArmVirt bank padding passed")


if __name__ == "__main__":
    main()
