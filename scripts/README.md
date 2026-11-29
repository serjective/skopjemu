# Scripts

Helper scripts for building, running, testing and measuring Skopjemu. Emulator
logic stays in Yugolang under `src/`; these scripts drive the built executables,
prepare their inputs or check their output. Run them from the repository root,
for example `python3 scripts/vm/vm.py run private/windows.json`.

| Folder | Contents |
|---|---|
| `vm/` | User-facing control: the saved-profile launcher (`vm.py`, `vm_config.py`, `vm_process.py`), the monitor client (`monitor.py`), the MCP adapter (`skopjemu_mcp.py`) and stopped-session diagnostics (`diagnostic_capture.py`). |
| `tests/` | The shared `run_tests.py` entry point for the eight broad suites, their internal check drivers, IR-growth checks, contract verifiers and support modules. Membership lives in `tests/catalogue.json`; the build script (`tests/build/`) owns commands and build dependencies. |
| `os-tests/` | Drivers that boot a guest operating system or real firmware: the opt-in `os` suites (`tests/build/os.yugo`) and the manual OS acceptance runs, plus the shared `test_linux.py` and `test_uefi.py` guest drivers. |
| `probes/` | Evidence collection for guests Skopjemu does not yet support fully, such as Windows and Mac OS. |
| `guest-images/` | Builders for guest disks, initramfs fixtures, installers and Secure Boot material. |
| `firmware/` | The documented builders and extractors for the committed images in `firmware/` ([firmware/README.md](../firmware/README.md)). |
| `generators/` | Independent generators for checked-in test vectors and tables, and the synthetic AArch64 guests that `build_guests.py` assembles for the `guests` target. |
| `build-support/` | Toolchain snapshot, preflight probes, binding generation, the checkpoint identity and the Dock icon tool. |

Guest-image, generator and test drivers are grouped by what they are for, not
by guest architecture; file names keep their machine prefix (`test_pc_*`,
`build_powerpc_*`).

Benchmark runners and their analysis tools live in the ignored
`private/benchmarks/` directory. Shared report parsers used by official checks
remain here as `tests/desktop_profile.py` and `tests/shared_fs_profile.py`.

## Imports across groups

Many scripts reuse another script's code: test drivers drive guests
through `os-tests/test_linux.py`'s `Guest`, and most monitor tests use
`vm/monitor.py`. Python only searches the running script's own folder, so a
script that imports from another group first imports `script_paths`:

```python
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from monitor import Client
from test_linux import Guest, PROMPT, ROOT
```

`script_paths.py` puts every group on `sys.path` directly after the running
script's folder. A group that imports from other groups holds an identical copy,
since a script cannot find a shared copy before its path is set up. Modules
keep plain names (`import monitor`, not `import vm.monitor`) and therefore must
be unique across all groups. The `script_layout` case in `test_host`
(`tests/test_script_layout.py`) checks those rules, keeps the copies identical,
and checks that the `scripts/` paths the build script and the documentation name are
current. Scripts in `private/oracle/` reach these groups through their own
`tracked_scripts.py`; `private/benchmarks/` has a local `script_paths.py` that
locates the tracked groups from the repository root.

Locate another script through its module (`Path(desktop_control.__file__)`) or
its group path (`ROOT / "scripts/vm/vm.py"`), not as a sibling of the running
script, unless both are in the same group.
