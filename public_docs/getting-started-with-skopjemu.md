# Getting started with Yugo and Skopjemu

**Human Note**: These instructions are human-followable but it might be easier to ask an agent to compile/install Skopjemu as well as set up your VMs. For those without an AI subscription, free agents like Gemini Antigravity's free tier, OpenCode's free tier, FreeBuff (made by one of the founders of Manifold Markets; I haven't tried it), or Kilo Code (also haven't tried) should be more than capable. 


Build and install the Yugo compiler, use it to compile a small program, then
build Skopjemu and run a guest. The host instructions below require **macOS 26
or newer on Apple Silicon**, with Xcode 26 or newer (or matching Command Line
Tools), to build and run the Yugo compiler. Yugo also supports native Linux
targets; Skopjemu's current host build uses Apple's frameworks.

Yugo is the programming language and `yugoc` is its compiler and project build
driver. Skopjemu is the emulator written in Yugo. **Use CMake to build Yugo,
then use `yugoc build` to build Skopjemu.**

## Get the source and host tools

The Yugo repository is [serjective/yugo](https://github.com/serjective/yugo).
Cloning requires repository access until it is made public. A complete supplied
source archive works too. The examples use these locations for Yugo and your
Skopjemu checkout; change them to match your directories:

```sh
YUGO_SOURCE="$HOME/src/yugolang"
SKOPJEMU_SOURCE="$HOME/src/skopjemu"
```

For a fresh Yugo checkout, when repository access is available:

```sh
mkdir -p "$HOME/src"
git clone https://github.com/serjective/yugo.git "$YUGO_SOURCE"
```

Skip cloning if you already have the source. Obtain a complete Skopjemu source
checkout or archive and put it at `SKOPJEMU_SOURCE` before its build steps below.

The Yugo directory must contain `CMakeLists.txt`, `CMakePresets.json`, `stdlib/`,
`runtime/` and `tools/`, including binary assets supplied with the source. The
Skopjemu directory must include `yugo.toml`, `build.yugo` and the committed
`firmware/` images. Keep these trees intact.

Install Apple's command-line tools if needed:

```sh
xcode-select --install
```

Install [Homebrew](https://brew.sh/) using its current instructions, then install
the dependencies. Yugo requires **LLVM and Clang 22.x**. Use the versioned
[LLVM 22](https://formulae.brew.sh/formula/llvm@22) and
[LLD 22](https://formulae.brew.sh/formula/lld@22) packages so a future Homebrew
upgrade does not select an unsupported LLVM major version:

```sh
brew install cmake ninja llvm@22 lld@22 python pkgconf libslirp zstd

YUGO_LLVM_PREFIX="$(brew --prefix llvm@22)"
YUGO_LLD_PREFIX="$(brew --prefix lld@22)"
YUGO_PYTHON="$(brew --prefix)/bin/python3"
export PATH="$YUGO_LLVM_PREFIX/bin:$YUGO_LLD_PREFIX/bin:$(brew --prefix)/bin:$PATH"

cmake --version
"$YUGO_PYTHON" --version
pkg-config --modversion slirp libzstd
xcrun --show-sdk-path
```

Use CMake 3.28+, Python 3.11+, libslirp 4.7+ and libzstd 1.5+. Yugo itself
requires a C++20 compiler and a standard library with floating-point
`std::from_chars` and `std::to_chars`; Apple's implementation requires the
macOS 26 toolchain and deployment target. The selected LLVM libraries provide
Yugo's native code generator. Skopjemu uses SDK zlib.

Keep this shell open for the commands below. The variables and `PATH` setting
apply to this shell; recreate them if you start another terminal. QEMU and
proof solvers are not required for an ordinary Skopjemu build or the included
guest example.

## Build Yugo

Configure and build the native Release toolchain, including its binding generator:

```sh
cd "$YUGO_SOURCE"
cmake --preset release \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=26.0 \
  -DLLVM_DIR="$YUGO_LLVM_PREFIX/lib/cmake/llvm" \
  -DClang_DIR="$YUGO_LLVM_PREFIX/lib/cmake/clang" \
  -DYUGO_ELF_LINKER="$YUGO_LLD_PREFIX/bin/ld.lld"
cmake --build --preset release --parallel 2

YUGOC="$YUGO_SOURCE/build/release/yugoc"
"$YUGOC" --version
ctest --preset release -R '^yugo_(async|borrow)_policy_tests$'
```

Two build jobs limit memory use; increase the count if your host has room.
The default configuration fetches Catch2 3.8.1 for compiler tests, so initial
configuration needs network access unless its source is supplied locally.
`ctest --preset release` runs the full set registered for the Release policy;
the command above is a shorter policy check.

The build produces `yugoc`, `yugo-bindgen`, `yugo-lsp`, `yugodbg` and runtime
archives under `build/release/`. The Release preset requires borrow checking
and disables user async. Keep these defaults for this workflow. A frontend-only
Yugo build cannot compile Skopjemu's native executables or generate its C bindings.

The compiler's Release build and a program's Release build are separate choices.
This step optimizes the compiler. `yugoc build --release` later selects the
Skopjemu Release profile.

### Install Yugo for general use

You can use the source-tree executable directly, or install the complete
toolchain into a directory you own:

```sh
cmake --install "$YUGO_SOURCE/build/release" --prefix "$HOME/.local/yugo"
export PATH="$HOME/.local/yugo/bin:$PATH"
yugoc --version
```

Add the `PATH` line to your shell configuration to retain it in later sessions.
Keep the installed `bin/` and `lib/` layout together: the compiler needs its
standard library, runtime, build API and binding generator. Copying `yugoc`
alone is not a complete installation. Keep the LLVM libraries it links against
installed too.

The remaining examples use the explicit `YUGOC` variable, so a shell alias or
another compiler on `PATH` cannot change which compiler they invoke.

## Use Yugo

In a directory for your own examples, save this as `hello.yugo`:

```yugo
func main() {
    print("Hello from Yugo!")
}
```

Check it, interpret it, and compile and run it:

```sh
"$YUGOC" --check hello.yugo
"$YUGOC" --interpret hello.yugo
"$YUGOC" --run hello.yugo
```

The last two commands print `Hello from Yugo!`. `--check` reports diagnostics
without producing an executable; `--run` compiles and executes a temporary native
program. The interpreter has a work budget and does not support every native
service, including C calls.

To keep an executable:

```sh
"$YUGOC" --profile=release hello.yugo -o hello
./hello
```

`--profile=release` selects the program's Release semantics, including wrapping
ordinary integer arithmetic. `-O2` alone selects optimization without changing
the arithmetic profile.

For a project with a manifest, create a new directory through the compiler:

```sh
"$YUGOC" new hello_project
cd hello_project
"$YUGOC" run
"$YUGOC" test
```

The scaffold includes `yugo.toml`; it has no tests until you add `@test`
functions. Use `yugoc --help` for compiler commands. Yugo's
[build guide](https://github.com/serjective/yugo/blob/main/docs_public/building.md)
covers Linux setup and optional tools. Its
[project build reference](https://github.com/serjective/yugo/blob/main/docs_public/yugo-build-system.html)
describes project builds. These files are also included under `docs_public/`
in the Yugo source tree.

## Configure Skopjemu

Return to the emulator checkout:

```sh
cd "$SKOPJEMU_SOURCE"
```

Local build settings belong in **`yugo.local.toml`**, which is ignored by Git.
For a new file on a standard Apple Silicon Homebrew installation, start with:

```toml
[options]
clang = "/opt/homebrew/opt/llvm@22/bin/clang"
homebrew = "/opt/homebrew"
python = "/opt/homebrew/bin/python3"
```

Use the paths printed by `brew --prefix llvm@22` and `brew --prefix` if your
installation differs. An explicit Python path avoids accidentally selecting
macOS's older system Python. If the file already exists, merge these settings
into its existing `[options]` table and preserve its other settings. Do not
duplicate a TOML table.

Live mode is the default. Both modes retain borrow checking and the executable
signing required for Apple's frameworks and the JIT.

### Live mode (default)

Use the compiler you built without creating a snapshot or setting a toolchain
mode:

```sh
YUGOC="$YUGO_SOURCE/build/release/yugoc"
```

A complete installed compiler, such as `$HOME/.local/yugo/bin/yugoc`, can also
be selected. Live mode uses that compiler's standard library, runtime, build API
and sibling `yugo-bindgen`. Keep them from a compatible build. Compiler and
library changes invalidate the relevant cached build actions; compiler changes
also refresh checkpoint compatibility identities. Finish rebuilding Yugo before
starting a Skopjemu build.

For an existing checkout that selected snapshot mode, remove its
`toolchain-mode = "snapshot"` option or change the value to `"live"`. Remove
the local `[toolchain.skopjemu]` table if it is no longer needed. Yugo verifies
configured snapshot pins before reading project options, so an invalid pin still
fails even when live mode is selected.

### Snapshot mode for compiler and emulator development

An isolated snapshot is useful when developing Yugo and Skopjemu together: later
compiler rebuilds do not change the tools used for the emulator's builds, tests
and proofs. Create a snapshot after Yugo finishes building:

```sh
"$YUGO_PYTHON" scripts/build-support/snapshot_toolchain.py \
  --source "$YUGO_SOURCE" --output build/toolchain
```

The script prints JSON with `snapshot_sha256`. Add this separate table to
`yugo.local.toml`, replacing the placeholder with that value:

```toml
[toolchain.skopjemu]
path = "build/toolchain"
snapshot-sha256 = "<snapshot_sha256 printed by the snapshot script>"
```

Under the existing `[options]` table, explicitly select snapshot mode:

```toml
toolchain-mode = "snapshot"
```

Select the snapshot's own compiler:

```sh
YUGOC="$PWD/build/toolchain/bin/yugoc"
```

Reuse an existing compatible snapshot. The snapshot builder refuses to overwrite
an existing output directory. When changing compiler versions, choose a new
directory, then update both the path and hash in `yugo.local.toml`. The snapshot
source is a Yugo checkout with `build/release/`, not an installed `bin/` directory.

To temporarily override the local mode, pass `--option toolchain-mode=live` or
`--option toolchain-mode=snapshot` on each `build` and `test` invocation. Snapshot
mode still requires a configured snapshot; live mode uses the compiler you invoke.

## Build and check Skopjemu

From the Skopjemu root, with `YUGOC` selected above:

```sh
"$YUGOC" build --release
"$YUGOC" build guests
"$YUGO_PYTHON" firmware/firmware.py verify
"$YUGOC" test --release harness script_layout device_contracts
```

Release executables and their firmware bundle appear in `build/release/`.
`build guests` creates the small freestanding AArch64 fixtures in `build/guests/`,
including both O0 and O2 variants. It does not download or install an operating
system. Rebuild guests after guest-source changes. The ordinary emulator build
performs no package downloads.

The last command runs focused checks of the build harness, script layout and
device contracts. For the standard suites, including component cases at their
registered optimization levels, run:

```sh
"$YUGOC" test
"$YUGO_PYTHON" scripts/tests/run_tests.py --release --kind checks --yugoc "$YUGOC"
```

Operating-system tests are separate opt-in cases and require external fixtures.
Use Release for full OS boots through a software interpreter. Formal proof
commands also have additional solver or proof-assistant requirements.

| Command | Purpose |
| --- | --- |
| `"$YUGOC" build` | Build Debug products in `build/debug/` |
| `"$YUGOC" build --release` | Build Release products |
| `"$YUGOC" build skopjemu-aarch64 skopjemu-x86 --release` | Build selected launchers and their dependencies |
| `"$YUGOC" build --list` | List normal and on-request targets |
| `"$YUGOC" test NAME...` | Run selected cases or suite labels |
| `"$YUGOC" build --plan` | Inspect the planned actions and tests |

The build automatically generates C bindings and signs the relevant executables.
Run the published programs rather than intermediate unsigned artifacts.

## Choose a launcher

The executables below live in `build/release/`. Skopjemu implements subsets of
these machines; compatibility depends on the guest and its device requirements.

| Guest or machine | Executable | Execution choices |
| --- | --- | --- |
| AArch64 virt | `skopjemu-aarch64` | `interp`, `jit`, `hvf`; Linux and UEFI require HVF |
| 16-bit and 32-bit PC | `skopjemu-x86` | `interp`, `jit` |
| PC with x86-64 support | `skopjemu-x64` | `interp`, `jit` |
| PowerPC 750 and PowerMac G3 | `skopjemu-ppc` | `interp`, `jit` |
| Arm64 using Apple's virtual machine devices | `skopjemu-apple-virt` | Apple Virtualization.framework |

The interpreter executes instructions in software. The JIT translates supported
instructions into host Arm64 code and retains interpreter fallback. HVF uses
Apple's Hypervisor.framework for Arm64 execution while Skopjemu supplies the
devices. The Apple Virtualization launcher instead uses Apple's machine and
device implementation. x86 and PowerPC use software emulation.

There is no combined `skopjemu` executable. Use `skopjemu-x86` or `skopjemu-x64`
for older recipes naming `skopjemu-pc`, according to the guest's CPU requirements.
`skopjemu-user` and `skopjemu-x86-test` run CPU fixtures rather than full operating
systems. `skopjemu-img`, `skopjemu-mgnt` and `skopjemu-switch` provide disk-image,
saved-profile and virtual-switch utilities; each has its own `--help`.

## Run the included guest

This first run needs no external OS image:

```sh
build/release/skopjemu-aarch64 \
  --backend interp --image build/guests/kernel_O2.elf
```

The guest exercises paging, userspace, syscalls, faults and timer interrupts,
prints `PASS: paging, EL0, syscall, faults, timer`, then shuts down. Keep its
default 64 MiB RAM. Change `interp` to `jit` or `hvf` to try the other engines.

For an interactive guest:

```sh
build/release/skopjemu-aarch64 \
  --backend hvf --image build/guests/monitor_O2.elf
```

At `skopje>`, press `?` for help or `q` to shut down. These are single-key commands.

## Boot your own operating system

Guest kernels, disks and installation media are separate inputs. Replace
`/path/to/...` below with your files. Run host commands from the Skopjemu root;
commands entered after a guest shell prompt run inside that guest.

### Arm64 Linux

Use an uncompressed little-endian Arm64 Linux `Image` with 4 KiB pages and support
for the Arm virt devices, including PL011 serial, GICv3, PSCI and the architectural
timer. For a serial shell, supply an AArch64 static BusyBox:

```sh
"$YUGO_PYTHON" scripts/guest-images/build_linux_initramfs.py \
  --busybox /path/to/aarch64/busybox --output build/linux/shell.cpio
build/release/skopjemu-aarch64 --backend hvf \
  --kernel /path/to/aarch64/Image --initrd build/linux/shell.cpio \
  --ram-mib 256
```

For a musl-linked BusyBox, add `--musl /path/to/ld-musl-aarch64.so.1` to the
initramfs builder. It packages supplied binaries without downloading them.
At `skopjemu-linux#`, try `uname -m`, then `poweroff -f`. This filesystem is
in memory; changes disappear when the guest stops. The default console is
`ttyAMA0`; `--append` replaces the entire kernel command line.

### Arm64 UEFI

The build already prepares the bundled EDK II code and variable templates.
Create a private variable store once for each VM:

```sh
mkdir -p private/vms/arm64
cp -n build/release/firmware/edk2/armvirt/vars-template.fd private/vms/arm64/vars.fd
build/release/skopjemu-aarch64 --backend hvf \
  --machine virt-aarch64-v2 --ram-mib 1024 \
  --uefi-vars private/vms/arm64/vars.fd
```

Without `--firmware`, this selects the bundled generic Arm UEFI code. With no
boot disk, it enters the firmware environment. Add
`--disk /path/to/arm64-disk.qcow2 --disk-ephemeral` for an existing compatible
disk. Keep the private variables file between launches and never boot the shared
template itself.

Custom firmware filenames are allowed. `--firmware` and `--uefi-vars` select
paths; their files must have the expected format and exact 64 MiB flash-bank
size. Use the prepared bundle rather than the smaller raw source images. Secure
Boot variants need an explicit matching code path and their own variable store.
See the [firmware guide](../firmware/README.md).

### DOS and other legacy PC guests

For an existing bootable DOS disk:

```sh
build/release/skopjemu-x86 --backend jit --ram-mib 64 \
  --disk /path/to/dos-disk.raw --disk-ephemeral \
  --rtc-base localtime --display cocoa
```

SeaBIOS and VGA firmware are selected from the bundle automatically. DOS receives
keyboard and mouse input through the window. `--rtc-base localtime` matches the
clock convention used by DOS and legacy Windows.

To boot an installer CD, add `--cdrom /path/to/installer.iso --boot cdrom`.
Use a writable working disk to retain an installation. PC BIOS compatibility
remains incomplete and PC UEFI is unsupported. For Linux fixtures, inspect
`scripts/guest-images/build_pc_linux_fixture.py --help`; it needs locally supplied,
pinned packages for the selected architecture. Direct PC Linux boot uses
`--kernel BZIMAGE`, `--initrd FILE` and a `ttyS0` serial console.

### PowerMac and Apple virtualization

For a compatible Mac OS 9.2.1 CD image:

```sh
build/release/skopjemu-ppc --backend jit --ram-mib 256 \
  --cdrom /path/to/macos-9.2.1.iso --boot cdrom --display cocoa
```

The launcher selects bundled OpenBIOS and its VGA driver. This CD boot path has
reached Finder; broader compatibility and repeatable installation acceptance
remain incomplete. A CD-only launch supplies no writable hard disk.

`skopjemu-apple-virt` has a separate interface and uses Apple's firmware and
virtual devices. Its direct Linux boot needs virtio PCI and virtio console
support, with an `hvc0` console instead of PL011. Run
`build/release/skopjemu-apple-virt --help` for its boot and storage options.

## Control the VM and preserve data

With focus in the launching terminal, press **Ctrl-A**, release it, then press:

| Key | Action |
| --- | --- |
| `x` | Stop the VM and exit |
| `p` | Pause or resume |
| `r` | Reset the guest |
| `a` | Send a literal Ctrl-A to the guest |

Use the guest's shutdown command or menu when saving work. Host quit does not
shut down a guest filesystem. Serial bytes use stdin/stdout and diagnostics use
stderr. With piped stdin, terminal escapes are disabled and EOF alone does not
stop the VM.

Disks default to read-only. `--disk-ephemeral` allows temporary writes discarded
on exit. `--disk-writable` persists writes; use it with a working copy when
experimenting. These options are mutually exclusive. Firmware variables are
separate persistent state: an ephemeral disk does not discard changes to the
private UEFI variable store.

`--display cocoa` opens a guest window where the selected machine supports it.
The default is one guest pixel per host backing pixel, including Retina displays.
Resizing/scaling requires an explicit option such as `--display-scaling fit`.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| LLVM version or Clang package error during Yugo configuration | Select the LLVM 22 and Clang 22 CMake directories explicitly. |
| `tomllib` is missing | Use Python 3.11+ both for manual scripts and the `python` build option. |
| `no Yugo snapshot` | Snapshot mode was selected; configure its path/hash, or remove that option to use the default live mode. |
| Snapshot validation fails in live mode | Remove the obsolete local snapshot table, or restore the correctly pinned snapshot. |
| `yugo-bindgen`, standard library or build API is missing | Build/install the complete toolchain and retain its directory layout. |
| New Yugo source is rejected by an older snapshot | Build a compatible compiler and create a new snapshot directory, or select the rebuilt live compiler. |
| `ld.lld` is missing during guest generation | Put the LLD 22 `bin/` directory on `PATH`; the guest builder also accepts `--linker /absolute/path/to/ld.lld`. |
| `llvm-objcopy` or `llvm-objdump` is missing | Set `clang` to the LLVM 22 installation; guest tools are resolved beside that compiler. |
| Launcher or guest file is missing | Run `build --release` or `build guests`, respectively, from the emulator root. |
| Arm Linux or UEFI rejects the software backend | Use `--backend hvf`. |
| Guest boots without a serial shell | Match its console: Arm virt `ttyAMA0`, PC `ttyS0`, Apple virtualization `hvc0`. |
| VM exits with status 124 | A configured host timeout expired; inspect the guest output. |

Each launcher's `--help` is its current option reference. For project details,
see the [README](../README.md), [script guide](../scripts/README.md) and
[firmware guide](../firmware/README.md).
