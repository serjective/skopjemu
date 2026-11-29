<img src="./assets/skopjemu.png" width="256px"/>


Skopjemu is a computer emulator and virtualizer written in [Yugo](https://serjective.org/yugo).

It runs guest machines on macOS on Apple Silicon using software interpretation, just-in-time compilation, and Apple's Hypervisor.framework where supported.

The project is under active development. It covers modern Arm virtual machines, classic PCs, and PowerPC Macs, with different levels of compatibility for each machine and execution backend.

## Guest machines

- **AArch64.** A virt-aarch64 machine is supported alongside Apple.virtualization. Windows and Linux have been tested.
- **x86 and x86-64.** Interpreter and an JIT for 16-, 32-, and 64-bit guests. Linux, MS-DOS, Windows 3.1, and Windows 95 have been tested with more on the way. 
- **PowerPC.** A PowerPC 750 / PowerMac machine, with an interpreter/JIT. Linux and Mac OS 9 have been tested. 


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
