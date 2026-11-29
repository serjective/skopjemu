#!/usr/bin/env python3
"""Check published firmware and relocated launcher defaults with synthetic ROMs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from test_pc_cli import bios_fixture, firmware_probe_fixture
from test_powerpc_firmware_probe import RESET_VECTOR, rom
from test_powerpc_display import STOP

ROOT = Path(__file__).resolve().parents[2]
ARM_BANK_BYTES = 64 * 1024 * 1024  # The ArmVirt flash device's fixed bank size.
PC_TIMEOUT_MS = 150  # Synthetic BIOS halts; the host deadline ends the run.
HOST_TIMEOUT_SECONDS = 15  # Bound host failures independently of guest execution.
BIOS = "seabios/bios-256k.bin"
VGA = "seabios/vgabios-stdvga.bin"
OPENBIOS = "openbios/openbios-ppc.elf"
NDRV = "qemu-macdrivers/qemu_vga.ndrv"
ARM_CODE = "edk2/armvirt/code.fd"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def published_bundle(binary):
    # Preserve the published spelling; resolving the executable itself enters
    # the build cache instead of the user's build/<profile> directory.
    bundle = binary.absolute().parent / "firmware"
    assert bundle.is_dir(), f"missing published firmware beside {binary}"
    for name in (BIOS, VGA, OPENBIOS, NDRV):
        assert sha256(bundle / name) == sha256(ROOT / "firmware" / name), name
    for variant in ("armvirt", "armvirt-secure", "armvirt-secure-2880x1800"):
        manifest = json.loads((ROOT / "firmware/edk2" / variant / "manifest.json").read_text())
        for name, key in (("code.fd", "code_sha256"), ("vars-template.fd", "variables_sha256")):
            path = bundle / "edk2" / variant / name
            assert path.stat().st_size == ARM_BANK_BYTES, path
            assert sha256(path) == manifest[key], path
    for name in ("seabios/COPYING", "seabios/COPYING.LESSER", "openbios/COPYING",
                 "qemu-macdrivers/COPYING", "edk2/licenses/edk2-License.txt"):
        assert (bundle / name).is_file(), name
    assert not list(bundle.rglob("__pycache__"))
    assert not list(bundle.rglob(".DS_Store"))


def put(root, name, contents):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def option_rom():
    image = bytearray(512)  # One legacy VGA ROM size unit.
    image[:4] = b"\x55\xaa\x01\xcb"  # Header, one sector, RETF entry.
    image[-1] = -sum(image) & 0xff  # Legacy byte-sum checksum.
    return bytes(image)


def invoke(binary, *arguments, cwd, status, contains=b"", env=None):
    result = subprocess.run([str(binary), *map(str, arguments)], cwd=cwd, env=env,
                            input=b"", capture_output=True, timeout=HOST_TIMEOUT_SECONDS)
    assert result.returncode == status, (binary, arguments, result.returncode, result.stderr)
    assert contains in result.stderr, (binary, arguments, contains, result.stderr)
    return result


def pc_defaults(binary, package, working):
    bundle = package / "firmware"
    bios = put(bundle, BIOS, bios_fixture(vga_rom=True))
    vga = put(bundle, VGA, option_rom())
    # A conflicting working-directory tree must not shadow the bundle.
    put(working / "firmware", BIOS, b"invalid working-directory BIOS")
    base = ("--ram-mib", 16, "--timeout-ms", PC_TIMEOUT_MS)
    for backend in ("interp", "jit"):
        invoke(binary, *base, "--backend", backend, cwd=working, status=124,
               contains=b"VGA-ROM-stream-ok\n")

    # PATH resolution and executable symlinks retain the sibling-resource rule.
    environment = dict(os.environ, PATH=str(package) + os.pathsep + os.environ.get("PATH", ""))
    invoke(binary.name, *base, cwd=working, env=environment, status=124,
           contains=b"VGA-ROM-stream-ok\n")
    links = package / "links"
    links.mkdir(exist_ok=True)
    linked_binary = links / binary.name
    linked_binary.symlink_to(binary)
    invoke(linked_binary, *base, cwd=working, status=124, contains=b"VGA-ROM-stream-ok\n")
    put(links / "firmware", BIOS, bios_fixture())
    put(links / "firmware", VGA, option_rom())
    invoke(linked_binary, *base, cwd=working, status=124, contains=b"BIOS-reset-A20-ok\n")

    # Explicit video overrides automatic VGA; a malformed bundled file is not
    # silently ignored or replaced with a working-directory copy.
    explicit_vga = put(working, "custom-vga.rom", option_rom())
    vga.write_bytes(b"bad VGA")
    invoke(binary, *base, cwd=working, status=1)
    invoke(binary, *base, "--vga-bios", explicit_vga, cwd=working, status=124,
           contains=b"VGA-ROM-stream-ok\n")
    vga.write_bytes(option_rom())

    explicit_bios = put(working, "custom-bios.rom", bios_fixture())
    put(working / "firmware", BIOS, bios_fixture())  # A valid fallback must not hide bundle corruption.
    bios.write_bytes(b"bad bundled BIOS")
    invoke(binary, *base, cwd=working, status=1)
    invoke(binary, *base, "--bios", explicit_bios, cwd=working, status=124,
           contains=b"BIOS-reset-A20-ok\n")
    invoke(binary, *base, "--bios", working / "missing.rom", cwd=working, status=1,
           contains=b"could not open PC boot input")

    # Direct Linux protocol entry neither loads nor depends on any firmware.
    kernel = put(working, "synthetic.bzImage", firmware_probe_fixture())
    invoke(binary, "--ram-mib", 16, "--timeout-ms", 5000, "--kernel", kernel,
           cwd=working, status=0)
    invoke(binary, "--kernel", kernel, "--boot", "disk", cwd=working, status=2)

    bios.unlink()
    (working / "firmware" / BIOS).write_bytes(bios_fixture())
    # The repository-style fallback remains usable when no bundle image exists.
    invoke(binary, *base, cwd=working, status=124, contains=b"BIOS-reset-A20-ok\n")
    (working / "firmware" / BIOS).unlink()
    invoke(binary, *base, cwd=working, status=1, contains=b"bundled firmware was not found")
    assert invoke(binary, "--help", cwd=working, status=0).stdout
    bios.mkdir()  # An existing directory is invalid, not a missing candidate.
    invoke(binary, *base, cwd=working, status=1, contains=b"bundled firmware must be a regular file")
    bios.rmdir()
    os.mkfifo(bios)
    invoke(binary, *base, cwd=working, status=1, contains=b"bundled firmware must be a regular file")
    bios.unlink()


def powerpc_defaults(binary, package, working):
    bundle = package / "firmware"
    firmware = put(bundle, OPENBIOS, rom([STOP]))
    ndrv = put(bundle, NDRV, b"opaque synthetic NDRV")
    base = ("--ram-mib", 128, "--timeout-ms", 1000)
    reset = f"Guest PC: 0x{RESET_VECTOR:016x}".encode()
    for backend in ("interp", "jit"):
        # The deliberate unsupported instruction proves firmware reached RESET.
        invoke(binary, *base, "--backend", backend, cwd=working, status=1, contains=reset)
        invoke(binary, *base, "--backend", backend, "--display", "headless",
               cwd=working, status=1, contains=reset)
    ndrv.write_bytes(b"")
    invoke(binary, *base, "--display", "headless", cwd=working, status=1,
           contains=b"NDRV must be a nonempty")
    explicit_ndrv = put(working, "custom.ndrv", b"another opaque NDRV")
    invoke(binary, *base, "--display", "headless", "--vga-ndrv", explicit_ndrv,
           cwd=working, status=1, contains=reset)
    ndrv.unlink()
    invoke(binary, *base, cwd=working, status=1, contains=reset)  # Serial needs no NDRV.
    explicit = put(working, "custom-ppc.elf", rom([0x60000000, STOP]))  # nop; deliberate stop.
    firmware.write_bytes(b"bad bundled OpenBIOS")
    invoke(binary, *base, "--firmware", explicit, "--display", "headless", cwd=working, status=1,
           contains=f"Guest PC: 0x{RESET_VECTOR + 4:016x}".encode())
    firmware.unlink()
    invoke(binary, *base, cwd=working, status=1, contains=b"bundled firmware was not found")
    assert invoke(binary, "--help", cwd=working, status=0).stdout


def arm_defaults(binary, package, working):
    # A deliberately short bank proves resource selection before HVF or any
    # writable variable store opens. Real firmware boots belong to opt-in OS tests.
    code = put(package / "firmware", ARM_CODE, b"short bank")
    private_vars = working / "not-created-vars.fd"
    invoke(binary, "--uefi-vars", private_vars, cwd=working, status=1,
           contains=b"firmware code image must be exactly 64 MiB")
    invoke(binary, "--uefi-vars", private_vars, "--firmware", working / "missing-code.fd",
           cwd=working, status=1, contains=b"could not open guest image")
    for invalid in (("--backend", "jit"), ("--image", "bare.elf"), ("--ram-mib", 64)):
        invoke(binary, "--uefi-vars", private_vars, *invalid, cwd=working, status=2)
    invoke(binary, "--firmware", code, cwd=working, status=2,
           contains=b"requires --uefi-vars")
    code.unlink()
    invoke(binary, "--uefi-vars", private_vars, cwd=working, status=1,
           contains=b"bundled firmware was not found")
    assert not private_vars.exists(), "firmware discovery must not create or share writable VM state"
    assert invoke(binary, "--help", cwd=working, status=0).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("x86", "x64", "ppc", "aarch64"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    binaries = vars(args)
    checked = set()
    for binary in binaries.values():
        directory = binary.absolute().parent
        if directory not in checked:
            published_bundle(binary)
            checked.add(directory)
    with tempfile.TemporaryDirectory(prefix="skopjemu-firmware-bundle-") as temporary:
        root = Path(temporary)
        for name, original in binaries.items():
            package = root / (name + " package with spaces")
            package.mkdir()
            working = root / (name + " unrelated working directory")
            working.mkdir()
            binary = package / original.name
            shutil.copy2(original, binary)  # Dereference published links; preserve the signed executable.
            if name in ("x86", "x64"):
                pc_defaults(binary, package, working)
            elif name == "ppc":
                powerpc_defaults(binary, package, working)
            else:
                arm_defaults(binary, package, working)
    print("Firmware bundle: hashes, relocation, PATH/symlinks, defaults, overrides, direct boot and failures passed")


if __name__ == "__main__":
    main()
