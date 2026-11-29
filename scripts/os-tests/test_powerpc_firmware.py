#!/usr/bin/env python3
"""Execute the linked, pinned OpenBIOS 750 cache helper with the real backend.

This checks firmware initialization, not Mac OS or Linux boot acceptance.
The fixture is produced by build_powerpc_firmware.py; no downloads are needed.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_powerpc_firmware import ARCHIVE_SHA256, PATCHES, REVISION, ROOT, digest
from test_powerpc_firmware_probe import INSTRUCTION_LIMIT, RESET_VECTOR, named_value, rom

HID0_NHR = 1 << 16
HID0_DCE = 1 << 14  # HID0[17]: data cache enable; DCFI (bit 10) self-clears.
HELPER_BYTES = 8 * 4  # Reviewed eight-instruction PPC32 helper; no relocations.
TIMEOUT_SECONDS = 60


def linked_helper(image: bytes, address: int) -> bytes:
    assert image[:7] == b"\x7fELF\x01\x02\x01", "expected ELF32 big endian"
    header = struct.unpack_from(">16sHHIIIIIHHHHHH", image)
    assert header[1:3] == (2, 20), "expected executable PowerPC ELF"
    program_offset, entry_bytes, count = header[5], header[9], header[10]
    assert entry_bytes == 32
    for index in range(count):
        kind, offset, virtual, physical, size, _, flags, _ = struct.unpack_from(
            ">IIIIIIII", image, program_offset + index * entry_bytes)
        if kind != 1 or not virtual <= address < virtual + size:
            continue  # PT_LOAD: only file-backed instructions are eligible.
        assert virtual == physical and flags & 1, "helper must be executable identity ROM"
        relative = address - virtual
        assert relative + HELPER_BYTES <= size and offset + size <= len(image)
        return image[offset + relative:offset + relative + HELPER_BYTES]
    raise AssertionError("linked helper is absent from firmware load bytes")


def fixture(helper: bytes, initial_hid0: int) -> tuple[bytes, int]:
    words = [
        0x3c600000 | (initial_hid0 >> 16),  # lis r3,HID0 high half.
        0x60630000 | (initial_hid0 & 0xffff),  # ori r3,r3,HID0 low half.
        0x7c70fba6,  # mtspr HID0,r3: test both disabled and already-enabled entry.
        0x39002000,  # li r8,0x2000: aligned 32-byte RAM cache block.
        0x3920ffff,  # li r9,-1: nonzero contents and adjacent guard words.
    ]
    # stw r9,displacement(r8): fill all eight words, plus guards on either side.
    words.extend(0x91280000 | (offset & 0xffff) for offset in range(-4, 36, 4))
    words.append(0x7cac42e6)  # mftb r5: before call, functional instruction ticks.
    call_index = len(words)
    words.append(0)  # Patched below to bl helper; relative, four-byte aligned.
    words.extend([
        0x7ccc42e6,  # mftb r6: distinguish early return from cache invalidation path.
        0x7d50faa6,  # mfspr r10,HID0: read back enabled cache and preserved NHR.
        0x3908000c,  # addi r8,r8,12: dcbz must align its effective address down.
        0x7c0047ec,  # dcbz 0,r8: must complete without an alignment exception.
        0x8168fff0,  # lwz r11,-16(r8): guard immediately before the cache block.
        0x81880014,  # lwz r12,20(r8): guard immediately after the cache block.
    ])
    # lwz r16..r23,displacement(r8): expose every zeroed word in final diagnostics.
    for index in range(8):
        words.append(0x80080000 | ((16 + index) << 21) | ((index * 4 - 12) & 0xffff))
    stop_pc = RESET_VECTOR + len(words) * 4
    words.append(0x48000000)  # b .: bounded probe success marker, never OS success.
    words[call_index] = 0x48000001 | ((len(words) - call_index) * 4)
    words.extend(struct.unpack(">8I", helper))
    return rom(words), stop_pc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    summary_path = args.output / "summary.json"
    summary_path.write_text(json.dumps({"passed": False}) + "\n")
    manifest = json.loads((args.fixture / "manifest.json").read_text())
    assert manifest["complete"] and manifest["revision"] == REVISION
    assert manifest["source_sha256"] == ARCHIVE_SHA256
    for name in PATCHES:
        assert manifest["patches"][name] == digest(ROOT / "firmware/openbios/patches" / name), name
    image_path = args.fixture / "openbios-ppc.elf"
    assert digest(image_path) == manifest["firmware_sha256"]
    helper = linked_helper(image_path.read_bytes(), manifest["helper_address"])
    assert hashlib.sha256(helper).hexdigest() == manifest["helper_sha256"]
    assert helper == (args.fixture / "dcache-helper.bin").read_bytes()
    reports = []
    for name, initial, helper_instructions in (
        ("disabled", HID0_NHR, 8),
        ("already_enabled", HID0_NHR | HID0_DCE, 3),
    ):
        image, stop_pc = fixture(helper, initial)
        path = args.output / f"{name}.elf"
        path.write_bytes(image)
        result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                                capture_output=True, timeout=TIMEOUT_SECONDS)
        (args.output / f"{name}.stdout").write_bytes(result.stdout)
        (args.output / f"{name}.stderr").write_bytes(result.stderr)
        log = result.stderr.decode("utf-8")
        assert result.returncode == 124 and not result.stdout, name
        assert named_value(log, "instruction budget exhausted at PC=") == stop_pc, name
        assert named_value(log, "attempted instructions=") == INSTRUCTION_LIMIT
        assert named_value(log, "HID0") == HID0_NHR | HID0_DCE
        registers = {int(index, 16): int(value, 16) for value, index in
                     re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.M)}
        # Difference includes bl and the second mftb. Already-enabled entry must
        # return before writing DCFI, which could discard dirty hardware data.
        assert registers[6] - registers[5] == helper_instructions + 2, name
        assert registers[10] == HID0_NHR | HID0_DCE, name
        assert registers[11] == registers[12] == 0xffffffff, name
        assert all(registers[index] == 0 for index in range(16, 24)), name
        reports.append({"entry": name, "rom_sha256": hashlib.sha256(image).hexdigest(),
                        "helper_instructions": helper_instructions, "stop_pc": stop_pc})
    summary_path.write_text(json.dumps({"passed": True,
        "scope": "linked 750 cache initialization and dcbz; no OS acceptance",
        "firmware_sha256": manifest["firmware_sha256"],
        "probe_sha256": digest(args.probe), "fixtures": reports}, indent=2) + "\n")
    print("OpenBIOS: linked 750 cache helper, preserved HID0, early return and dcbz passed")


if __name__ == "__main__":
    main()
