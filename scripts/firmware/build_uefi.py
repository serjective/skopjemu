#!/usr/bin/env python3
"""Build the pinned AArch64 EDK II profile; downloads and outputs stay under build/."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[2]
PATCH_DIRECTORY = ROOT / "firmware/edk2/patches"
LOGO_SOURCE = ROOT / "assets/skopjemu.png"
LOGO_CONVERTER = ROOT / "scripts/firmware/uefi_logo.m"
BUILD_PATH_PATCH = PATCH_DIRECTORY / "edk2-build-paths.patch"
# Pin both upstream firmware and its exact gitlink dependencies. These hashes
# verify the downloaded archives, rather than trusting mutable download names.
SOURCES = {
    "edk2": ("tianocore/edk2", "edk2-stable202302", "74504d0322dda398e0e25523248ae982ca6ae26cb868a9e62d9420b1db7c7c85"),
    "brotli": ("google/brotli", "f4153a09f87cbb9c826d8fc12c74642bb2d879ea", "6d6cacce05086b7debe75127415ff9c3661849f564fe2f5f3b0383d48aa4ed77"),
    "openssl": ("openssl/openssl", "129058165d195e43a0ad10111b0c2e29bdf65980", "6f9c8a88b7dee169d3f9b3bf723604b19f1fc667c8aca493d23ccf1888d22b72"),
    "acpica": ("acpica/acpica", "R06_28_23", "2248799b7ca08a7711ac87d31924354ed49047507607d033bd327ba861ec4d31"),
}
FLASH_BANK_BYTES = 64 * 1024 * 1024  # ArmVirt's two equal pflash banks
MMU_HELPER_BYTES = 512  # upstream 0x200-byte alignment/size contract
A64_INSTRUCTION_BYTES = 4  # fixed-width A64 instruction, including RET
# GOP modes in edk2-ramfb-modes.patch, in guest pixels. The selected mode is a
# boot-console preference, not a host window size or a runtime modeset channel.
DISPLAY_RESOLUTIONS = ("640x480", "800x600", "1024x768", "1280x720",
                       "1280x800", "1600x900", "1920x1080", "2560x1440", "2880x1800")


def verify_mmu_helpers(images, llvm):
    checked = []
    for name in ("ArmCpuDxe", "DxeIpl", "MemoryInit"):
        path = images / (name + ".debug")
        listing = subprocess.check_output([str(llvm / "llvm-objdump"), "-d",
            "--no-show-raw-insn", "--disassemble-symbols=ArmReplaceLiveTranslationEntry",
            str(path)], text=True)
        label = re.search(r"^([0-9a-f]+) <ArmReplaceLiveTranslationEntry>:", listing, re.M)
        if label is None:
            raise SystemExit(f"missing live-mapping helper: {path}")
        helper_start = int(label[1], 16)
        if helper_start % MMU_HELPER_BYTES:
            raise SystemExit(f"unaligned or missing live-mapping helper: {path}")
        instructions = []
        for line in listing.splitlines():
            match = re.match(r"\s*([0-9a-f]+):\s+(.+)", line)
            if match:
                instructions.append((int(match[1], 16), " ".join(match[2].split())))
        # The pinned helper has one BBM path for each of EL1, EL2 and EL3.
        # Check actual store/DSB/ISB sequences, not the patch text or stamp.
        mnemonics = [text for _, text in instructions]
        sequence = ["str x1, [x0]", "dsb nshst", "isb"]
        barriers = sum(mnemonics[i:i + 3] == sequence for i in range(len(mnemonics) - 2))
        returns = [address for address, text in instructions if text == "ret"]
        if barriers != 3 or len(returns) != 1:
            raise SystemExit(f"invalid live-mapping helper barriers/return: {path}")
        if returns[0] + A64_INSTRUCTION_BYTES > helper_start + MMU_HELPER_BYTES:
            raise SystemExit(f"invalid live-mapping helper barriers/extent: {path}")
        checked.append(name)
    return checked


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def logo_inputs():
    return {"source": str(LOGO_SOURCE.relative_to(ROOT)),
            "source_sha256": digest(LOGO_SOURCE),
            "converter_sha256": digest(LOGO_CONVERTER)}


def prepare_logo(output, display_resolution):
    converter = output / "uefi-logo"
    subprocess.run(["/usr/bin/clang", "-fobjc-arc", "-Wall", "-Wextra", "-Werror",
                    "-framework", "Foundation", "-framework", "CoreGraphics", "-framework", "ImageIO",
                    str(LOGO_CONVERTER), "-o", str(converter)], check=True)
    screen_width, screen_height = map(int, display_resolution.split("x"))
    # At most half the preferred GOP mode in either axis leaves room for boot
    # prompts. Preserve aspect ratio and never enlarge the original artwork.
    bitmap = output / "Logo.bmp"
    dimensions = subprocess.check_output(
        [str(converter), str(LOGO_SOURCE), str(bitmap), str(screen_width // 2), str(screen_height // 2)],
        text=True).split()
    width, height = map(int, dimensions)
    return {**logo_inputs(), "bitmap_sha256": digest(bitmap), "width": width, "height": height}


def tool_identity(command):
    """First version line only: later lines name host install paths, not the tool."""
    return subprocess.check_output(command, text=True).splitlines()[0].strip()


def verify_build_paths(images, workspace):
    """Check uncompressed PE images before publishing the firmware volumes."""
    paths = sorted(images.rglob("*.efi"))
    if not paths:
        raise SystemExit("no firmware modules found for build-path validation")
    # Source assertions and CodeView filenames can use narrow or wide strings.
    # Check every module: searching only the final compressed FD misses most DXE code.
    prefixes = (str(workspace), "/Users/", "/home/", "\\Users\\")
    for path in paths:
        contents = path.read_bytes()
        for prefix in prefixes:
            for encoding in ("utf-8", "utf-16-le"):
                if prefix.encode(encoding) in contents:
                    raise SystemExit(f"host build path remains in firmware module: {path.name}")
    return len(paths)


def source(name, directory):
    repository, revision, checksum = SOURCES[name]
    archive = directory / f"{name}-{revision}.tar.gz"
    if not archive.exists():
        subprocess.run(["curl", "-L", "--fail", "--retry", "2",
                        f"https://github.com/{repository}/archive/{revision}.tar.gz", "-o", str(archive)], check=True)
    if digest(archive) != checksum:
        raise SystemExit(f"archive hash mismatch: {archive}")
    destination = directory / f"{name}-{revision}"
    stamp = directory / f".{name}-extracted"
    if stamp.exists() and stamp.read_text() != checksum:
        raise SystemExit("source revision changed; choose a fresh --output directory")
    if not stamp.exists():
        # The pinned GitHub source archives contain a single top-level directory.
        with tarfile.open(archive) as bundle:
            # Upstream's Unix emulator has an absolute X11 SDK symlink. It is
            # unrelated to ArmVirt and must not escape the build directory.
            members = [entry for entry in bundle.getmembers()
                       if entry.name != "edk2-edk2-stable202302/EmulatorPkg/Unix/Host/X11IncludeHack"]
            bundle.extractall(directory, members=members, filter="data")
        if not destination.is_dir():
            raise SystemExit(f"unexpected archive layout: {archive}")
        stamp.write_text(checksum)
    return destination


def run(command, cwd, environment, log):
    print(f"Building {log.name}; full output in {log}", flush=True)
    with log.open("wb") as output:
        completed = subprocess.run(command, cwd=cwd, env=environment, stdout=output, stderr=subprocess.STDOUT)
    if completed.returncode:
        raise SystemExit(f"build failed; see {log}")


def pad(source_path, destination):
    data = source_path.read_bytes()
    if len(data) > FLASH_BANK_BYTES:
        raise SystemExit(f"firmware exceeds ArmVirt bank: {source_path}")
    # NOR erased bytes are all ones, including unused space after each FD.
    destination.write_bytes(data + b"\xff" * (FLASH_BANK_BYTES - len(data)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "build/uefi/pinned")
    parser.add_argument("--llvm-bin", type=Path, default=Path("/opt/homebrew/opt/llvm/bin"))
    parser.add_argument("--linker", type=Path, default=Path(shutil.which("ld.lld") or "/opt/homebrew/opt/llvm/bin/ld.lld"))
    parser.add_argument("--python", type=Path, default=Path("/usr/bin/python3"), help="EDK II 202302 needs Python 3.9–3.11 (uses imp)")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--secure-boot", action="store_true", help="build authenticated variables and Secure Boot policy (keys still require enrollment)")
    parser.add_argument("--tpm", action="store_true", help="build TCG2 measurement and the Skopjemu CRB discovery binding")
    parser.add_argument("--display-resolution", choices=DISPLAY_RESOLUTIONS, default="1920x1080",
                        help="preferred GOP boot mode in guest pixels (default: 1920x1080)")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    mmu_patch = PATCH_DIRECTORY / "edk2-mmu-ordering.patch"
    ramfb_patch = PATCH_DIRECTORY / "edk2-ramfb-modes.patch"
    previous_manifest = output / "manifest.json"
    if (output / "code.fd").exists() and not previous_manifest.exists():
        raise SystemExit("existing firmware has no manifest; choose a fresh --output directory")
    if previous_manifest.exists():
        previous = json.loads(previous_manifest.read_text())
        if previous.get("build_path_patch_sha256") != digest(BUILD_PATH_PATCH):
            raise SystemExit("firmware build-path policy changed; choose a fresh --output directory")
        if previous.get("mmu_patch_sha256") != digest(mmu_patch):
            raise SystemExit("firmware MMU patch changed; choose a fresh --output directory")
        if previous.get("ramfb_patch_sha256") != digest(ramfb_patch):
            raise SystemExit("firmware display patch changed; choose a fresh --output directory")
        if any(previous.get("logo", {}).get(key) != value for key, value in logo_inputs().items()):
            raise SystemExit("firmware logo changed; choose a fresh --output directory")
    profile = {"secure_boot": args.secure_boot, "tpm": args.tpm,
               "display_resolution": args.display_resolution}
    profile_stamp = output / "profile.json"
    if profile_stamp.exists() and json.loads(profile_stamp.read_text()) != profile:
        raise SystemExit("firmware profile changed; choose a fresh --output directory")
    if not profile_stamp.exists() and (output / "code.fd").exists() and any(profile.values()):
        raise SystemExit("existing firmware has another profile; choose a fresh --output directory")
    profile_stamp.write_text(json.dumps(profile, indent=2) + "\n")
    # Preserve the ld.lld executable name: its symlink target is the generic
    # lld driver, whose behavior changes with argv[0].
    llvm, linker, python = args.llvm_bin.resolve(), Path(os.path.abspath(args.linker)), args.python.resolve()
    for tool in [llvm / "clang", llvm / "llvm-ar", llvm / "llvm-objcopy", llvm / "llvm-objdump", linker, python]:
        if not tool.is_file():
            raise SystemExit(f"missing build tool: {tool}")
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    sources = {name: source(name, output) for name in SOURCES}
    edk = sources["edk2"]
    path_stamp = edk / ".skopjemu-build-path-patch"
    if not path_stamp.exists():
        converter = edk / "BaseTools/Source/C/GenFw/Elf64Convert.c"
        converter.write_text(converter.read_text())  # normalize upstream CRLF for patch
        subprocess.run(["patch", "-p1", "--input", str(BUILD_PATH_PATCH)], cwd=edk, check=True)
        path_stamp.write_text(digest(BUILD_PATH_PATCH))
    elif path_stamp.read_text() != digest(BUILD_PATH_PATCH):
        raise SystemExit("firmware build-path patch changed; choose a fresh --output directory")
    logo = prepare_logo(output, args.display_resolution)
    shutil.copyfile(output / "Logo.bmp", edk / "MdeModulePkg/Logo/Logo.bmp")
    for destination in [edk / "BaseTools/Source/C/BrotliCompress/brotli",
                        edk / "MdeModulePkg/Library/BrotliCustomDecompressLib/brotli"]:
        shutil.copytree(sources["brotli"], destination, dirs_exist_ok=True)
    shutil.copytree(sources["openssl"], edk / "CryptoPkg/Library/OpensslLib/openssl", dirs_exist_ok=True)
    patch = PATCH_DIRECTORY / "edk2-virtual-timer.patch"
    stamp = edk / ".skopjemu-timer-patch"
    if not stamp.exists():
        for name in ["ArmPkg/Drivers/TimerDxe/TimerDxe.c", "ArmPkg/Drivers/ArmGic/GicV3/ArmGicV3Dxe.c"]:
            path = edk / name
            path.write_text(path.read_text()) # upstream CRLF -> patch's LF
        subprocess.run(["patch", "-p1", "--input", str(patch)], cwd=edk, check=True)
        stamp.write_text(digest(patch))
    elif stamp.read_text() != digest(patch):
        raise SystemExit("firmware patch changed; choose a fresh --output directory")
    # EDK II 202302 predates the upstream live-mapping ISB/alignment fixes.
    # Preserve old builds for comparison rather than silently replacing their ROM.
    mmu_stamp = edk / ".skopjemu-mmu-patch"
    if not mmu_stamp.exists():
        for name in ["ArmPkg/Library/ArmMmuLib/AArch64/ArmMmuLibReplaceEntry.S",
                     "ArmPkg/Include/AsmMacroIoLibV8.h"]:
            path = edk / name
            path.write_text(path.read_text())  # upstream CRLF -> patch's LF
        subprocess.run(["patch", "-p1", "--input", str(mmu_patch)], cwd=edk, check=True)
        mmu_stamp.write_text(digest(mmu_patch))
    elif mmu_stamp.read_text() != digest(mmu_patch):
        raise SystemExit("firmware MMU patch changed; choose a fresh --output directory")
    ramfb_stamp = edk / ".skopjemu-ramfb-patch"
    if not ramfb_stamp.exists():
        path = edk / "OvmfPkg/QemuRamfbDxe/QemuRamfb.c"
        path.write_text(path.read_text())  # upstream CRLF -> patch's LF
        subprocess.run(["patch", "-p1", "--input", str(ramfb_patch)], cwd=edk, check=True)
        ramfb_stamp.write_text(digest(ramfb_patch))
    elif ramfb_stamp.read_text() != digest(ramfb_patch):
        raise SystemExit("firmware display patch changed; choose a fresh --output directory")
    crb_patch = PATCH_DIRECTORY / "edk2-crb.patch"
    if args.tpm:
        crb_stamp = edk / ".skopjemu-crb-patch"
        if not crb_stamp.exists():
            path = edk / "ArmVirtPkg/Library/PlatformPeiLib/PlatformPeiLib.c"
            path.write_text(path.read_text())  # normalize upstream CRLF for patch
            subprocess.run(["patch", "-p1", "--input", str(crb_patch)], cwd=edk, check=True)
            crb_stamp.write_text(digest(crb_patch))
        elif crb_stamp.read_text() != digest(crb_patch):
            raise SystemExit("CRB discovery patch changed; choose a fresh --output directory")
    environment = os.environ.copy()
    environment.update(EDK_BUILD_JOBS=str(args.jobs), PYTHON_COMMAND=str(python), PYTHONPYCACHEPREFIX=str(output / "pycache"),
                       CLANG38_BIN=str(llvm) + "/", CLANG38_AARCH64_PREFIX=str(llvm / "llvm-"),
                       IASL_PREFIX=str(sources["acpica"] / "generate/unix/bin") + "/")
    # macOS arm64's chained fixups reject ACPICA's packed diagnostic pointer
    # tables; use ordinary relocations for this host build tool.
    run(["make", "-j" + str(args.jobs), "iasl", "LDFLAGS=-Wl,-no_fixup_chains"],
        sources["acpica"], environment, output / "iasl.log")
    run(["make", "-j" + str(args.jobs), "PYTHON_COMMAND=" + str(python)],
        edk / "BaseTools", environment, output / "basetools.log")
    template = edk / "BaseTools/Conf/tools_def.template"
    definitions = template.read_text()
    lines = []
    for line in definitions.splitlines():
        key = line.strip().split("=", 1)[0].strip()
        if key == "DEBUG_CLANG38_AARCH64_CC_FLAGS":
            # Avoid old GCC LTO glue; modern Clang needs an explicit C dialect
            # and warning overrides for this pinned upstream source.
            # __FILE__ is compiled into DEBUG assertions. Keep source-relative
            # locations there and in compiler debug records, never host home paths.
            source_paths = shlex.quote(f"-ffile-prefix-map={edk}=.")
            line = ("DEBUG_CLANG38_AARCH64_CC_FLAGS = DEF(CLANG38_AARCH64_CC_FLAGS) $(PLATFORM_FLAGS) "
                    "-O1 -std=gnu11 -Wno-unused-but-set-variable -Wno-unused-const-variable " + source_paths)
        elif key == "DEBUG_CLANG38_AARCH64_DLINK_FLAGS":
            # EDK II's ELF-to-PE converter retains relocation records and cannot
            # interpret LLD's ADRP+ADD -> NOP+ADR relaxation. Keep those pairs.
            line = f"DEBUG_CLANG38_AARCH64_DLINK_FLAGS = DEF(CLANG38_AARCH64_DLINK_FLAGS) -fuse-ld={linker} -no-pie -Wl,--no-relax"
        lines.append(line)
    definitions = "\n".join(lines) + "\n"
    template.write_text(definitions)
    (edk / "Conf").mkdir(exist_ok=True)
    (edk / "Conf/tools_def.txt").write_text(definitions)
    # Forward a structured argv through bash's "$@"; paths and definitions are
    # never interpolated as shell source. edksetup supplies its build environment.
    definitions = []
    if args.secure_boot:
        definitions += ["-D", "SECURE_BOOT_ENABLE=TRUE"]
    if args.tpm:
        definitions += ["-D", "TPM2_ENABLE=TRUE"]
    width, height = args.display_resolution.split("x")
    # GraphicsConsoleDxe checks these PCDs against GOP's mode table. Override
    # both together: ArmVirt's upstream 1280x800 preference otherwise falls back
    # to 800x600 when using its original three-mode ramfb driver.
    for axis, value in (("Horizontal", width), ("Vertical", height)):
        definitions += ["--pcd", f"gEfiMdeModulePkgTokenSpaceGuid.PcdVideo{axis}Resolution={value}"]
    run(["/bin/bash", "-c", 'setup_edk() { source edksetup.sh; }; setup_edk && build "$@"', "edk2-build",
         "-a", "AARCH64", "-t", "CLANG38", "-b", "DEBUG", "-p", "ArmVirtPkg/ArmVirtQemu.dsc",
         "-n", str(args.jobs), *definitions], edk, environment, output / "firmware.log")
    volume = edk / "Build/ArmVirtQemu-AARCH64/DEBUG_CLANG38/FV"
    mmu_helpers = verify_mmu_helpers(volume.parent / "AARCH64", llvm)
    modules_checked = verify_build_paths(volume.parent / "AARCH64", edk)
    # Keep EDK II's unpadded volumes as well: firmware/edk2 commits these
    # (about 2 MiB) and firmware/firmware.py pads them into 64-MiB banks.
    for volume_name in ("QEMU_EFI.fd", "QEMU_VARS.fd"):
        shutil.copyfile(volume / volume_name, output / volume_name)
    pad(volume / "QEMU_EFI.fd", output / "code.fd")
    pad(volume / "QEMU_VARS.fd", output / "vars-template.fd")
    manifest = {"sources": SOURCES, "patch_sha256": digest(patch), "profile": profile,
                "logo": logo,
                "build_path_patch_sha256": digest(BUILD_PATH_PATCH),
                "build_paths": {"source": "relative", "debug_image": "basename", "modules_checked": modules_checked},
                "mmu_patch_sha256": digest(mmu_patch),
                "ramfb_patch_sha256": digest(ramfb_patch),
                "mmu_helpers_verified": mmu_helpers,
                "crb_patch_sha256": digest(crb_patch) if args.tpm else None,
                "clang": tool_identity([str(llvm / "clang"), "--version"]),
                "linker": tool_identity([str(linker), "--version"]),
                "edk2_python": tool_identity([str(python), "--version"]),
                "host": f"{platform.system()} {platform.release()} {platform.machine()}",
                "flash_bank_bytes": FLASH_BANK_BYTES,
                "raw_code_sha256": digest(output / "QEMU_EFI.fd"),
                "raw_variables_sha256": digest(output / "QEMU_VARS.fd"),
                "code_sha256": digest(output / "code.fd"), "variables_sha256": digest(output / "vars-template.fd")}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Ready: {output / 'code.fd'}; copy vars-template.fd to a private per-VM file before use.")


if __name__ == "__main__":
    main()
