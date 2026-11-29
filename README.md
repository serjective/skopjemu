<img src="./assets/skopjemu.png" width="256px"/>


Skopjemu is a computer emulator and virtualizer written in [Yugo](https://serjective.org/yugo).

It runs guest machines on macOS on Apple Silicon using software interpretation, just-in-time compilation, and Apple's Hypervisor.framework where supported.

The project is under active development. It covers modern Arm virtual machines, classic PCs, and PowerPC Macs, with different levels of compatibility for each machine and execution backend.

## Guest machines

- **AArch64.** A single-core virtual machine is the default, with an opt-in platform supporting two or four CPUs, PCI devices, and up to 8 GiB of RAM. Linux runs through hardware virtualization, with direct kernel boot or UEFI. Windows on Arm installation and desktop use have also been exercised manually.
- **x86 and x86-64.** Developing PC machines with interpreters and an ARM64 JIT for 16-, 32-, and 64-bit guests. Current tests cover Linux serial shells, storage, networking, and input. MS-DOS 6.22 reaches its command prompt, and Windows 3.1 reaches Program Manager in standard and 386 enhanced modes.
- **PowerPC.** A PowerPC 750 / PowerMac machine is under development, with an interpreter and an optional JIT. Linux boot and shutdown have been tested, and Mac OS 9.2.1 reaches Finder. Broader compatibility and repeatable installed-disk testing remain in progress.

## Devices and integration

Depending on the guest machine, Skopjemu provides:

- Storage through IDE/ATAPI, NVMe, and virtio devices, alongside PCI and USB support.
- Networking, graphics, keyboard and pointer input, and audio, including Sound Blaster and OPL emulation for the PC machines.
- Shared folders and guest-agent integration, plus terminal controls for managing a running machine.

## Correctness

Some devices and their transition state are formally proven with Yugo's verification support, with Z3 checking contracts and HOL4 checking properties that span multiple transitions.

## Build

Install Yugo and the host dependencies using the
[getting-started guide](public_docs/getting-started-with-skopjemu.md), then run:

```sh
yugoc build --release 'skopjemu-*'
yugoc build guests
```

Builds default to live mode: they use the invoking `yugoc` and its matching
standard library, runtime and binding generator. No toolchain snapshot is needed.

When developing the compiler and emulator together, an isolated snapshot keeps
compiler rebuilds from changing Skopjemu's toolchain. Select
`toolchain-mode = "snapshot"` under `[options]` in the ignored `yugo.local.toml`
and configure the snapshot path and hash as described in the guide. Builds,
tests and proofs use the same selected compiler.

## Automated builds

[Build Skopjemu](.github/workflows/build.yml) runs on pushes, pull requests, and
manual dispatches. It builds Release executables on macOS arm64 using Yugo's
initial commit, `bc6212aaab2b2840a31c5e83e077d7354ba3f86f`, from
[`serjective/yugo`](https://github.com/serjective/yugo). The workflow builds the
compiler with LLVM 22, creates an isolated toolchain snapshot, verifies the
committed firmware, and compiles the synthetic guests at O0 and O2. It does not
run the emulator acceptance suites or boot guest operating systems.

Successful runs upload a `skopjemu-macos-arm64` artifact containing a `.tar.gz`
archive and its SHA-256 checksum. Extract the archive and keep `firmware/` beside
the executables. These builds retain the build script's ad-hoc signatures and
require Homebrew's `libslirp` and `zstd` (`brew install libslirp zstd`); they are
not notarized application bundles. `BUILD-INFO.txt` records both source revisions
and the LLVM version.

To prepare a GitHub Release, commit and push the workflow and the code you want
to release, then push an unused version tag beginning with `v`, for example:

```sh
git tag -a v0.1.0 -m "Skopjemu v0.1.0"
git push origin v0.1.0
```

After the tagged build succeeds, the workflow creates a **draft release** with
`skopjemu-macos-arm64.tar.gz` and `skopjemu-macos-arm64.tar.gz.sha256` attached.
Open the draft under the repository's **Releases**, edit its notes, and click
**Publish release**. The files then appear under **Assets**. The workflow uses
GitHub's automatic token; no personal access token or extra secret is needed.

If uploading fails, rerun the failed job while the release is still a draft.
Reruns replace the draft's matching assets and refuse to change a published
release. Attach files before publishing, including when immutable releases are
enabled. Ordinary branch and pull-request builds only upload Actions artifacts.

## Plans
Short term plans is to iron out bugs, increase JIT performance, and test more OSes.

Long term plans involve 3D Acceleration and other architectures like m68k, OpenRISC, RISC-V, and more.

## Screenshots

**Windows 11 desktop**

[<img src="./assets/win11.png" alt="Windows 11 desktop with Microsoft Edge running in Skopjemu" width="800"/>](./assets/win11.png)

**Mac OS 9.2.1 desktop**

[<img src="./assets/macos9.png" alt="Mac OS 9.2.1 Finder desktop showing Skopjemu and Yugo artwork" width="800"/>](./assets/macos9.png)

**Windows 95 boot screen**

[<img src="./assets/win95bootup.png" alt="Windows 95 boot screen in Skopjemu" width="800"/>](./assets/win95bootup.png)
