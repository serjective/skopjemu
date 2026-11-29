#!/usr/bin/env python3
"""Extract the PC BIOS, VGA BIOS and Mac VGA NDRV from pinned QEMU release tarballs.

These are QEMU's own prebuilt binaries, byte-identical to the images Skopjemu's
PC and PowerMac acceptance used. The output mirrors firmware/: one directory per
upstream project, each with images, licences and manifest.json. Missing release
tarballs are downloaded from download.qemu.org and checked against pinned hashes.
To rebuild SeaBIOS from source instead, use scripts/firmware/build_seabios.py.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[2]
QEMU_DOWNLOAD_URL = "https://download.qemu.org/qemu-{version}.tar.xz"
# These SHA-256 hashes pin the release tarballs verified locally.
# Detached GPG signatures are available from the same release source.
QEMU_RELEASES = {
    "8.1.1": "37ce2ef5e500fb752f681117c68b45118303ea49a7e26bd54080ced54fab7def",
    "11.1.3": "5a8289c7940dc77d3873c81a6c29ba3afe1446fc9d36e77fa1658cdbecb84b22",
}


class Member:

    def __init__(self, release, path, sha256=None):
        self.release = release
        self.path = path  # relative to the release tarball's top-level directory
        self.sha256 = sha256  # pinned for firmware images; licences are recorded


# PC acceptance used SeaBIOS 1.17.0 and SeaVGABIOS 1.16.2. The two
# ROMs came from different releases, so each member pins its own
# release and digest to reproduce the tested bytes.
PROJECTS = {
    "seabios": {
        "images": {
            # 256-KiB PC BIOS built with roms/config.seabios-256k.
            "bios-256k.bin": Member("11.1.3", "pc-bios/bios-256k.bin",
                                    "ae6f6aa973aaccc143f57aa960fb035fd9de4daee4ad0cd713322f8c259e7650"),
            # Standard-VGA (PCI 1234:1111) option ROM built with roms/config.vga-stdvga.
            "vgabios-stdvga.bin": Member("8.1.1", "pc-bios/vgabios-stdvga.bin",
                                         "e13dafa0bd55d3d8632f278d87272122db18cbd5675307002c28636d597e2d1e"),
        },
        "versions": {"bios-256k.bin": "rel-1.17.0-0-gb52ca86e094d-prebuilt.qemu.org",
                     "vgabios-stdvga.bin": "rel-1.16.2-0-gea1b7a073390-prebuilt.qemu.org"},
        "build_configs": {"bios-256k.bin": "roms/config.seabios-256k",
                          "vgabios-stdvga.bin": "roms/config.vga-stdvga"},
        "licenses": {"COPYING": Member("11.1.3", "roms/seabios/COPYING"),
                     "COPYING.LESSER": Member("11.1.3", "roms/seabios/COPYING.LESSER")},
        "license": "GNU LGPLv3 (SeaBIOS source headers); see COPYING.LESSER and COPYING",
        "source": "QEMU release tarball roms/seabios/ submodule for the matching release",
    },
    "qemu-macdrivers": {
        "images": {
            # Open Firmware NDRV for standard VGA under classic Mac OS.
            "qemu_vga.ndrv": Member("11.1.3", "pc-bios/qemu_vga.ndrv",
                                    "d8697354bde8a7ac9e6fe3a5fbca03698de623e95433a59c248e8e09b882c6b8"),
        },
        "versions": {"qemu_vga.ndrv": "QemuMacDrivers 90c488d5f4a407342247b9ea869df1c2d9c8e266"},
        "build_configs": {},
        "licenses": {"COPYING": Member("11.1.3", "roms/QemuMacDrivers/COPYING")},
        "license": "GNU GPLv2 (QemuMacDrivers); see COPYING",
        "source": "QEMU release tarball roms/QemuMacDrivers/ (CodeWarrior project; not rebuilt here)",
    },
}


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def release_archive(archives, version):
    archive = archives / f"qemu-{version}.tar.xz"
    if not archive.exists():
        archives.mkdir(parents=True, exist_ok=True)
        partial = archive.with_suffix(".partial")
        subprocess.run(["curl", "-L", "--fail", "--retry", "2", "-o", str(partial),
                        QEMU_DOWNLOAD_URL.format(version=version)], check=True)
        partial.rename(archive)
    if digest_bytes(archive.read_bytes()) != QEMU_RELEASES[version]:
        raise SystemExit(f"QEMU {version} tarball hash mismatch: {archive}")
    return archive


def read_members(archive, version, paths):
    """Read selected regular files without letting archive paths choose destinations."""
    wanted = {f"qemu-{version}/{path}": path for path in paths}
    found = {}
    with tarfile.open(archive, "r:xz") as bundle:
        for entry in bundle:
            if entry.name in wanted and entry.isfile():
                found[wanted[entry.name]] = bundle.extractfile(entry).read()
                if len(found) == len(wanted):
                    break
    missing = sorted(set(paths) - set(found))
    if missing:
        raise SystemExit(f"QEMU {version} tarball lacks: {', '.join(missing)}")
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archives", type=Path, default=ROOT / "build/firmware-sources",
                        help="directory holding (or receiving) qemu-<version>.tar.xz")
    parser.add_argument("--output", type=Path, required=True,
                        help="new directory; receives seabios/ and qemu-macdrivers/")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error("output must be empty; preserve earlier extractions")

    # Group reads by release so each large tarball is decompressed once.
    requests = {}
    for project in PROJECTS.values():
        for member in [*project["images"].values(), *project["licenses"].values()]:
            requests.setdefault(member.release, set()).add(member.path)
    contents = {}
    archives = {}
    for version, paths in sorted(requests.items()):
        archives[version] = release_archive(args.archives.resolve(), version)
        for path, data in read_members(archives[version], version, sorted(paths)).items():
            contents[(version, path)] = data

    for name, project in PROJECTS.items():
        directory = output / name
        directory.mkdir(parents=True)
        images = {}
        for published, member in project["images"].items():
            data = contents[(member.release, member.path)]
            if digest_bytes(data) != member.sha256:
                raise SystemExit(f"{published} differs from the tested image in QEMU {member.release}")
            (directory / published).write_bytes(data)
            images[published] = {
                "sha256": member.sha256, "bytes": len(data),
                "upstream_version": project["versions"][published],
                "qemu_release": member.release,
                "qemu_release_sha256": QEMU_RELEASES[member.release],
                "qemu_member": member.path,
                "qemu_build_config": project["build_configs"].get(published),
            }
        for published, member in project["licenses"].items():
            (directory / published).write_bytes(contents[(member.release, member.path)])
        manifest = {"complete": True, "kind": "qemu-prebuilt", "license": project["license"],
                    "source": project["source"], "images": images,
                    "licenses": sorted(project["licenses"])}
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Extracted QEMU prebuilt firmware into {output}")


if __name__ == "__main__":
    main()
