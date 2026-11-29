#!/usr/bin/env python3
"""Rebuild the PC BIOS and standard-VGA BIOS from pinned QEMU release sources.

firmware/seabios commits QEMU's prebuilt images (see extract_qemu_firmware.py).
Use this builder when SeaBIOS itself must change: it compiles the same SeaBIOS
source and QEMU configuration that produced each committed ROM, following
QEMU's roms/Makefile build-seabios-config-% rule. Run it on Linux with Python
3.12+, GNU make, a host C compiler and an x86-64 GNU cross toolchain
(Ubuntu: gcc-x86-64-linux-gnu). Missing QEMU tarballs are downloaded and
checked against pinned hashes. Outputs are functionally equivalent rebuilds,
not byte-identical copies of QEMU's images; validate them before publishing.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile

from extract_qemu_firmware import QEMU_RELEASES, release_archive

ROOT = Path(__file__).resolve().parents[2]
BUILD_TIMEOUT_SECONDS = 600
# SeaBIOS appends this to its release version string, so the firmware banner
# distinguishes these rebuilds from prebuilt release images.
EXTRAVERSION = "-skopjemu"


class Rom:

    def __init__(self, release, config, product):
        self.release = release  # Release whose roms/seabios configuration produced the tested image
        self.config = config  # Kconfig fragment in that release's roms/ directory
        self.product = product  # file SeaBIOS writes into its OUT directory


# Match the BIOS and VGA ROM releases pinned by the firmware extractor.
ROMS = {
    "bios-256k.bin": Rom("11.1.3", "config.seabios-256k", "bios.bin"),
    "vgabios-stdvga.bin": Rom("8.1.1", "config.vga-stdvga", "vgabios.bin"),
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def identity(command):
    return subprocess.check_output(command, text=True, stderr=subprocess.STDOUT,
                                   timeout=30).splitlines()[0].strip()


def extract_sources(archive, version, destination):
    prefix = f"qemu-{version}/roms/"
    # Stream once through the xz archive; the data filter rejects absolute
    # paths, parent-directory escapes and special files.
    with tarfile.open(archive, "r|xz") as bundle:
        for entry in bundle:
            in_seabios = entry.name.startswith(prefix + "seabios/")
            is_config = entry.name.startswith(prefix + "config.") and entry.isfile()
            if in_seabios or is_config:
                bundle.extract(entry, destination, filter="data")
    roms = destination / f"qemu-{version}/roms"
    if not (roms / "seabios/Makefile").is_file() or not (roms / "seabios/.version").is_file():
        raise SystemExit(f"QEMU {version} tarball lacks the SeaBIOS release tree")
    return roms


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path, default=ROOT / "build/firmware-sources",
                        help="directory holding (or receiving) qemu-<version>.tar.xz")
    parser.add_argument("--output", type=Path, required=True, help="new, empty build directory")
    parser.add_argument("--cross-prefix", default="x86_64-linux-gnu-")
    parser.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if platform.system() != "Linux":
        parser.error("run this builder on Linux; an isolated build VM is suitable")
    if not 1 <= args.jobs <= 16:
        parser.error("--jobs must be between 1 and 16")
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error("output must be empty; preserve earlier builds and choose a new directory")
    tools = ("gcc", "make", "python3", args.cross_prefix + "gcc", args.cross_prefix + "ld",
             args.cross_prefix + "objcopy")
    for tool in tools:
        if not shutil.which(tool):
            parser.error(f"missing build tool: {tool}")
    output.mkdir(parents=True, exist_ok=True)

    environment = os.environ.copy()
    environment.update(LC_ALL="C", TZ="UTC")
    images = {}
    license_directory = None
    with (output / "build.log").open("w") as log:
        for published, rom in ROMS.items():
            archive = release_archive(args.archives.resolve(), rom.release)
            roms = extract_sources(archive, rom.release, output / f"src-{rom.release}")
            seabios = roms / "seabios"
            if published == "bios-256k.bin":
                license_directory = seabios
            build = output / f"build-{Path(published).stem}"
            build.mkdir()
            config = build / ".config"
            shutil.copyfile(roms / rom.config, config)
            # Expand the release's configuration fragment with SeaBIOS defaults before building.
            # OUT must end with a separator; SeaBIOS concatenates it. Its
            # Makefile defaults to an unversioned "python", absent on current
            # distributions, so name the interpreter explicitly.
            make = ["make", "-C", str(seabios), f"-j{args.jobs}", f"EXTRAVERSION={EXTRAVERSION}",
                    f"CROSS_PREFIX={args.cross_prefix}", f"KCONFIG_CONFIG={config}",
                    f"OUT={build}/", "PYTHON=python3"]
            for target in ("oldnoconfig", "all"):
                log.write(f"== {published}: make {target}\n")
                log.flush()
                subprocess.run([*make, target], env=environment, stdout=log, stderr=subprocess.STDOUT,
                               check=True, timeout=BUILD_TIMEOUT_SECONDS)
            shutil.copyfile(build / rom.product, output / published)
            images[published] = {
                "sha256": digest(output / published),
                "bytes": (output / published).stat().st_size,
                "upstream_version": (seabios / ".version").read_text().strip() + EXTRAVERSION,
                "qemu_release": rom.release,
                "qemu_release_sha256": QEMU_RELEASES[rom.release],
                "qemu_build_config": f"roms/{rom.config}",
                "resolved_config_sha256": digest(config),
            }
            shutil.copyfile(config, output / f"{Path(published).stem}.config")
    for name in ("COPYING", "COPYING.LESSER"):
        shutil.copyfile(license_directory / name, output / name)
    manifest = {"complete": True, "kind": "source-build", "extraversion": EXTRAVERSION,
                "license": "GNU LGPLv3 (SeaBIOS source headers); see COPYING.LESSER and COPYING",
                "source": "QEMU release tarball roms/seabios/ submodule for the matching release",
                "images": images, "licenses": ["COPYING", "COPYING.LESSER"],
                "host_compiler": identity(["gcc", "--version"]),
                "target_compiler": identity([args.cross_prefix + "gcc", "--version"]),
                "binutils": identity([args.cross_prefix + "ld", "--version"]),
                "python": identity(["python3", "--version"]),
                "host": f"{platform.system()} {platform.release()} {platform.machine()}",
                "build_log_sha256": digest(output / "build.log")}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Built SeaBIOS images in {output}; validate them before replacing firmware/seabios")


if __name__ == "__main__":
    main()
