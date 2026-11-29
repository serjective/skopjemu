#!/usr/bin/env python3
"""Build the pinned OpenBIOS G3 fixture on Linux from a verified local archive.

Requires GCC, powerpc-linux-gnu GCC/binutils, make, xsltproc and toke (fcode-utils).
No downloads or package installation occur here. Use a fresh output directory;
the source, patches, tool identities, linked helper and ROM hashes are recorded.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[2]
PATCH_DIRECTORY = ROOT / "firmware/openbios/patches"
REVISION ="af97fd7af5e7c18f591a7b987291d3db4ffb28b5"
ARCHIVE_SHA256 = "65b27caf7727ace2e5612ff92d4f3f2986114d95948f00801c14ef20f4b31205"
BUILD_DATE = "Nov 1 2026 00:00"  # Fixed UTC fixture date, independent of wall time.
BUILD_TIMEOUT_SECONDS = 600
PATCHES = ("openbios-build-host.patch", "openbios-750-dcache.patch", "openbios-hfs-filetype.patch")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def identity(command):
    return subprocess.check_output(command, text=True, stderr=subprocess.STDOUT,
                                   timeout=30).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cross-compile", default="powerpc-linux-gnu-")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if platform.system() != "Linux":
        parser.error("run this builder on Linux; an isolated build VM is suitable")
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    if digest(args.archive) != ARCHIVE_SHA256:
        parser.error("OpenBIOS archive does not match the pinned checksum")
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error("output must be empty; preserve earlier builds and choose a new directory")
    for tool in ("gcc", "make", "xsltproc", "toke", "patch",
                 args.cross_compile + "gcc", args.cross_compile + "objcopy",
                 args.cross_compile + "objdump"):
        if not shutil.which(tool):
            parser.error(f"missing build tool: {tool}")
    output.mkdir(parents=True, exist_ok=True)
    manifest = {"complete": False, "revision": REVISION, "source_sha256": ARCHIVE_SHA256,
                "build_date_utc": BUILD_DATE,
                "patches": {name: digest(PATCH_DIRECTORY / name) for name in PATCHES},
                "host_compiler": identity(["gcc", "--version"]).splitlines()[0],
                "target_compiler": identity([args.cross_compile + "gcc", "--version"]).splitlines()[0],
                "binutils": identity([args.cross_compile + "objdump", "--version"]).splitlines()[0],
                "tokenizer": identity(["toke", "--help"]).splitlines()[0],
                "host_machine": platform.machine(), "cross_compile": args.cross_compile}
    manifest_path = output / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    with tarfile.open(args.archive) as bundle:
        bundle.extractall(output, filter="data")
    source = output / f"openbios-{REVISION}"
    build = output / "build"
    build.mkdir()
    environment = os.environ.copy()
    environment.update(CROSS_COMPILE=args.cross_compile, LC_ALL="C", TZ="UTC")
    # Do not let an inherited host override silently change the Forth dictionary ABI.
    environment.pop("HOSTARCH", None)
    with (output / "build.log").open("w") as log:
        def run(command, cwd):
            subprocess.run(command, cwd=cwd, env=environment, stdout=log,
                           stderr=subprocess.STDOUT, check=True, timeout=BUILD_TIMEOUT_SECONDS)
        for name in PATCHES:
            run(["patch", "--batch", "--fuzz=0", "-p1", "-i", str(PATCH_DIRECTORY / name)], source)
        run([str(source / "config/scripts/switch-arch"), "qemu-ppc"], build)
        target = build / "obj-ppc"
        # Upstream's version rules use the current date. Supplying these two
        # generated inputs pins both the C banner and the Forth builddate word.
        (target / "target/include/openbios-version.h").write_text(
            f'#define OPENBIOS_BUILD_DATE "{BUILD_DATE}"\n#define OPENBIOS_VERSION_STR "1.1"\n')
        (target / "forth/version.fs").write_text(
            f': builddate " {BUILD_DATE}" ;\n: version " 1.1" ;\n')
        run(["make", f"-j{args.jobs}"], build)
    # The unstripped link output is retained for instruction-level validation;
    # the shipped ROM is independently validated by the emulator's ELF loader.
    rom = target / "openbios-qemu.elf"
    shutil.copyfile(rom, output / "openbios-ppc.elf")
    symbols = target / "openbios-qemu.elf.nostrip"
    shutil.copyfile(symbols, output / "openbios-ppc.elf.nostrip")
    listing = identity([args.cross_compile + "objdump", "-d",
                        "--disassemble=enable_750_dcache", str(symbols)])
    (output / "dcache-helper.disassembly").write_text(listing + "\n")
    # Inspect the linked helper, not the patch text. These eight PPC32 encodings
    # independently specify the control-flow guard and required ordering.
    expected = (
        0x7c70faa6,  # mfspr r3,HID0 (SPR1008).
        0x70644000,  # andi. r4,r3,0x4000: HID0[DCE], CR0 result.
        0x4c820020,  # bnelr: return without writes when DCE was already set.
        0x60634400,  # ori r3,r3,0x4400: DCE plus DCFI, preserve other bits.
        0x7c0004ac,  # sync: finish preceding data accesses before changing DCE.
        0x7c70fba6,  # mtspr HID0,r3.
        0x4c00012c,  # isync: subsequent execution observes the control change.
        0x4e800020,  # blr: PPC32 caller return.
    )
    encoded = [bytes.fromhex(match[1]) for match in
               re.finditer(r"^\s*[0-9a-f]+:\s+((?:[0-9a-f]{2} ){3}[0-9a-f]{2})\s", listing, re.M)]
    helper = b"".join(encoded)
    if helper != b"".join(word.to_bytes(4, "big") for word in expected):
        raise RuntimeError("linked 750 cache helper differs from its reviewed instructions")
    (output / "dcache-helper.bin").write_bytes(helper)
    symbol = re.search(r"^([0-9a-f]+) <enable_750_dcache>:$", listing, re.M)
    if symbol is None:
        raise RuntimeError("linked cache helper has no address")
    shutil.copyfile(target / "config.xml", output / "config.xml")
    shutil.copyfile(target / "config.mak", output / "config.mak")
    manifest.update(complete=True, firmware_sha256=digest(output / "openbios-ppc.elf"),
                    config_sha256=digest(target / "config.xml"),
                    build_config_sha256=digest(target / "config.mak"),
                    helper_address=int(symbol[1], 16),
                    helper_sha256=digest(output / "dcache-helper.bin"),
                    build_log_sha256=digest(output / "build.log"),
                    acceptance="not run")
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Built OpenBIOS G3 fixture: {output / 'openbios-ppc.elf'}")


if __name__ == "__main__":
    main()
