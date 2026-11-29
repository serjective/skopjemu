# Guest firmware

This directory holds every guest firmware image Skopjemu's machines use, along
with each image's provenance, licence and rebuild instructions. These images
are the one deliberate exception to keeping generated binaries under `build/`.
Each one is either our build from pinned sources plus the patches here, or an
upstream release binary pinned by hash. `firmware/firmware.py verify` checks every
file against the manifest that its producer wrote.

| Directory | Used by | Image | Upstream | Produced by | Licence |
|---|---|---|---|---|---|
| `edk2/armvirt` | `skopjemu-aarch64` UEFI (`--firmware`, `--uefi-vars`) | `QEMU_EFI.fd`, `QEMU_VARS.fd` | EDK II `edk2-stable202302` ArmVirtQemu, DEBUG, 1920×1080 GOP | `scripts/firmware/build_uefi.py` (macOS) | BSD-2-Clause-Patent |
| `edk2/armvirt-secure` | Secure Boot/TPM profile | same | as above, plus authenticated variables, Secure Boot and TCG2 with the CRB binding | same | same, plus OpenSSL |
| `edk2/armvirt-secure-2880x1800` | Windows Arm64 profile | same | as `armvirt-secure`, with a 2880×1800 boot mode | same | same |
| `openbios` | `skopjemu-ppc --firmware` | `openbios-ppc.elf` | OpenBIOS `af97fd7` (QEMU 8.1.1's revision), `qemu-ppc` | `scripts/firmware/build_powerpc_firmware.py` (Linux) | GPLv2 |
| `seabios` | `skopjemu-x86`/`-x64` `--bios`, `--vga-bios` | `bios-256k.bin`, `vgabios-stdvga.bin` | SeaBIOS 1.17.0, SeaVGABIOS 1.16.2 | QEMU 11.1.3 / 8.1.1 release binaries | LGPLv3 |
| `qemu-macdrivers` | `skopjemu-ppc --vga-ndrv` | `qemu_vga.ndrv` | QemuMacDrivers `90c488d5` | QEMU 11.1.3 release binary | GPLv2 |

Both PowerMac and PC images run as-is. The Arm64 EDK II volumes are committed
unpadded, about 2.75 MiB per variant. `--firmware` and `--uefi-vars` require
exact 64-MiB ArmVirt flash banks. The ordinary project build prepares those
banks and publishes this firmware tree beside its executables, at
`build/debug/firmware/` or `build/release/firmware/`.

## Use

```sh
python3 firmware/firmware.py verify     # images, manifests, patches, licences
yugoc build --release                 # includes the runtime firmware bundle
mkdir -p private/arm-vm
cp -n build/release/firmware/edk2/armvirt/vars-template.fd private/arm-vm/vars.fd
build/release/skopjemu-aarch64 --uefi-vars private/arm-vm/vars.fd
```

The build's `scripts/build-support/stage_firmware.py` copies the committed
resources, manifests, patches and licences and runs the existing preparation
step. For standalone preparation, `python3 firmware/firmware.py prepare`
still writes `build/firmware/edk2/<variant>/`.
`prepare` appends erased flash (`FFh`) to each volume and checks the result
against the builder's padded SHA-256. It rewrites only changed banks. Copy
`vars-template.fd` once per VM and keep that copy. Never boot the template
itself: it is the pristine store, and preparing again overwrites it.
The OS suites in `tests/build/os.yugo` prepare the banks they need and default
their UEFI inputs to `armvirt` and `armvirt-secure`.

The UEFI builds use [`assets/skopjemu.png`](../assets/skopjemu.png) as their
centred boot logo. The builder converts it to EDK II's BMP format, composites
transparency onto black, and reduces it only as needed to fit half the preferred
display width and height. Artwork and converter hashes are part of each
manifest; changing either requires rebuilding all three variants.

The EDK II compiler maps source filenames to relative paths. The
`edk2-build-paths.patch` patch keeps only module basenames in PE/COFF CodeView
records, so published firmware does not expose the host's home or checkout
directory. Assertions retain source locations and loader diagnostics retain
module names. Before publishing the volumes, the builder checks every uncompressed
EFI module for host paths, including UTF-16 strings; checking compressed flash
images alone cannot detect paths inside DXE modules. Manifests record the patch
hash, path policy and number of checked modules.

```sh
build/release/skopjemu-x86 --disk DISK --disk-ephemeral
build/release/skopjemu-ppc --cdrom ISO --display cocoa
```

PC selects bundled SeaBIOS/VGA when no kernel or BIOS is specified. PowerMac
selects OpenBIOS and, with a display, NDRV when no firmware is specified.
Arm's `--uefi-vars` can omit `--firmware` to select the generic `armvirt` code;
the writable variables path is always explicit. Choose a Secure Boot variant
with an explicit code path and a private copy of its matching variable template.
Apple Virtualization uses Apple's firmware and does not use this bundle.

Explicit paths remain authoritative. An explicit custom PC BIOS or PowerMac
ROM retains opt-in `--vga-bios`/`--vga-ndrv`, respectively. Automatic lookup uses
`firmware/` beside the launched executable, then beside its resolved symlink
target, followed by `firmware/` and `build/firmware/` under the current working
directory. Missing files allow fallback; unreadable or malformed selected files
fail. Copy the executables and the dereferenced firmware directory together
when moving a build; lookup works independently of the current directory.
No host-installed firmware paths are searched.

`firmware/openbios` is also a complete fixture directory for
`scripts/os-tests/test_powerpc_firmware.py` and `scripts/probes/probe_powerpc_macos.py`.

## Rebuild and publish

Build into a fresh directory under `build/`, validate the result, then copy only
the files listed for that directory. Run `python3 firmware/firmware.py verify`
before committing. A patch change requires republishing the affected images in
the same change, and `verify` fails until you do. Git history keeps earlier images.

### EDK II (macOS)

The builder needs Python 3.12+, Xcode command-line tools, LLVM Clang, `llvm-ar`,
`llvm-objcopy`, `llvm-objdump` and the ELF linker `ld.lld`. EDK II itself needs
a separate Python 3.9–3.11 interpreter because this release uses the removed
`imp` module. Override `--llvm-bin`, `--linker` and `--python` as needed.
The committed variants used Homebrew Clang 22.1.1, LLD 21.1.8 and `/usr/bin/python3` 3.9:

```sh
L="$HOME/.homebrew/bin/ld.lld"
python3 scripts/firmware/build_uefi.py --output build/firmware-builds/edk2-armvirt --linker "$L" --jobs 4
python3 scripts/firmware/build_uefi.py --output build/firmware-builds/edk2-armvirt-secure --linker "$L" \
  --jobs 4 --secure-boot --tpm
python3 scripts/firmware/build_uefi.py --output build/firmware-builds/edk2-armvirt-secure-2880x1800 \
  --linker "$L" --jobs 4 --secure-boot --tpm --display-resolution 2880x1800
for v in armvirt armvirt-secure armvirt-secure-2880x1800; do
  cp build/firmware-builds/edk2-$v/{QEMU_EFI.fd,QEMU_VARS.fd,manifest.json} firmware/edk2/$v/
done
```

The builder downloads its four pinned source archives unless they are already
present in the output directory. Its manifest records archive, patch, logo, tool,
unpadded and padded hashes. Rebuilds are not promised to be byte-identical.
Validate with the `uefi_*`, `pci_uefi_boot`, `usb_uefi_*` and security tests in
`tests/build/os.yugo`. The 2880×1800 variant
also needs `scripts/os-tests/test_uefi_display.py --expected-resolution 2880x1800`.

### OpenBIOS (Linux)

The builder needs GCC, Make, `xsltproc`, `toke`, `patch` and a PowerPC GNU cross
toolchain (`powerpc-linux-gnu-` by default). On macOS, use a Linux VM such as
Lima's Ubuntu, where the home directory is mounted read-only:

```sh
curl -L --fail -o build/firmware-sources/openbios-af97fd7.tar.gz \
  https://codeload.github.com/openbios/openbios/tar.gz/af97fd7af5e7c18f591a7b987291d3db4ffb28b5
# $PWD expands on the host (same path in the VM); ~ expands in the VM.
limactl shell default -- bash -c "python3 -B '$PWD/scripts/firmware/build_powerpc_firmware.py' \
  --archive '$PWD/build/firmware-sources/openbios-af97fd7.tar.gz' --output ~/openbios-new"
mkdir -p build/firmware-builds/openbios-new
limactl shell default -- bash -c 'tar -C ~/openbios-new -cf - .' | tar -xf - -C build/firmware-builds/openbios-new
cp build/firmware-builds/openbios-new/{openbios-ppc.elf,dcache-helper.bin,manifest.json} firmware/openbios/
```

The output directory also keeps the unstripped ELF, disassembly, configuration
and log for diagnosis. Those files are not committed. The builder's manifest
says `"acceptance": "not run"` because it records only the build. The committed
ROM, SHA-256 `b44b00da…`, was validated with Mac OS 9.2.1 CD-to-Finder and
installation runs. Validate replacements with
`scripts/os-tests/test_powerpc_firmware.py` and the Release Mac OS probe.

### SeaBIOS and SeaVGABIOS

The committed ROMs are QEMU's prebuilt `pc-bios/` images. They are byte-identical
to those used for the MS-DOS 6.22, Windows 3.1 and Windows 95 Setup runs.
The BIOS comes from QEMU 11.1.3 and
the VGA ROM from QEMU 8.1.1, because the tested VGA ROM predates QEMU's move to
SeaVGABIOS 1.17.0. To recreate the exact files from the pinned release tarballs:

```sh
python3 scripts/firmware/extract_qemu_firmware.py --output build/firmware-builds/qemu-prebuilt
```

The script downloads missing tarballs into `build/firmware-sources/` and checks
their pinned SHA-256s. It then writes `seabios/` and `qemu-macdrivers/` with the
same images, licences and manifests as this directory.

To change SeaBIOS, rebuild from the same releases' `roms/seabios` sources with
QEMU's `config.seabios-256k` and `config.vga-stdvga`. Run this on Linux with an
x86-64 GNU cross compiler (Ubuntu: `gcc-x86-64-linux-gnu`):

```sh
python3 scripts/firmware/extract_qemu_firmware.py --output build/firmware-builds/qemu-check  # fetches tarballs
limactl shell default -- bash -c "python3 -B '$PWD/scripts/firmware/build_seabios.py' \
  --archives '$PWD/build/firmware-sources' --output ~/seabios-new --jobs 4"
mkdir -p build/firmware-builds/seabios-new
limactl shell default -- bash -c 'tar -C ~/seabios-new -cf - --exclude "./src-*" --exclude "./build-*" .' \
  | tar -xf - -C build/firmware-builds/seabios-new
```

Banners end in `-skopjemu`, and images differ from QEMU's bytes. Before
replacing `firmware/seabios`, boot at least the MS-DOS image with the new pair
and run `pc_seabios_boot_order` against the new BIOS. Copy only the two ROMs,
`COPYING`, `COPYING.LESSER` and `manifest.json`.

### QEMU VGA NDRV

`qemu_vga.ndrv` is QEMU's prebuilt classic Mac OS driver. Its upstream project
builds with CodeWarrior on classic Mac OS, and we do not rebuild it.
`extract_qemu_firmware.py` recreates the exact file.

## Licences and source

Licence texts are next to the images: `edk2/licenses/` covers EDK II, its
OpenSSL and its Brotli sources. `openbios/COPYING` is GPLv2, `seabios/COPYING.LESSER`
with `COPYING` is LGPLv3, and `qemu-macdrivers/COPYING` is GPLv2. The corresponding
sources are the pinned upstream archives named in each manifest, plus the patches
here. Anyone distributing these binaries outside this repository must also make
those archives available. Keep `build/firmware-sources/` and the EDK II builder's
downloaded archives with any public release.
