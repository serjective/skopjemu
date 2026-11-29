#!/usr/bin/env python3
"""Check exact probe budgets with independent tiny PowerPC ROMs, not OS media."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess

RESET_VECTOR = 0xFFF00100  # NewWorld ROM base + high reset exception offset.
ELF_HEADER_BYTES = 52
PROGRAM_HEADER_BYTES = 32
CODE_OFFSET = 0x100  # Four-byte aligned; no ELF sections or relocations needed.
INSTRUCTION_LIMIT = 1_000_000  # Probe CLI's smallest budget, one million attempts.
IDLE_EVENT_LIMIT = 100_000  # Separate probe work bound; not a guest instruction charge.
TIMEOUT_SECONDS = 60


def rom(words: list[int]) -> bytes:
    code = b"".join(struct.pack(">I", word) for word in words)
    # ELF32, big endian, current version; ET_EXEC, EM_PPC, one PT_LOAD.
    identity = b"\x7fELF" + bytes([1, 2, 1]) + bytes(9)
    header = struct.pack(">16sHHIIIIIHHHHHH", identity, 2, 20, 1,
                         RESET_VECTOR, ELF_HEADER_BYTES, 0, 0,
                         ELF_HEADER_BYTES, PROGRAM_HEADER_BYTES, 1, 0, 0, 0)
    # Identity placement, PF_R|PF_X, four-byte alignment. The firmware probe
    # maps the containing ROM window immutable after the loader validates it.
    segment = struct.pack(">IIIIIIII", 1, CODE_OFFSET, RESET_VECTOR, RESET_VECTOR,
                          len(code), len(code), 5, 4)
    return (header + segment).ljust(CODE_OFFSET, b"\0") + code


def named_value(log: str, name: str) -> int:
    match = re.search(rf"^{re.escape(name)}(0x[0-9a-f]+)$", log, re.MULTILINE)
    if not match:
        raise AssertionError(f"missing probe diagnostic {name}")
    return int(match[1], 16)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    summary_path = args.output / "summary.json"
    summary_path.write_text(json.dumps({"passed": False}) + "\n")
    fixtures = [
        ("cpu", [
            0x38630001,  # addi r3,r3,1
            0x4BFFFFFC,  # b -4: two instructions per loop, no board exit.
        ], RESET_VECTOR, INSTRUCTION_LIMIT // 2, INSTRUCTION_LIMIT),
        ("mmio_timebase", [
            0x3C80F000,  # lis r4,0xf000
            0x38840512,  # addi r4,r4,0x512: fw_cfg byte-stream physical address.
            0x88A40000,  # lbz r5,0(r4): each iteration yields for one MMIO completion.
            0x7C1C43A6,  # mttbl r0: guest resets TB low to zero, r0 starts zero.
            0x38630001,  # addi r3,r3,1
            0x4BFFFFF4,  # b -12: four instructions per loop after the two setup instructions.
        ], RESET_VECTOR + 16, (INSTRUCTION_LIMIT - 2) // 4, 0),
        ("uninorth_system", [
            0x3C80F800,  # lis r4,0xf800: UniNorth system-controller page.
            0x3900FFFF,  # li r8,-1. Feature-control writes have no effect in this board profile.
            0x91040000,  # stw r8,0(r4): revision remains read-only.
            0x80A40000,  # lwz r5,0(r4): CPU sees BE revision 7.
            0x7CC0242C,  # lwbrx r6,0,r4: byte-reverse sees physical LE 0x07000000.
            0x38630001,  # addi r3,r3,1.
            0x4BFFFFF0,  # b -16: five instructions per loop after two setup words.
        ], RESET_VECTOR + 20, (INSTRUCTION_LIMIT - 2) // 5, INSTRUCTION_LIMIT),
        ("high_unassigned", [
            0x3C80FF00,  # lis r4,0xff00: unassigned high board window.
            0x60844000,  # ori r4,r4,0x4000: captured CD read address.
            0x3900FFFF,  # li r8,-1: nonzero discarded write pattern.
            0x91040000,  # stw r8,0(r4).
            0x88A40000,  # lbz r5,0(r4): returns zero.
            0x80C40000,  # lwz r6,0(r4): returns zero across four bytes.
            0x38630001,  # addi r3,r3,1.
            0x4BFFFFF0,  # b -16: five instructions per loop after three setup words.
        ], RESET_VECTOR + 20, (INSTRUCTION_LIMIT - 3) // 5, INSTRUCTION_LIMIT),
    ]
    reports = []
    for name, words, expected_pc, expected_loops, expected_tb in fixtures:
        image = rom(words)
        path = args.output / f"{name}.elf"
        path.write_bytes(image)
        result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                                capture_output=True, timeout=TIMEOUT_SECONDS)
        (args.output / f"{name}.stdout").write_bytes(result.stdout)
        (args.output / f"{name}.stderr").write_bytes(result.stderr)
        log = result.stderr.decode("utf-8")
        assert result.returncode == 124, f"{name}: unexpected probe exit {result.returncode}"
        assert not result.stdout, f"{name}: unexpected serial output"
        assert named_value(log, "attempted instructions=") == INSTRUCTION_LIMIT
        assert named_value(log, "instruction_attempts") == INSTRUCTION_LIMIT
        assert named_value(log, "elapsed_ticks") == INSTRUCTION_LIMIT
        assert named_value(log, "instruction budget exhausted at PC=") == expected_pc
        assert named_value(log, "TB") == expected_tb
        registers = {int(index, 16): int(value, 16) for value, index in
                     re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
        assert registers[3] == expected_loops, f"{name}: incorrect completed loop count"
        if name == "uninorth_system":
            assert registers[5] == 7 and registers[6] == 0x07000000
        if name == "high_unassigned":
            assert registers[5] == registers[6] == 0 and registers[8] == 0xffffffff
        reports.append({"fixture": name, "rom_sha256": hashlib.sha256(image).hexdigest(),
                        "attempted_instructions": INSTRUCTION_LIMIT,
                        "completed_loops": expected_loops, "pc": expected_pc, "tb": expected_tb})
    # The probe must load the kernel/initrd/command before executing firmware.
    # This independent ROM reads all three placements and fw_cfg boot metadata.
    kernel_rom_words = [
        0x3C800100,  # lis r4,0x100: preloaded kernel at 16 MiB.
        0x80640000,  # lwz r3,0(r4): first kernel instruction, 0x48000000.
        0x3CA00110,  # lis r5,0x110.
        0x60A51000,  # ori r5,r5,0x1000: page after kernel extent + 1-MiB gap.
        0x80C50000,  # lwz r6,0(r5): initrd bytes 10 20 30 40.
        0x80E51000,  # lwz r7,0x1000(r5): next page contains command "test".
        0x3D00F000,  # lis r8,0xf000: fw_cfg base region.
        0x39200007,  # li r9,7: FW_CFG_KERNEL_ADDR.
        0xB1280510,  # sth r9,0x510(r8): big-endian selector.
        0x89480512,  # lbz r10,0x512(r8): address stream is little endian.
        0x89680512,  # lbz r11,0x512(r8).
        0x89880512,  # lbz r12,0x512(r8).
        0x89A80512,  # lbz r13,0x512(r8): high address byte is 1.
        0x3920000C,  # li r9,12: FW_CFG_BOOT_DEVICE.
        0xB1280510,  # sth r9,0x510(r8).
        0x89C80512,  # lbz r14,0x512(r8): preloaded boot designator 'm'.
        0x7C1C42A6,  # mfspr r0,284: explicit unsupported stop after observations.
    ]
    path = args.output / "preloaded_kernel_rom.elf"
    path.write_bytes(rom(kernel_rom_words))
    kernel_path = args.output / "preloaded_kernel.elf"
    kernel = bytearray(rom([0x48000000]))  # b .; instruction content, never executed by this ROM.
    struct.pack_into(">I", kernel, 24, 0xC0000000)  # Virtual e_entry.
    struct.pack_into(">II", kernel, ELF_HEADER_BYTES + 8, 0xC0000000, 0)  # PT_LOAD vaddr/paddr.
    struct.pack_into(">I", kernel, ELF_HEADER_BYTES + 20, 16)  # Include twelve BSS bytes.
    kernel_path.write_bytes(kernel)
    initrd_path = args.output / "preloaded_initrd.bin"
    initrd_path.write_bytes(bytes.fromhex("10203040"))
    result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1", "--kernel",
                             str(kernel_path.resolve()), str(initrd_path.resolve()), "test"],
                            capture_output=True, timeout=TIMEOUT_SECONDS)
    (args.output / "preloaded_kernel.stderr").write_bytes(result.stderr)
    log = result.stderr.decode()
    assert result.returncode == 2 and not result.stdout
    assert named_value(log, "PC=") == RESET_VECTOR + 4 * (len(kernel_rom_words) - 1)
    assert named_value(log, "attempted instructions=") == len(kernel_rom_words)
    registers = {int(index, 16): int(value, 16) for value, index in
                 re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
    assert registers[3] == 0x48000000 and registers[6] == 0x10203040 and registers[7] == 0x74657374
    assert registers[10] == registers[11] == registers[12] == 0 and registers[13] == 1
    assert registers[14] == ord("m")
    reports.append({"fixture": "preloaded_kernel", "kernel_sha256": hashlib.sha256(kernel).hexdigest(),
                    "rom_sha256": hashlib.sha256(rom(kernel_rom_words)).hexdigest()})
    register_rom_words = [
        0x3C80FFF0,  # lis r4,0xfff0.
        0x60840128,  # ori r4,r4,0x128: two data words immediately after ten instructions.
        0xBBC40000,  # lmw r30,0(r4).
        0x7D042CAA,  # lswi r8,r4,5: partial word in r9 is zero-padded.
        0x38840001,  # addi r4,r4,1: unaligned string within one page.
        0x38A00000,  # li r5,0: indexed displacement.
        0x38C00005,  # li r6,5: XER string byte count.
        0x7CC103A6,  # mtxer r6.
        0x7FE42C2A,  # lswx r31,r4,r5: wrap to r0 without overlapping r4/r5.
        0x7C1C42A6,  # mfspr r0,284: explicit unsupported stop, before data can execute.
    ]
    data_address = RESET_VECTOR + 4 * len(register_rom_words)
    assert data_address == 0xFFF00128
    image = rom(register_rom_words + [0x11223344, 0xAABBCCDD])
    path = args.output / "register_rom.elf"
    path.write_bytes(image)
    result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                            capture_output=True, timeout=TIMEOUT_SECONDS)
    (args.output / "register_rom.stderr").write_bytes(result.stderr)
    log = result.stderr.decode()
    assert result.returncode == 2 and not result.stdout
    assert named_value(log, "PC=") == data_address - 4
    assert named_value(log, "attempted instructions=") == len(register_rom_words)
    registers = {int(index, 16): int(value, 16) for value, index in
                 re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
    assert registers[8] == registers[30] == 0x11223344 and registers[9] == 0xAA000000
    assert registers[31] == 0x223344AA and registers[0] == 0xBB000000
    assert registers[4] == data_address + 1
    reports.append({"fixture": "register_rom", "rom_sha256": hashlib.sha256(image).hexdigest(),
                    "attempted_instructions": len(register_rom_words)})
    for name, nvram_offset, succeeds in (("paired_nvram", 0x20, True),
                                         ("paired_nvram_tail", 0x3FF8, False)):
        pair_words = [
            0x7C6000A6,  # mfmsr r3.
            0x60632000,  # ori r3,r3,0x2000: MSR[FP].
            0x7C600124,  # mtmsr r3.
            0x3C80FFF0,  # lis r4,0xfff0: ROM region.
            0,           # Patched below: ori r4,r4,ROM payload offset.
            0xC8640000,  # lfd f3,0(r4): exact bytes from immutable ROM.
            0x3CA0FFE0,  # lis r5,0xffe0: NVRAM region.
            0x60A50000 | nvram_offset,  # ori r5,r5,NVRAM offset.
            0xDC650004,  # stfdu f3,4(r5): EA is word-aligned, not doubleword-aligned.
            0xCC850000,  # lfdu f4,0(r5): same pair after successful store writeback.
            0x7C1C42A6,  # mfspr r0,284: explicit stop after both transfers.
        ]
        payload_address = RESET_VECTOR + 4 * len(pair_words)
        pair_words[4] = 0x60840000 | (payload_address & 0xFFFF)
        image = rom(pair_words + [0x11223344, 0x55667788])
        path = args.output / f"{name}.elf"
        path.write_bytes(image)
        result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                                capture_output=True, timeout=TIMEOUT_SECONDS)
        (args.output / f"{name}.stderr").write_bytes(result.stderr)
        log = result.stderr.decode()
        assert result.returncode == 2 and not result.stdout, name
        stopped_at = len(pair_words) - 1 if succeeds else 8  # alias-read stop or uncommitted stfdu.
        assert named_value(log, "PC=") == RESET_VECTOR + 4 * stopped_at
        assert named_value(log, "attempted instructions=") == stopped_at + 1
        registers = {int(index, 16): int(value, 16) for value, index in
                     re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
        floating = {int(index, 16): int(value, 16) for value, index in
                    re.findall(r"^FPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
        assert floating[3] == 0x1122334455667788
        assert registers[5] == 0xFFE00000 + nvram_offset + (4 if succeeds else 0)
        # NVRAM's aliased physical lanes retain the later byte of each pair.
        assert floating[4] == (0x2222444466668888 if succeeds else 0)
        if not succeeds:
            assert "unmapped second PowerMac bus access" in log
            assert named_value(log, "second physical address=") == 0xFFE04000
        reports.append({"fixture": name, "rom_sha256": hashlib.sha256(image).hexdigest(),
                        "attempted_instructions": stopped_at + 1})
    fault_reports = []
    for name, words, expected_address in (
        ("unaligned_device", [0x3c808000, 0x60840001, 0x80640000], 0x80000001),
        # lis r4,0x8000; ori r4,r4,1; lwz r3,0(r4): unsupported scalar MMIO alignment.
        ("immutable_rom", [0x3c80fff0, 0x90640100], RESET_VECTOR),
        # lis r4,0xfff0; stw r3,0x100(r4): cannot overwrite the reset instruction.
        ("unsupported_spr", [0x7c1c42a6], None),
        # mfspr r0,284: defined 750 TBL write alias, read direction deliberately
        # unsupported by the current SPR profile, with no operand translation.
        ("outside_high_gap", [0x3c80fe00, 0x80640000], 0xfe000000),
        # lis r4,0xfe00; lwz r3,0(r4): a different unknown window still stops.
    ):
        image = rom(words)
        path = args.output / f"{name}.elf"
        path.write_bytes(image)
        result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                                capture_output=True, timeout=TIMEOUT_SECONDS)
        (args.output / f"{name}.stdout").write_bytes(result.stdout)
        (args.output / f"{name}.stderr").write_bytes(result.stderr)
        log = result.stderr.decode()
        assert result.returncode == 2 and not result.stdout, name
        assert named_value(log, "PC=") == RESET_VECTOR + (len(words) - 1) * 4
        assert named_value(log, "instruction=") == words[-1]
        assert named_value(log, "attempted instructions=") == len(words)
        if expected_address is None:
            assert "physical address unavailable" in log and "physical address=" not in log
            assert "effective address=" not in log and "access width=" not in log
        else:
            assert named_value(log, "physical address=") == expected_address
            assert named_value(log, "effective address=") == expected_address
            assert named_value(log, "access width=") == 4
        fault_reports.append({"fixture": name, "physical_address": expected_address,
                              "rom_sha256": hashlib.sha256(image).hexdigest()})
    # Request doze with a future DEC interrupt. Idle clock advances do not count
    # as instructions; the high DEC handler increments r3 then stops at the alias read.
    idle_setup = [
        0x3C800080,  # lis r4,0x80: HID0[DOZE], host bit23.
        0x7C90FBA6,  # mtspr HID0,r4.
        0x38A00064,  # li r5,100: decrementer ticks after mtdec.
        0x7CB603A6,  # mtdec r5.
        0x3CC00004,  # lis r6,4: MSR[POW], host bit18.
        0x60C68040,  # ori r6,r6,0x8040: MSR[EE]|MSR[IP].
        0x7CC00124,  # mtmsr r6: low-power entry at the following instruction.
    ]
    decrementer_vector = 0xFFF00900
    handler_word = (decrementer_vector - RESET_VECTOR) // 4
    idle_words = idle_setup + [0] * (handler_word - len(idle_setup)) + [0x38630001, 0x7C1C42A6]
    idle_reports = []
    for enabled in (True, False):
        words = list(idle_words)
        if not enabled:
            words[5] = 0x60C60040  # Preserve POW/IP but mask interrupt delivery.
        name = "idle_decrementer" if enabled else "idle_without_deadline"
        path = args.output / f"{name}.elf"
        image = rom(words)
        path.write_bytes(image)
        result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                                capture_output=True, timeout=TIMEOUT_SECONDS)
        (args.output / f"{name}.stderr").write_bytes(result.stderr)
        log = result.stderr.decode()
        assert result.returncode == 2 and not result.stdout, name
        if enabled:
            # DEC=100 after instruction4; three later setup instructions leave
            # DEC=97. Advancing 98 ticks latches the interrupt, then two handler
            # instructions give 9 attempts and 107 total elapsed ticks.
            assert named_value(log, "PC=") == decrementer_vector + 4
            assert named_value(log, "attempted instructions=") == 9
            assert named_value(log, "elapsed_ticks") == named_value(log, "TB") == 107
            assert named_value(log, "idle events=") == 1
            assert named_value(log, "SRR0") == RESET_VECTOR + 28
        else:
            assert "idle without a supported interrupt deadline" in log
            assert "instruction unavailable for idle exit" in log and "instruction=" not in log
            assert named_value(log, "PC=") == RESET_VECTOR + 28
            assert named_value(log, "attempted instructions=") == named_value(log, "elapsed_ticks") == 7
            assert named_value(log, "idle events=") == 0
        idle_reports.append({"fixture": name, "rom_sha256": hashlib.sha256(image).hexdigest()})
    # A masked periodic OpenPIC timer can keep scheduling work while EE is
    # clear. Prove that this cannot evade the probe's separate idle work limit.
    def load_word(register: int, value: int) -> list[int]:
        # lis rN,high16; ori rN,rN,low16. Independent D-form field assembly.
        return [0x3c000000 | (register << 21) | (value >> 16),
                0x60000000 | (register << 21) | (register << 16) | (value & 0xffff)]

    def write_little(address: int, value: int) -> list[int]:
        # stwbrx r5,0,r4: BE CPU writes the PCI/OpenPIC little-endian word.
        return load_word(4, address) + load_word(5, value) + [0x7ca0252c]

    # A real guest handler observes IABR/SRR0, disables the breakpoint, then
    # retries the matched instruction. The high ROM contains both code paths.
    breakpoint_target = RESET_VECTOR + 3 * 4  # Two lis/ori words and mtspr setup.
    breakpoint_words = load_word(4, breakpoint_target | 2) + [
        0x7C92FBA6,  # mtspr IABR,r4: effective address, BE=1, TE=0.
        0x3860002A,  # li r3,42: must execute only after the handler returns.
        0x7C1C42A6,  # mfspr r0,284: precise unsupported stop after retry.
    ]
    breakpoint_vector = 0xFFF01300
    handler_word = (breakpoint_vector - RESET_VECTOR) // 4
    breakpoint_words += [0] * (handler_word - len(breakpoint_words)) + [
        0x7CDA02A6,  # mfsrr0 r6: interrupted effective address.
        0x7CF2FAA6,  # mfspr r7,IABR: retain address and control before disabling.
        0x38000000,  # li r0,0.
        0x7C12FBA6,  # mtspr IABR,r0: disable before retrying the same instruction.
        0x4C000064,  # rfi.
    ]
    path = args.output / "instruction_breakpoint.elf"
    image = rom(breakpoint_words)
    path.write_bytes(image)
    result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                            capture_output=True, timeout=TIMEOUT_SECONDS)
    (args.output / "instruction_breakpoint.stderr").write_bytes(result.stderr)
    log = result.stderr.decode()
    assert result.returncode == 2 and not result.stdout
    assert named_value(log, "PC=") == breakpoint_target + 4
    assert named_value(log, "attempted instructions=") == 11  # Setup3, match1, handler5, retry1, stop1.
    assert named_value(log, "IABR") == 0 and named_value(log, "SRR0") == breakpoint_target
    registers = {int(index, 16): int(value, 16) for value, index in
                 re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
    assert registers[3] == 42 and registers[6] == breakpoint_target and registers[7] == breakpoint_target | 2
    reports.append({"fixture": "instruction_breakpoint", "rom_sha256": hashlib.sha256(image).hexdigest()})

    # DABR must stop a real board read before dispatch, then permit retry after
    # a guest DSI handler disables the watchpoint. UniNorth revision reads BE7.
    watched_device = 0xf8000000
    data_target = RESET_VECTOR + 5 * 4  # Two lis/ori pairs and mtspr DABR.
    data_words = load_word(4, watched_device) + load_word(5, watched_device | 1) + [
        0x7CB5FBA6,  # mtspr DABR,r5: DR=1, DW=BT=0.
        0x80640000,  # lwz r3,0(r4): board revision after handler retry.
        0x7C1C42A6,  # mfspr r0,284: precise unsupported stop.
    ]
    data_vector = 0xFFF00300
    handler_word = (data_vector - RESET_VECTOR) // 4
    data_words += [0] * (handler_word - len(data_words)) + [
        0x7CDA02A6,  # mfsrr0 r6.
        0x7CF302A6,  # mfdar r7.
        0x7D1202A6,  # mfdsisr r8.
        0x38000000,  # li r0,0.
        0x7C15FBA6,  # mtspr DABR,r0: disable before retry.
        0x4C000064,  # rfi.
    ]
    path = args.output / "data_breakpoint.elf"
    image = rom(data_words)
    path.write_bytes(image)
    result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                            capture_output=True, timeout=TIMEOUT_SECONDS)
    (args.output / "data_breakpoint.stderr").write_bytes(result.stderr)
    log = result.stderr.decode()
    assert result.returncode == 2 and not result.stdout
    assert named_value(log, "PC=") == data_target + 4
    assert named_value(log, "attempted instructions=") == 14  # Setup5, match1, handler6, retry1, stop1.
    assert named_value(log, "DABR") == 0 and named_value(log, "SRR0") == data_target
    registers = {int(index, 16): int(value, 16) for value, index in
                 re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
    assert registers[3] == 7 and registers[6] == data_target and registers[7] == watched_device
    assert registers[8] == 0x00400000  # DSISR[9], DABR read match without the store bit.
    reports.append({"fixture": "data_breakpoint", "rom_sha256": hashlib.sha256(image).hexdigest()})

    # EAR starts disabled. Its DSI handler enables the facility and retries an
    # eciwx through the flat external-control mapping to UniNorth revision.
    external_target = RESET_VECTOR + 2 * 4  # lis/ori r4 before the faulting access.
    external_words = load_word(4, watched_device) + [
        0x7C642A6C,  # eciwx r3,r4,r5 (r5=0), Motorola XO310; LLVM lacks the mnemonic.
        0x7C1C42A6,  # mfspr r0,284: deliberate unsupported TBL write-alias read.
    ]
    external_words += [0] * (handler_word - len(external_words)) + [
        0x7CDA02A6,  # mfsrr0 r6.
        0x7CF302A6,  # mfdar r7.
        0x7D1202A6,  # mfdsisr r8.
        0x3D208000,  # lis r9,0x8000: EAR[E], RID0.
        0x7D3A43A6,  # mtspr EAR,r9.
        0x4C000064,  # rfi.
    ]
    path = args.output / "external_control.elf"
    image = rom(external_words)
    path.write_bytes(image)
    result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                            capture_output=True, timeout=TIMEOUT_SECONDS)
    (args.output / "external_control.stderr").write_bytes(result.stderr)
    log = result.stderr.decode()
    assert result.returncode == 2 and not result.stdout
    assert named_value(log, "PC=") == external_target + 4
    assert named_value(log, "attempted instructions=") == 11  # Setup2, fault1, handler6, retry1, stop1.
    assert named_value(log, "EAR") == 0x80000000 and named_value(log, "SRR0") == external_target
    registers = {int(index, 16): int(value, 16) for value, index in
                 re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
    assert registers[3] == 7 and registers[6] == external_target and registers[7] == watched_device
    assert registers[8] == 0x00100000  # DSISR[11], EAR disabled.
    reports.append({"fixture": "external_control", "rom_sha256": hashlib.sha256(image).hexdigest()})

    pci_selector, pci_data = 0xf2800000, 0xf2c00000
    macio_selector = 0x80006000  # Enable + bus0/device12/function0.
    macio_base = 0x80000000
    # Synthetic CPU packets must reach the machine owner after the final MMIO
    # instruction commits and before the following marker instruction executes.
    # No OS and no reset loop: this probe reports the lifecycle boundary only.
    power_reports = []
    cuda_base = macio_base + 0x16000

    def write_byte(address: int, value: int) -> list[int]:
        return load_word(4, address) + load_word(5, value) + [0x98A40000]  # stb r5,0(r4).

    for command, action in ((0x0A, "power-off"), (0x11, "reset")):
        power_words = (write_little(pci_selector, macio_selector + 0x10)
                       + write_little(pci_data, macio_base)
                       + write_little(pci_selector, macio_selector + 4)
                       + write_little(pci_data, 2))  # Memory enabled, bus mastering disabled.
        # VIA /TREQ=8, /TACK=16, /TIP=32. Two output bytes followed by /TIP
        # rising complete the CUDA packet. No reply/IRQ polling is needed to
        # latch a request, independent of the deferred 20-us shift interrupt.
        for offset, value in ((0, 0x28), (0x1600, 0x10), (0x1400, 1), (0, 8),
                              (0x1400, command), (0, 0x18), (0x1600, 0), (0, 0x38)):
            power_words += write_byte(cuda_base + offset, value)
        completed_words = len(power_words)
        power_words += [0x38630001, 0x7C1C42A6]  # addi r3,r3,1; unsupported alias read, neither may execute.
        image = rom(power_words)
        path = args.output / f"cuda_{action}.elf"
        path.write_bytes(image)
        result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                                capture_output=True, timeout=TIMEOUT_SECONDS)
        (args.output / f"cuda_{action}.stderr").write_bytes(result.stderr)
        log = result.stderr.decode()
        assert result.returncode == 2 and not result.stdout
        assert f"CUDA requested machine {action}" in log
        assert "session lifecycle is not implemented" in log
        assert named_value(log, "PC=") == RESET_VECTOR + 4 * completed_words
        assert named_value(log, "attempted instructions=") == completed_words
        registers = {int(index, 16): int(value, 16) for value, index in
                     re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
        assert registers[3] == 0
        power_reports.append({"request": action, "rom_sha256": hashlib.sha256(image).hexdigest(),
                              "completed_instructions": completed_words})
    timer_base_count = macio_base + 0x40000 + 0x1100 + 0x10
    periodic_words = (write_little(pci_selector, macio_selector + 0x10)
                      + write_little(pci_data, macio_base)
                      + write_little(pci_selector, macio_selector + 4)
                      + write_little(pci_data, 2)  # Memory decoding; bus master stays clear.
                      + write_little(timer_base_count, 1)  # One OpenPIC oscillator tick, VPR masked.
                      + idle_setup)
    periodic_words[-2] = 0x60c60040  # CPU EE stays clear; no timer can wake it.
    image = rom(periodic_words)
    path = args.output / "idle_event_limit.elf"
    path.write_bytes(image)
    result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                            capture_output=True, timeout=TIMEOUT_SECONDS)
    (args.output / "idle_event_limit.stderr").write_bytes(result.stderr)
    log = result.stderr.decode()
    assert result.returncode == 124 and not result.stdout
    assert "idle event limit reached" in log and "instruction unavailable for idle exit" in log
    assert named_value(log, "attempted instructions=") == len(periodic_words)
    assert named_value(log, "PC=") == RESET_VECTOR + 4 * len(periodic_words)
    assert named_value(log, "idle events=") == IDLE_EVENT_LIMIT
    idle_reports.append({"fixture": "idle_event_limit", "rom_sha256": hashlib.sha256(image).hexdigest()})
    # Exercise the complete board wake path: an OHCI frame performs HCCA DMA,
    # asserts PCI INTA, reaches OpenPIC source28, and wakes a dozing PowerPC.
    # DEC is placed far in the future so it cannot explain this wakeup.
    ohci_selector, ohci_base = 0x80006800, 0x80100000  # Slot13/function0, fixture BAR0.
    pic_base = macio_base + 0x40000
    usb_setup = (write_little(pci_selector, macio_selector + 0x10)
                 + write_little(pci_data, macio_base)
                 + write_little(pci_selector, macio_selector + 4)
                 + write_little(pci_data, 2)
                 + write_little(pci_selector, ohci_selector + 0x10)
                 + write_little(pci_data, ohci_base)
                 + write_little(pci_selector, ohci_selector + 4)
                 + write_little(pci_data, 6)  # Memory decoding and PCI bus mastering.
                 + write_little(pic_base + 0x20080, 0)  # CPU0 priority threshold.
                 + write_little(pic_base + 0x10000 + 28 * 32, 0x0045005c)  # Level, priority5/vector0x5c.
                 + write_little(pic_base + 0x10000 + 28 * 32 + 16, 1)  # Destination CPU0.
                 + write_little(ohci_base + 0x10, 4)  # SF enabled, reset MIE retained.
                 + write_little(ohci_base + 4, 0x80)  # OPERATIONAL, HCCA at reset GPA zero.
                 + load_word(4, 0x00800000) + [0x7c90fba6]  # mtspr HID0,r4: DOZE.
                 + load_word(5, 0x7fffffff) + [0x7cb603a6]  # mtdec r5: distant future.
                 + load_word(6, 0x00048040) + [0x7cc00124])  # mtmsr r6: POW | EE | IP.
    external_vector = 0xfff00500
    usb_handler = ([0x38630001]  # addi r3,r3,1: one external exception.
                   + load_word(4, 0x80) + [0x7ce0242c]  # lwbrx r7,0,r4: HCCA frame/pad.
                   + load_word(4, pic_base + 0x200a0) + [0x7d00242c]  # lwbrx r8,0,r4: IACK vector.
                   + [0x7c1c42a6])  # mfspr r0,284: intentional, diagnosed emulator stop.
    handler_word = (external_vector - RESET_VECTOR) // 4
    assert len(usb_setup) < handler_word
    usb_words = usb_setup + [0] * (handler_word - len(usb_setup)) + usb_handler
    image = rom(usb_words)
    path = args.output / "idle_ohci_irq.elf"
    path.write_bytes(image)
    result = subprocess.run([str(args.probe.resolve()), str(path.resolve()), "1"],
                            capture_output=True, timeout=TIMEOUT_SECONDS)
    (args.output / "idle_ohci_irq.stderr").write_bytes(result.stderr)
    log = result.stderr.decode()
    assert result.returncode == 2 and not result.stdout
    assert named_value(log, "PC=") == external_vector + 4 * (len(usb_handler) - 1)
    assert named_value(log, "attempted instructions=") == len(usb_setup) + len(usb_handler)
    assert named_value(log, "SRR0") == RESET_VECTOR + 4 * len(usb_setup)
    assert named_value(log, "idle events=") == 1
    assert named_value(log, "elapsed_ticks") >= 25000  # At least one 1-ms frame at 25 MHz.
    registers = {int(index, 16): int(value, 16) for value, index in
                 re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}
    assert registers[3] == registers[7] == 1 and registers[8] == 0x5c
    idle_reports.append({"fixture": "idle_ohci_irq", "rom_sha256": hashlib.sha256(image).hexdigest(),
                         "frame": registers[7], "vector": registers[8]})
    summary_path.write_text(json.dumps({"passed": True,
        "scope": "probe budgets, CPU/OHCI idle wakeup, CUDA transition requests, idle limits, board clock and resolved fault diagnostics; no OS acceptance",
        "probe_sha256": hashlib.sha256(args.probe.read_bytes()).hexdigest(),
        "fixtures": reports, "fault_fixtures": fault_reports, "idle_fixtures": idle_reports,
        "power_requests": power_reports}, indent=2) + "\n")
    print("PowerPC probe: exact budgets, ROM register loads, paired MMIO, idle wakeup, CUDA transition requests, board clock and fault diagnostics passed")


if __name__ == "__main__":
    main()
