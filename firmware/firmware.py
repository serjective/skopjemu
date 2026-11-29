#!/usr/bin/env python3
"""Verify the committed firmware in firmware/ and prepare it for launch.

verify   Check every committed image against the manifest written by the tool
         that produced it, and check that build manifests match the current
         patches and logo inputs. Files with no manifest entry are rejected.
prepare  Pad the committed EDK II volumes into the 64-MiB ArmVirt flash banks
         that --firmware and --uefi-vars require (default: build/firmware/).

Run it as python3 firmware/firmware.py. See firmware/README.md for provenance
and rebuild instructions.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

VERIFIER = Path(__file__).resolve()  # this script, itself part of the inventory
ROOT = VERIFIER.parents[1]
FIRMWARE = ROOT / "firmware"
# The builders own the pinned sources, patch locations and flash-bank size;
# import them from scripts/firmware/ rather than duplicating those definitions here.
sys.path.insert(0, str(ROOT / "scripts/firmware"))
import build_powerpc_firmware  # noqa: E402
import build_uefi  # noqa: E402

DEFAULT_PREPARED = ROOT / "build/firmware"
EDK2_VARIANTS = ("armvirt", "armvirt-secure", "armvirt-secure-2880x1800")
EDK2_LICENSES = ("edk2-License.txt", "openssl-LICENSE", "brotli-LICENSE")
EDK2_CODE_VOLUME = "QEMU_EFI.fd"  # EDK II's unpadded code flash volume
EDK2_VARIABLE_VOLUME = "QEMU_VARS.fd"  # EDK II's unpadded variable-store volume
# Names prepare writes; they match build_uefi.py's padded outputs.
PREPARED_CODE = "code.fd"
PREPARED_VARIABLES = "vars-template.fd"
PREPARED_FILE_MODE = 0o644  # owner read/write, others read
# NOR flash reads erased cells as all ones; the unused bank tail is erased flash.
ERASED_FLASH_BYTE = b"\xff"
# Extracted images and source rebuilds use the same manifest fields
# for image sizes and SHA-256 hashes.
QEMU_PREBUILT_PROJECTS = ("seabios", "qemu-macdrivers")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def padded_bank(volume):
    data = volume.read_bytes()
    if len(data) > build_uefi.FLASH_BANK_BYTES:
        raise ValueError(f"{volume} exceeds the {build_uefi.FLASH_BANK_BYTES}-byte flash bank")
    return data + ERASED_FLASH_BYTE * (build_uefi.FLASH_BANK_BYTES - len(data))


class Checker:

    def __init__(self):
        self.failures = []
        self.accounted = set()

    def expect(self, condition, message):
        if not condition:
            self.failures.append(message)
        return condition

    def file(self, path):
        self.accounted.add(path.resolve())
        return self.expect(path.is_file(), f"missing {path.relative_to(ROOT)}")

    def manifest(self, directory):
        path = directory / "manifest.json"
        if not self.file(path):
            return None
        return json.loads(path.read_text())


def verify_edk2(check):
    # EDK II, plus the OpenSSL and Brotli submodule sources it links.
    for name in EDK2_LICENSES:
        check.file(FIRMWARE / "edk2/licenses" / name)
    patches = build_uefi.PATCH_DIRECTORY
    patch_hashes = {}
    for name in ("edk2-virtual-timer.patch", "edk2-mmu-ordering.patch",
                 "edk2-ramfb-modes.patch", "edk2-crb.patch", "edk2-build-paths.patch"):
        if check.file(patches / name):
            patch_hashes[name] = digest((patches / name).read_bytes())
    for variant in EDK2_VARIANTS:
        directory = FIRMWARE / "edk2" / variant
        label = f"edk2/{variant}"
        manifest = check.manifest(directory)
        if manifest is None:
            continue
        expected_sources = {name: list(source) for name, source in build_uefi.SOURCES.items()}
        check.expect(manifest.get("sources") == expected_sources,
                     f"{label}: sources differ from build_uefi.SOURCES")
        # A changed patch needs a rebuilt image; the committed one no longer matches it.
        check.expect(manifest.get("patch_sha256") == patch_hashes.get("edk2-virtual-timer.patch"),
                     f"{label}: built without the current virtual-timer patch")
        check.expect(manifest.get("mmu_patch_sha256") == patch_hashes.get("edk2-mmu-ordering.patch"),
                     f"{label}: built without the current MMU-ordering patch")
        check.expect(manifest.get("ramfb_patch_sha256") == patch_hashes.get("edk2-ramfb-modes.patch"),
                     f"{label}: built without the current ramfb-modes patch")
        check.expect(manifest.get("build_path_patch_sha256") == patch_hashes.get("edk2-build-paths.patch"),
                     f"{label}: built without the current build-path patch")
        path_policy = manifest.get("build_paths", {})
        check.expect(path_policy.get("source") == "relative" and path_policy.get("debug_image") == "basename"
                     and path_policy.get("modules_checked", 0) > 0,
                     f"{label}: uncompressed firmware modules were not checked for host paths")
        for path in (build_uefi.LOGO_SOURCE, build_uefi.LOGO_CONVERTER):
            check.file(path)
        if build_uefi.LOGO_SOURCE.is_file() and build_uefi.LOGO_CONVERTER.is_file():
            check.expect(all(manifest.get("logo", {}).get(key) == value
                             for key, value in build_uefi.logo_inputs().items()),
                         f"{label}: built without the current logo artwork/converter")
        tpm = manifest.get("profile", {}).get("tpm")
        expected_crb = patch_hashes.get("edk2-crb.patch") if tpm else None
        check.expect(manifest.get("crb_patch_sha256") == expected_crb,
                     f"{label}: CRB patch does not match the TPM profile")
        check.expect(len(manifest.get("mmu_helpers_verified", [])) == 3,
                     f"{label}: live-mapping helpers were not verified")
        for volume, raw_key, padded_key in ((EDK2_CODE_VOLUME, "raw_code_sha256", "code_sha256"),
                                            (EDK2_VARIABLE_VOLUME, "raw_variables_sha256", "variables_sha256")):
            path = directory / volume
            if not check.file(path):
                continue
            check.expect(digest(path.read_bytes()) == manifest.get(raw_key),
                         f"{label}/{volume}: SHA-256 differs from manifest")
            # Most modules are compressed inside the FD; the builder checks
            # their uncompressed images. Also reject visible paths here.
            data = path.read_bytes()
            for prefix in ("/Users/", "/home/", "\\Users\\"):
                check.expect(all(prefix.encode(encoding) not in data for encoding in ("utf-8", "utf-16-le")),
                             f"{label}/{volume}: contains a host home-directory path")
            # Padding must reproduce the builder's exact 64-MiB bank.
            check.expect(digest(padded_bank(path)) == manifest.get(padded_key),
                         f"{label}/{volume}: padded bank differs from manifest")


def verify_openbios(check):
    directory = FIRMWARE / "openbios"
    manifest = check.manifest(directory)
    for name in build_powerpc_firmware.PATCHES:
        check.file(build_powerpc_firmware.PATCH_DIRECTORY / name)
    if manifest is None:
        return
    check.expect(manifest.get("complete") is True, "openbios: incomplete build manifest")
    check.expect(manifest.get("revision") == build_powerpc_firmware.REVISION, "openbios: revision differs")
    check.expect(manifest.get("source_sha256") == build_powerpc_firmware.ARCHIVE_SHA256,
                 "openbios: source archive differs")
    for name in build_powerpc_firmware.PATCHES:
        path = build_powerpc_firmware.PATCH_DIRECTORY / name
        if path.is_file():
            check.expect(manifest.get("patches", {}).get(name) == digest(path.read_bytes()),
                         f"openbios: built without the current {name}")
    for name, key in (("openbios-ppc.elf", "firmware_sha256"), ("dcache-helper.bin", "helper_sha256")):
        if check.file(directory / name):
            check.expect(digest((directory / name).read_bytes()) == manifest.get(key),
                         f"openbios/{name}: SHA-256 differs from manifest")
    check.file(directory / "COPYING")


def verify_qemu_prebuilt(check):
    for project in QEMU_PREBUILT_PROJECTS:
        directory = FIRMWARE / project
        manifest = check.manifest(directory)
        if manifest is None:
            continue
        check.expect(manifest.get("complete") is True, f"{project}: incomplete manifest")
        for name, image in manifest.get("images", {}).items():
            path = directory / name
            if check.file(path):
                data = path.read_bytes()
                check.expect(digest(data) == image.get("sha256") and len(data) == image.get("bytes"),
                             f"{project}/{name}: contents differ from manifest")
        for name in manifest.get("licenses", []):
            check.file(directory / name)


def verify(_args):
    check = Checker()
    check.file(FIRMWARE / "README.md")
    check.file(VERIFIER)
    verify_edk2(check)
    verify_openbios(check)
    verify_qemu_prebuilt(check)
    for path in sorted(FIRMWARE.rglob("*")):
        # Interpreter caches and Finder's folder metadata are ignored by Git
        # and are not firmware inputs. Finder can recreate .DS_Store while the
        # folder is open; removing it does not make inventory checks reliable.
        if "__pycache__" in path.parts or path.name == ".DS_Store":
            continue
        if path.is_file() and path.resolve() not in check.accounted:
            check.failures.append(f"unverified file: {path.relative_to(ROOT)}")
    for failure in check.failures:
        print(f"firmware: {failure}", file=sys.stderr)
    if check.failures:
        return 1
    print("firmware: all committed images match their manifests and current build inputs")
    return 0


def write_if_changed(destination, data, expected_sha256):
    if digest(data) != expected_sha256:
        raise SystemExit(f"{destination}: padded image differs from its manifest")
    if destination.is_file() and destination.stat().st_size == len(data):
        if digest(destination.read_bytes()) == expected_sha256:
            return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        temporary.write(data)
    # NamedTemporaryFile is owner-only; prepared banks are ordinary readable
    # build outputs, so per-VM copies made with cp inherit usual permissions.
    os.chmod(temporary.name, PREPARED_FILE_MODE)
    os.replace(temporary.name, destination)
    return True


def prepare(args):
    output = args.output.resolve()
    variants = args.variant or list(EDK2_VARIANTS)
    for variant in variants:
        source = FIRMWARE / "edk2" / variant
        manifest = json.loads((source / "manifest.json").read_text())
        for volume, padded_key, prepared in (
                (EDK2_CODE_VOLUME, "code_sha256", PREPARED_CODE),
                (EDK2_VARIABLE_VOLUME, "variables_sha256", PREPARED_VARIABLES)):
            destination = output / "edk2" / variant / prepared
            changed = write_if_changed(destination, padded_bank(source / volume), manifest[padded_key])
            state = "written" if changed else "current"
            print(f"{destination.relative_to(output.parent)}: {state}")
    print("Copy a vars-template.fd to a private per-VM file before use; never boot the template itself.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("verify", help="check committed images, manifests and patches")
    preparer = commands.add_parser("prepare", help="pad EDK II volumes into 64-MiB flash banks")
    preparer.add_argument("--output", type=Path, default=DEFAULT_PREPARED)
    preparer.add_argument("--variant", action="append", choices=EDK2_VARIANTS,
                          help="prepare only this EDK II variant (repeatable; default: all)")
    args = parser.parse_args()
    return verify(args) if args.command == "verify" else prepare(args)


if __name__ == "__main__":
    sys.exit(main())
