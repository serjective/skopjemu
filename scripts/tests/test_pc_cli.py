#!/usr/bin/env python3
"""Exercise the production PC worker with synthetic Linux and BIOS payloads."""
from pathlib import Path
import argparse
import json
from itertools import product
import struct
import select
import subprocess
import tempfile
import pc_sb16_fixture


def bzimage(code: bytes) -> bytes:
    setup_bytes = 5 * 512  # Boot sector plus four setup sectors.
    payload_bytes = (len(code) + 15) & ~15  # syssize uses16-byte paragraphs.
    image = bytearray(setup_bytes + payload_bytes)

    def put(offset, width, value):
        image[offset:offset + width] = value.to_bytes(width, "little")

    put(0x1F1, 1, 4)
    put(0x1F4, 4, payload_bytes // 16)
    put(0x1FE, 2, 0xAA55)
    put(0x200, 1, 0xEB)
    put(0x201, 1, 0x62)  # Protocol2.10 setup header ends at264h.
    put(0x202, 4, 0x53726448)
    put(0x206, 2, 0x20A)
    put(0x211, 1, 1)  # LOAD_HIGH.
    put(0x22C, 4, 0x37FFFFFF)
    put(0x230, 4, 4096)
    put(0x234, 1, 1)
    put(0x238, 4, 4095)
    put(0x258, 8, 0x100000)
    put(0x260, 4, 0x100000)
    image[setup_bytes:setup_bytes + len(code)] = code
    return bytes(image)


def serial_fixture(count: int) -> bytes:
    code = bytearray(b"\xfa")  # CLI: this fixture deliberately polls the UART.
    # Linux x86-64 verify_cpu's baseline CPUID.1:EDX requirements:
    # FPU, MSR, PAE, CX8, CMOV, FXSR, SSE and SSE2. Check before enabling FP
    # execution, using independent guest encodings rather than the CPU table.
    required_features = sum(1 << bit for bit in (0, 5, 6, 8, 15, 24, 25, 26))
    encoded_features = struct.pack("<I", required_features)
    code.extend(b"\xb8\x01\x00\x00\x00\x0f\xa2")  # MOV EAX,1; CPUID.
    code.extend(b"\x81\xe2" + encoded_features)  # AND EDX,required_features.
    code.extend(b"\x81\xfa" + encoded_features)  # CMP EDX,required_features.
    code.extend(b"\x74\x02\x0f\x0b")  # JE over UD2; missing capabilities fail before serial.

    def dx(port):
        code.extend(b"\x66\xba" + struct.pack("<H", port))  # MOV DX,imm16.

    def write(port, value):
        dx(port)
        code.extend(bytes((0xB0, value, 0xEE)))  # MOV AL,imm8; OUT DX,AL.

    def wait(mask):
        dx(0x3FD)  # COM1 line-status register.
        code.extend(bytes((0xEC, 0xA8, mask, 0x74, 0xFB)))  # IN; TEST AL; JZ back to IN.

    write(0x3FB, 0x83)  # DLAB +8N1.
    write(0x3F8, 1)  # 115200 baud.
    write(0x3F9, 0)
    write(0x3FB, 3)
    write(0x3FA, 7)  # Enable/clear FIFOs.
    write(0x3FC, 8)  # OUT2 interrupt gate, no loopback.
    for byte in b"PC-ready\n":
        wait(0x40)  # TEMT, including shift register, ensures previous byte is visible to host.
        write(0x3F8, byte)
    for _ in range(count):
        wait(0x40)
        wait(1)  # RX ready.
        dx(0x3F8)
        code.extend(b"\xec\xee")  # IN AL,DX; OUT DX,AL (byte-transparent echo).
    wait(0x40)
    dx(0x404)  # ACPI PM1 control.
    code.extend(b"\x66\xb8\x00\x34\x66\xef\x0f\x0b")  # S5; OUT DX,AX; forbidden fallthrough UD2.
    return bzimage(code)


def firmware_probe_fixture() -> bytes:
    code = bytearray(b"\xfa\xfc")  # CLI; CLD, forward string transfers.
    # Independent addresses: option-ROM start, SMBIOS scan start, unaligned
    # reads, and the last byte/word/dword before extended RAM at 1 MiB.
    for address, width in ((0xC0000, 1), (0xF0000, 4), (0xF0001, 2),
                           (0xFFFFF, 1), (0xFFFFE, 2), (0xFFFFC, 4)):
        load = {1: b"\x0f\xb6\x05", 2: b"\x0f\xb7\x05", 4: b"\xa1"}[width]
        code.extend(load + struct.pack("<I", address))  # MOVZX EAX,[abs32] or MOV EAX,moffs32.
        code.extend(b"\x3d" + struct.pack("<I", (1 << (width * 8)) - 1))  # CMP EAX,all ones.
        code.extend(b"\x74\x02\x0f\x0b")  # JE over UD2; any mismatch fails.

    # The MP-table scan compares in place rather than copying first. Test the
    # direct comparison boundary too; an absent signature must compare unequal.
    code.extend(b"\x81\x3d" + struct.pack("<I", 0xF0000) + b"_MP_")  # CMP dword [F0000h],"_MP_".
    code.extend(b"\x75\x02\x0f\x0b")  # JNE over UD2: no MP table is supplied.
    code.extend(b"\xf7\x05" + struct.pack("<II", 0xF0000, 1))  # TEST dword [F0000h],1.
    code.extend(b"\x75\x02\x0f\x0b")  # JNE over UD2: the unclaimed bit is set.

    # No shadow RAM: a write must leave subsequent discovery reads unchanged.
    code.extend(b"\xc7\x05" + struct.pack("<II", 0xF0000, 0))  # MOV dword [abs32],0.
    firmware_start, scan_bytes, scratch_start = 0xF0000, 0x10000, 0x20000
    scan_dwords = scan_bytes // 4
    code.extend(b"\xbe" + struct.pack("<I", firmware_start))  # MOV ESI,firmware_start.
    code.extend(b"\xbf" + struct.pack("<I", scratch_start))  # MOV EDI,scratch_start.
    code.extend(b"\xb9" + struct.pack("<I", scan_dwords))  # MOV ECX,scan_dwords.
    code.extend(b"\xf3\xa5")  # REP MOVSD: copy the entire 64-KiB discovery range to RAM.
    code.extend(b"\xb8\xff\xff\xff\xff")  # MOV EAX,FFFFFFFFh, expected unclaimed data.
    code.extend(b"\xbf" + struct.pack("<I", scratch_start))
    code.extend(b"\xb9" + struct.pack("<I", scan_dwords))
    code.extend(b"\xf3\xaf\x74\x02\x0f\x0b")  # REPE SCASD; JE over UD2, checking every copied dword.
    code.extend(b"\x66\xba\x04\x04\x66\xb8\x00\x34\x66\xef\x0f\x0b")  # ACPI S5; forbidden fallthrough.
    return bzimage(code)


def bios_fixture(vga_rom=False) -> bytes:
    rom_bytes = 64 * 1024
    reset_offset = rom_bytes - 16  # Architectural reset fetch, FFFFFFF0h.
    image = bytearray(rom_bytes)
    image[reset_offset:reset_offset + 5] = b"\xea\x00\x00\x00\xf0"  # JMP FAR F000:0.
    code = bytearray(b"\xfa")  # CLI; no IVT or BIOS interrupt emulation in this fixture.
    code.extend(b"\xb8\xff\xff\x8e\xc0")  # MOV AX,FFFFh; MOV ES,AX.
    code.extend(b"\x26\xc7\x06\x20\x00\xef\xbe")  # MOV word ES:[20h],BEEFh (physical100010h).
    code.extend(b"\xc7\x06\x10\x00\xfe\xca")  # MOV word DS:[10h],CAFEh (DS reset base0).

    def out(port, value):
        code.extend(bytes((0xB0, value, 0xE6, port)))  # MOV AL,imm8; OUT imm8,AL.

    def expect(value):
        code.extend(b"\x26\xa1\x20\x00")  # MOV AX,ES:[20h].
        code.extend(b"\x3d" + struct.pack("<H", value) + b"\x74\x02\x0f\x0b")  # CMP; JE over UD2.

    expect(0xBEEF)
    out(0x64, 0xDD)  # Keyboard A20 low, FAST_A20 initially0.
    expect(0xCAFE)
    out(0x92, 2)  # FAST_A20 enables the physical line despite keyboard low.
    expect(0xBEEF)
    out(0x64, 0xDF)  # Keyboard high; clearing FAST_A20 must not mask it.
    out(0x92, 0)
    expect(0xBEEF)
    out(0x64, 0xDD)
    expect(0xCAFE)
    out(0x64, 0xDF)
    if vga_rom:
        code.extend(b"\x31\xc0\x8e\xc0")  # ES=0.
        code.extend(b"\xba\x10\x05\xb8\x20\x00\xef\x42")  # OUTW 510h,20h; DX=511h.
        code.extend(b"\xbf\x00\x20\xb9\x00\x02\xf3\x6c")  # ES:DI=2000h, CX=512; REP INSB.
        code.extend(b"\x26\x81\x3e\x00\x20\x55\xaa\x74\x02\x0f\x0b")
        code.extend(b"\xec\x3c\x00\x74\x02\x0f\x0b")  # EOF=0, not another byte of the image.
        code.extend(b"\x9a\x03\x20\x00\x00")  # CALL FAR 0000:2003; the supplied ROM returns.
    code.extend(b"\xba\x02\x04\xec\x3c\xe9\x74\x02\x0f\x0b")  # DX=402h; debugcon signature.
    for byte in (b"VGA-ROM-stream-ok\n" if vga_rom else b"BIOS-reset-A20-ok\n"):
        code.extend(bytes((0xB0, byte, 0xEE)))
    code.extend(b"\xf4\x0f\x0b")  # HLT waits for host timeout; forbid fallthrough.
    assert len(code) < reset_offset
    image[:len(code)] = code
    return bytes(image)


SECTOR_WORDS = 256  # ATA logical sector: 512 bytes, transferred as 16-bit PIO words.
SECTOR_PATTERN = b"".join(struct.pack("<H", 0xA500 | index) for index in range(SECTOR_WORDS))


def disk_fixture(*, write: bool) -> bytes:
    code = bytearray(b"\xfa")  # CLI; poll task-file status instead of installing an IDT.

    def dx(port):
        code.extend(b"\x66\xba" + struct.pack("<H", port))  # MOV DX,imm16.

    def out_byte(port, value):
        dx(port)
        code.extend(bytes((0xB0, value, 0xEE)))  # MOV AL,imm8; OUT DX,AL.

    def wait_status(*, data: bool):
        dx(0x1F7)  # Primary status: BSY[7], DRQ[3], ERR[0].
        start = len(code)
        code.extend(b"\xec\xa8\x01\x74\x02\x0f\x0b")  # IN; TEST ERR; JE over UD2.
        code.extend(b"\xa8\x80")  # TEST BSY.
        code.extend(bytes((0x75, (start - (len(code) + 2)) & 0xFF)))  # JNZ retry.
        if data:
            code.extend(b"\xa8\x08")  # TEST DRQ.
            code.extend(bytes((0x74, (start - (len(code) + 2)) & 0xFF)))  # JZ retry.

    out_byte(0x1F6, 0xE0)  # Master, LBA28, high LBA nibble zero.
    out_byte(0x1F2, 1)  # One sector.
    for port in (0x1F3, 0x1F4, 0x1F5):
        out_byte(port, 0)  # Low/middle/high LBA bytes: sector zero.
    out_byte(0x1F7, 0x30 if write else 0x20)  # WRITE/READ SECTORS.
    wait_status(data=True)
    dx(0x1F0)  # Sixteen-bit ATA data register.
    for index in range(SECTOR_WORDS):
        expected = struct.pack("<H", 0xA500 | index)
        if write:
            code.extend(b"\x66\xb8" + expected + b"\x66\xef")  # MOV AX; OUT DX,AX.
        else:
            code.extend(b"\x66\xed\x66\x3d" + expected + b"\x74\x02\x0f\x0b")  # IN AX; CMP; JE over UD2.
    wait_status(data=False)
    if write:
        out_byte(0x1F7, 0xE7)  # FLUSH CACHE: require accepted writes to finish before S5.
        wait_status(data=False)
    dx(0x404)
    code.extend(b"\x66\xb8\x00\x34\x66\xef\x0f\x0b")  # ACPI S5; forbid fallthrough.
    return bzimage(code)


def devices_fixture(*, network: bool) -> bytes:
    code = bytearray(b"\xfa")  # CLI: this probe polls replies without an IDT.

    def dx(port):
        code.extend(b"\x66\xba" + struct.pack("<H", port))

    def out(port, value):
        dx(port)
        code.extend(bytes((0xB0, value, 0xEE)))

    def expect(port, value):
        dx(port)
        code.extend(bytes((0xEC, 0x3C, value, 0x74, 2, 0x0F, 0x0B)))  # IN; CMP AL; JE over UD2.

    out(0x64, 0x60)  # Write command byte: both channels and both IRQs enabled, set2 untranslated.
    out(0x60, 3)
    out(0x64, 0xAA)
    expect(0x60, 0x55)  # Controller BAT.
    out(0x60, 0xF2)
    for byte in (0xFA, 0xAB, 0x83):
        expect(0x60, byte)  # Keyboard ACK/ID.
    out(0x64, 0xD4)
    out(0x60, 0xFF)
    for byte in (0xFA, 0xAA, 0):
        expect(0x60, byte)  # Mouse reset ACK/BAT/type.
    for bdf, identity in ((8, 0x70108086), (32, 0x10411AF4 if network else 0xFFFFFFFF)):
        dx(0xCF8)
        code.extend(b"\xb8" + struct.pack("<I", 0x80000000 | (bdf << 8)) + b"\xef")
        dx(0xCFC)
        code.extend(b"\xed\x3d" + struct.pack("<I", identity) + b"\x74\x02\x0f\x0b")
    dx(0x404)
    code.extend(b"\x66\xb8\x00\x34\x66\xef\x0f\x0b")  # ACPI S5, forbidden fallthrough.
    return bzimage(code)


def dma_disk_fixture(*, write: bool) -> bytes:
    code = bytearray(b"\xfa")
    prd, buffer, dma = 0x1000, 0x20000, 0xC000

    def dx(port):
        code.extend(b"\x66\xba" + struct.pack("<H", port))

    def out(port, value, width=1):
        dx(port)
        if width == 1:
            code.extend(bytes((0xB0, value, 0xEE)))
        else:
            code.extend(b"\xb8" + struct.pack("<I", value) + b"\xef")

    def store(address, value):
        code.extend(b"\xc7\x05" + struct.pack("<II", address, value))  # MOV dword [abs32],imm32.

    out(0xCF8, 0x80000804, 4)  # PCI 00:01.0 Command register.
    out(0xCFC, 5, 4)  # I/O decode + bus master, no memory decode.
    store(prd, buffer)
    store(prd + 4, (1 << 31) | 512)  # PRD.EOT, one sector.
    if write:
        for offset in range(0, 512, 4):
            store(buffer + offset, int.from_bytes(SECTOR_PATTERN[offset:offset + 4], "little"))
    out(dma + 4, prd, 4)
    out(0x1F6, 0xE0)
    out(0x1F2, 1)
    for port in (0x1F3, 0x1F4, 0x1F5):
        out(port, 0)
    out(0x1F7, 0xCA if write else 0xC8)  # WRITE/READ DMA, LBA0.
    out(dma, 1 if write else 9)
    dx(dma + 2)
    poll_start = len(code)
    code.extend(b"\xec\xa8\x02\x74\x02\x0f\x0b")  # A PCI DMA abort fails immediately.
    code.extend(b"\xa8\x04")  # Wait for ATA IRQ latch, including late write completion.
    code.extend(bytes((0x74, (poll_start - (len(code) + 2)) & 0xFF)))
    code.extend(b"\xa8\x01\x74\x02\x0f\x0b")  # Exact EOT: ACTIVE must be clear.
    out(dma, 0 if write else 8)
    if not write:
        for offset in range(0, 512, 4):
            code.extend(b"\xa1" + struct.pack("<I", buffer + offset))  # MOV EAX,moffs32.
            code.extend(b"\x3d" + SECTOR_PATTERN[offset:offset + 4] + b"\x74\x02\x0f\x0b")
    dx(0x1F7)
    code.extend(b"\xec\x3c\x50\x74\x02\x0f\x0b")  # Ready, seek-complete; no ATA error/DRQ/BSY.
    dx(0x404)
    code.extend(b"\x66\xb8\x00\x34\x66\xef\x0f\x0b")
    return bzimage(code)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    with tempfile.TemporaryDirectory(prefix="sk-pc-cli-") as temporary:
        root = Path(temporary)
        kernel = root / "fixture.bzImage"
        bios = root / "fixture.rom"
        bios.write_bytes(bios_fixture())
        for backend in ("interp", "jit"):
            for timing in ([], ["--clock", "deterministic"]):
                result = subprocess.run([binary, "--bios", str(bios), "--backend", backend, "--ram-mib", "16",
                    *timing, "--timeout-ms", "500"], input=b"", capture_output=True, timeout=5)
                assert result.returncode == 124, result.stderr
                assert b"BIOS-reset-A20-ok\n" in result.stderr, result.stderr
                assert result.stdout == b"", result.stdout  # Diagnostic traffic cannot contaminate serial.
        bios.write_bytes(pc_sb16_fixture.bios_fixture())
        for backend in ("interp", "jit"):
            for timing in ([], ["--clock", "deterministic", "--deterministic-step-ns", "1000"]):
                result = subprocess.run([binary, "--bios", str(bios), "--backend", backend, "--ram-mib", "16",
                    "--sound", "sb16", "--audio", "none", *timing, "--timeout-ms", "500"],
                    input=b"", capture_output=True, timeout=5)
                assert result.returncode == 124 and b"SB16-DMA8-DMA16-OPL-ok\n" in result.stderr, result.stderr
        bios.write_bytes(pc_sb16_fixture.bios_fixture(diagnostic_failure=True))
        for backend in ("interp", "jit"):
            result = subprocess.run([binary, "--bios", str(bios), "--backend", backend, "--ram-mib", "16",
                "--sound", "sb16", "--audio", "none", "--timeout-ms", "500"],
                input=b"", capture_output=True, timeout=5)
            assert result.returncode == 1, result.stderr
            for detail in (b"SB16 DSP command is not implemented", b"I/O port: 0x000000000000022c",
                           b"I/O write value: 0x00000000000000ff", b"I/O width in bytes: 0x0000000000000001",
                           b"Physical address: unavailable", b"Instruction bytes: ee"):
                assert detail in result.stderr, (backend, detail, result.stderr)
            assert result.stdout == b"", result.stdout
        bios.write_bytes(bios_fixture())
        for option, value in (("--sound", "adlib"), ("--audio", "invalid")):
            result = subprocess.run([binary, "--bios", str(bios), option, value], input=b"", capture_output=True, timeout=5)
            assert result.returncode == 2, result.stderr
        for conflicting in (["--kernel", str(kernel)], ["--initrd", str(kernel)], ["--append", "x"]):
            result = subprocess.run([binary, "--bios", str(bios), *conflicting], input=b"", capture_output=True, timeout=5)
            assert result.returncode == 2, (conflicting, result.stderr)
        vga = root / "vga.rom"
        rom = bytearray(512)  # Smallest legacy option ROM; no private firmware bytes.
        rom[:4] = b"\x55\xaa\x01\xcb"  # Signature, size unit, RETF initialization entry.
        rom[-1] = -sum(rom) & 0xff
        vga.write_bytes(rom)
        bios.write_bytes(bios_fixture(vga_rom=True))
        result = subprocess.run([binary, "--bios", str(bios), "--vga-bios", str(vga), "--ram-mib", "16",
            "--timeout-ms", "500"], input=b"", capture_output=True, timeout=5)
        assert result.returncode == 124 and b"VGA-ROM-stream-ok\n" in result.stderr, result.stderr
        assert result.stdout == b""
        result = subprocess.run([binary, "--kernel", str(kernel), "--vga-bios", str(vga)],
            input=b"", capture_output=True, timeout=5)
        assert result.returncode == 2 and b"requires BIOS boot" in result.stderr, result.stderr
        rom[-1] ^= 1
        vga.write_bytes(rom)
        result = subprocess.run([binary, "--bios", str(bios), "--vga-bios", str(vga)],
            input=b"", capture_output=True, timeout=5)
        assert result.returncode == 1 and b"checksum" in result.stderr, result.stderr
        bios.write_bytes(b"invalid ROM")
        result = subprocess.run([binary, "--bios", str(bios)], input=b"", capture_output=True, timeout=5)
        assert result.returncode == 1 and b"64-KiB" in result.stderr, result.stderr
        inputs = b"\x00\x01xpra\xff\n"  # Host escapes must never apply to a pipe.
        kernel.write_bytes(serial_fixture(len(inputs)))
        # A 97-ns step deliberately does not divide the UART's character time.
        # Polling must reach deadlines without a zero-work loop or lost bytes.
        timings = ([], ["--clock", "deterministic", "--deterministic-step-ns", "97"])
        for backend, timing in product(("interp", "jit"), timings):
            process = subprocess.Popen([binary, "--kernel", str(kernel), "--ram-mib", "16",
                "--backend", backend, "--jit-fallback", "error", *timing, "--timeout-ms", "10000"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                # Guest FCR reset intentionally discards any already received
                # UART bytes. Wait for its ready marker before sending input.
                assert select.select([process.stdout], [], [], 10)[0], "PC UART did not become ready"
                prefix = process.stdout.readline()
                output, errors = process.communicate(inputs, timeout=15)
                assert process.returncode == 0, (backend, process.returncode, prefix + output, errors)
                assert prefix + output == b"PC-ready\n" + inputs, (backend, prefix + output, errors)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
        kernel.write_bytes(firmware_probe_fixture())
        for backend in ("interp", "jit"):
            result = subprocess.run([binary, "--kernel", str(kernel), "--ram-mib", "16",
                "--backend", backend, "--jit-fallback", "error", "--timeout-ms", "10000"],
                input=b"", capture_output=True, timeout=15)
            assert result.returncode == 0, (backend, "legacy firmware scan", result.stderr)
            assert result.stdout == b"", (backend, result.stdout)
        # Epoch 1 statistics use a "#1" instance suffix on stderr; serial stdout stays byte-transparent.
        result = subprocess.run([binary, "--kernel", str(kernel), "--ram-mib", "16", "--backend", "jit",
            "--jit-fallback", "error", "--jit-stats", "--timeout-ms", "10000"], input=b"", capture_output=True, timeout=15)
        assert result.returncode == 0 and result.stdout == b"", (result.stdout, result.stderr)
        record = json.loads(result.stderr.splitlines()[-1])
        assert record["kind"] == "x86-jit" and record["version"] == 1, record
        work = record["groups"]["x86.jit.work#1"]
        jit = record["groups"]["x86.jit#1"]
        returns = record["groups"]["x86.jit.native_returns#1"]
        assert work["attempts"] > 0 and jit["native_instructions"] > 0 and jit["fallback_instructions"] == 0, record
        assert sum(returns.values()) == jit["native_entries"], record
        assert "instructions" in record["host"] or "unavailable" in record["host"], record
        disk = root / "disk.raw"
        for backend in ("interp", "jit"):
            for network in (False, True):
                kernel.write_bytes(devices_fixture(network=network))
                result = subprocess.run([binary, "--kernel", str(kernel), "--ram-mib", "16",
                    "--backend", backend, "--jit-fallback", "error", "--net", "user" if network else "none",
                    "--timeout-ms", "10000"], input=b"", capture_output=True, timeout=15)
                assert result.returncode == 0 and not result.stderr, (backend, network, result.stderr)
            for write in (True, False):
                if write:
                    disk.write_bytes(bytes(4096))
                kernel.write_bytes(dma_disk_fixture(write=write))
                command = [binary, "--kernel", str(kernel), "--ram-mib", "16", "--backend", backend,
                    "--jit-fallback", "error", "--disk", str(disk), "--timeout-ms", "10000"]
                if write:
                    command.append("--disk-writable")
                result = subprocess.run(command, input=b"", capture_output=True, timeout=15)
                assert result.returncode == 0 and not result.stderr, (backend, "IDE DMA", write, result.stderr)
                assert disk.read_bytes() == SECTOR_PATTERN + bytes(4096 - 512)
        for backend in ("interp", "jit"):
            for policy in ("--disk-ephemeral", "--disk-writable"):
                disk.write_bytes(bytes(4096))  # Eight sectors; detect writes beyond LBA0 too.
                kernel.write_bytes(disk_fixture(write=True))
                command = [binary, "--kernel", str(kernel), "--ram-mib", "16", "--backend", backend,
                           "--jit-fallback", "error", "--disk", str(disk), policy, "--timeout-ms", "10000"]
                result = subprocess.run(command, input=b"", capture_output=True, timeout=15)
                assert result.returncode == 0, (backend, policy, result.stderr)
                expected = SECTOR_PATTERN + bytes(4096 - 512) if policy == "--disk-writable" else bytes(4096)
                assert disk.read_bytes() == expected, (backend, policy, "incorrect persisted sectors")
                if policy == "--disk-writable":
                    # A fresh process opens the resulting disk read-only and
                    # verifies every word through the guest-visible data port.
                    kernel.write_bytes(disk_fixture(write=False))
                    command.remove(policy)
                    result = subprocess.run(command, input=b"", capture_output=True, timeout=15)
                    assert result.returncode == 0, (backend, "relaunch", result.stderr)
        kernel.write_bytes(bzimage(b"\xfa\xf4"))  # HLT must wait; it is not process success.
        result = subprocess.run([binary, "--kernel", str(kernel), "--ram-mib", "16", "--timeout-ms", "100"],
                                input=b"", capture_output=True, timeout=5)
        assert result.returncode == 124, result.stderr
        # These presentation-only preferences must be parsed independently of
        # the engine and reject a missing Cocoa window before loading a guest.
        for scaling in ('sharp', 'integer'):
            result = subprocess.run([binary, '--kernel', str(kernel), '--display-scaling', scaling],
                                    capture_output=True, timeout=5)
            assert result.returncode == 2 and b'requires --display cocoa' in result.stderr, result
            result = subprocess.run([binary, '--kernel', str(kernel), '--display', 'cocoa',
                                     '--display-scaling', scaling, '--ram-mib', '16', '--timeout-ms', '250'],
                                    input=b'', capture_output=True, timeout=10)
            assert result.returncode == 124 and b'PC execution timed out' in result.stderr, result
        kernel.write_bytes(bzimage(b"\x0f\x0b"))  # #UD with no IDT eventually shuts down the CPU.
        result = subprocess.run([binary, "--kernel", str(kernel), "--ram-mib", "16", "--timeout-ms", "1000"],
                                input=b"", capture_output=True, timeout=5)
        assert result.returncode == 1 and b"Guest PC:" in result.stderr, result.stderr
        # NEG is legal on RAM, but this device RMW family is still unsupported.
        # The CPU failure has instruction bytes but no physical-address metadata;
        # a default-zero exit field must not look like an actual access at zero.
        apic_address = 0xFEE00000
        kernel.write_bytes(bzimage(b"\xbb" + struct.pack("<I", apic_address) + b"\xf7\x1b"))  # MOV EBX,APIC; NEG dword [EBX].
        for backend in ("interp", "jit"):
            result = subprocess.run([binary, "--kernel", str(kernel), "--backend", backend,
                                     "--ram-mib", "16", "--timeout-ms", "1000"],
                                    input=b"", capture_output=True, timeout=5)
            assert result.returncode == 1, result.stderr
            assert b"Physical address: unavailable\n" in result.stderr, result.stderr
            assert b"Instruction bytes: f7 1b\n" in result.stderr, result.stderr
        invalid = root / "invalid"
        invalid.write_bytes(b"invalid kernel")
        result = subprocess.run([binary, "--kernel", str(invalid)], input=b"", capture_output=True, timeout=5)
        assert result.returncode == 1 and b"bzImage" in result.stderr
        for options in (["--clock", "deterministic", "--deterministic-step-ns", "0"],
                        ["--clock", "deterministic", "--deterministic-step-ns", "1001"],
                        ["--deterministic-step-ns", "100"]):
            result = subprocess.run([binary, "--kernel", str(invalid), *options],
                                    input=b"", capture_output=True, timeout=5)
            assert result.returncode == 2 and b"step duration" in result.stderr, result.stderr
    print("PC CLI: BIOS RESET/A20/debugcon, interpreter/JIT firmware entry, firmware scan, UART, PS/2, PCI IDE DMA, optional user network and ISA SB16 DMA8/DMA16/OPL, ATA PIO write/relaunch and ephemeral policy, S5, HLT timeout and fault instruction/address diagnostics passed")


if __name__ == "__main__":
    main()
