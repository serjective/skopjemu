#!/usr/bin/env python3
"""Execute synthetic PowerPC ROMs through UniNorth/VGA and inspect complete PPM frames."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

from test_powerpc_firmware_probe import INSTRUCTION_LIMIT, RESET_VECTOR, TIMEOUT_SECONDS, named_value, rom

PCI_SELECT = 0xF2800000
PCI_DATA = 0xF2C00000
VGA_SELECT = 0x80001000  # Compatibility enable + bus0/device2/function0.
FRAMEBUFFER = 0x82000000  # 16-MiB-aligned BAR0 within the main UniNorth aperture.
REGISTERS = 0x81000000  # BAR2, 4 KiB.
ISA_IO = 0xF2000000
FW_CFG = 0xF0000510  # BE selector followed by byte-stream data at +2.
MEMORY_ENABLE = 2  # PCI command MSE; DMA/bus mastering is unnecessary.
VBE_ENABLE_NOCLEAR = 0x81
VGA_PALETTE_ENABLE = 0x20  # Attribute index PAS bit; no implicit VGA unblank.
LITTLE_FRAMEBUFFER = 0x1E1E1E1E  # Standard-VGA QEXT framebuffer order selector.
STOP = 0x7C1C42A6  # mfspr r0,284: deliberately unsupported, precise probe stop.


def load(register: int, value: int) -> list[int]:
    return [0x3C000000 | register << 21 | value >> 16,
            0x60000000 | register << 21 | register << 16 | value & 0xFFFF]


def store(address: int, value: int, width: int = 4, little: bool = True) -> list[int]:
    # r4 holds physical address, r5 value. Indexed byte-reverse instructions
    # write LE device registers; ordinary BE stores write PowerMac pixel words.
    reverse = {2: 0x7CA0272C, 4: 0x7CA0252C}  # sthbrx/stwbrx r5,0,r4.
    normal = {1: 0x98A40000, 2: 0xB0A40000, 4: 0x90A40000}  # stb/sth/stw r5,0(r4).
    word = reverse[width] if little and width != 1 else normal[width]
    return load(4, address) + load(5, value) + [word]


def read(address: int, target: int, width: int = 4, little: bool = True) -> list[int]:
    if little and width != 1:
        # lwbrx/lhbrx rT,0,r4; XO=534/790.
        word = (31 << 26) | target << 21 | 4 << 11 | ({4: 534, 2: 790}[width] << 1)
    else:
        word = {1: 34, 2: 40, 4: 32}[width] << 26 | target << 21 | 4 << 16
    return load(4, address) + [word]


def config(offset: int, value: int) -> list[int]:
    return store(PCI_SELECT, VGA_SELECT + offset) + store(PCI_DATA, value)


def discovery() -> list[int]:
    return (store(PCI_SELECT, VGA_SELECT) + read(PCI_DATA, 20) + read(PCI_DATA, 21, little=False)
            + store(PCI_SELECT, VGA_SELECT + 8) + read(PCI_DATA, 22)
            + store(FW_CFG, 4, 2, little=False) + read(FW_CFG + 2, 23, 1)
            + store(FW_CFG, 0x8000, 2, little=False)
            + read(FW_CFG + 2, 24, 1) + read(FW_CFG + 2, 25, 1))


def mode_register(index: int, value: int, ports: bool) -> list[int]:
    if ports:
        return store(ISA_IO + 0x1CE, index, 2) + store(ISA_IO + 0x1D0, value, 2)
    return store(REGISTERS + 0x500 + index * 2, value, 2)


def fixture(depth: int, width: int, height: int, ports: bool, little: bool,
            blank: bool = False, disable_bar: bool = False) -> tuple[list[int], bytes]:
    words = discovery() + config(0x10, FRAMEBUFFER) + config(0x18, REGISTERS) + config(4, MEMORY_ENABLE)
    for index, value in ((1, width), (2, height), (3, depth), (4, VBE_ENABLE_NOCLEAR)):
        words += mode_register(index, value, ports)
    if little:
        words += store(REGISTERS + 0x604, LITTLE_FRAMEBUFFER)
    words += store(ISA_IO + 0x3C0, VGA_PALETTE_ENABLE, 1)
    if depth == 8:
        words += store(ISA_IO + 0x3C8, 0, 1)  # DAC write index.
        for index in range(256):
            for component in (index & 63, (index * 3) & 63, (index * 7) & 63):
                words += store(ISA_IO + 0x3C9, component, 1)
    storage_bytes = depth // 8
    seed, increment = (0x102030, 0x010307) if depth == 32 else (0x1234, 17)
    words += load(4, FRAMEBUFFER) + load(5, seed) + load(6, increment) + load(7, width * height)
    words += [0x7CE903A6]  # mtctr r7: independent bounded fill loop.
    words += [({1: 0x98A40000, 2: 0xB0A40000, 4: 0x90A40000}[storage_bytes]
               if not little or storage_bytes == 1 else {2: 0x7CA0272C, 4: 0x7CA0252C}[storage_bytes]),
              0x38840000 | storage_bytes,  # addi r4,r4,pixel storage bytes.
              0x7CA53214,  # add r5,r5,r6.
              0x4200FFF4]  # bdnz -12: store/increment address/increment value.
    if blank:
        words += read(ISA_IO + 0x3BA, 26, 1)  # Reset attribute flip-flop (mono reset decode).
        words += store(ISA_IO + 0x3C0, 0, 1)
    if disable_bar:
        words += config(4, 0) + store(FRAMEBUFFER, 0xFFFFFFFF, little=False) + read(FRAMEBUFFER, 28)
        words += store(ISA_IO + 0x1CE, 1, 2) + read(ISA_IO + 0x1D0, 29, 2)
    words += [0x48000000]  # b .: normal slices must keep sampling the VGA endpoint.
    expected = bytearray()
    for index in range(width * height):
        value = seed + index * increment
        if blank:
            rgb = (0, 0, 0)
        elif depth == 32:
            rgb = ((value >> 16) & 255, (value >> 8) & 255, value & 255)
        elif depth == 16:
            rgb = (((value >> 11) & 31) << 3, ((value >> 5) & 63) << 2, (value & 31) << 3)
        else:
            # Six-bit VGA DAC expansion replicates bit 0 into the low two bits.
            rgb = tuple((v << 2) | (3 if v & 1 else 0)
                        for v in (value & 63, (value * 3) & 63, (value * 7) & 63))
        expected.extend(rgb)
    return words, f"P6\n{width} {height}\n255\n".encode() + expected


def gprs(log: str) -> dict[int, int]:
    return {int(index, 16): int(value, 16) for value, index in
            re.findall(r"^GPR(0x[0-9a-f]+)\nindex=(0x[0-9a-f]+)$", log, re.MULTILINE)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    summary_path = args.output / "summary.json"
    summary_path.write_text('{"passed": false}\n')
    reports = []

    def execute(name: str, words: list[int], capture: bool = True, remove: bool = True):
        image = rom(words)
        path, ppm = args.output / f"{name}.elf", args.output / f"{name}.ppm"
        path.write_bytes(image)
        if remove:
            ppm.unlink(missing_ok=True)
        command = [str(args.probe.resolve()), str(path.resolve()), "1"]
        if capture:
            command += ["--display-capture", str(ppm.resolve())]
        result = subprocess.run(command, capture_output=True, timeout=TIMEOUT_SECONDS)
        suffix = "" if remove else "_existing_capture"
        (args.output / f"{name}{suffix}.stderr").write_bytes(result.stderr)
        assert not result.stdout, "display capture must preserve serial-only stdout"
        return result, ppm, hashlib.sha256(image).hexdigest()

    for attached in (False, True):
        name = "unprogrammed" if attached else "headless"
        result, ppm, digest = execute(name, discovery() + [STOP], capture=attached)
        assert result.returncode == (1 if attached else 2), result.stderr.decode()
        registers = gprs(result.stderr.decode())
        assert registers[20] == (0x11111234 if attached else 0xFFFFFFFF)
        assert registers[21] == (0x34121111 if attached else 0xFFFFFFFF)
        assert registers[22] == (0x03000002 if attached else 0xFFFFFFFF)
        assert registers[23] == (0 if attached else 1)
        assert (registers[24] | registers[25] << 8) == 800
        assert not ppm.exists(), "no guest mode means no invented frame"
        if attached:
            assert b"no complete VGA frame was published" in result.stderr
        reports.append({"fixture": name, "rom_sha256": digest})

    # Cross both tile axes; the first frame requires six tiles / two board polls.
    cases = [("be32_ports", 32, 264, 129, True, False, False, False),
             ("le32_mmio", 32, 136, 130, False, True, False, False),
             ("be16_mmio", 16, 136, 130, False, False, False, False),
             ("indexed8_ports", 8, 136, 130, True, False, False, False),
             ("blank", 32, 264, 129, True, False, True, False),
             ("disabled_bar", 32, 264, 129, True, False, False, True)]
    for name, *parameters in cases:
        words, expected = fixture(*parameters)
        result, ppm, digest = execute(name, words)
        log = result.stderr.decode()
        assert result.returncode == 124, log
        assert named_value(log, "attempted instructions=") == INSTRUCTION_LIMIT
        assert named_value(log, "instruction budget exhausted at PC=") == RESET_VECTOR + (len(words) - 1) * 4
        actual = ppm.read_bytes()
        assert actual == expected, f"{name}: published frame differs from independent RGB expectation"
        if name == "disabled_bar":
            registers = gprs(log)
            assert registers[28] == 0xFFFFFFFF and registers[29] == parameters[1]
        reports.append({"fixture": name, "rom_sha256": digest, "ppm_sha256": hashlib.sha256(actual).hexdigest(),
                        "pixels": parameters[1] * parameters[2], "instruction_attempts": INSTRUCTION_LIMIT})
        if name == "be32_ports":
            # The common create_new writer must preserve an existing capture.
            result, _, _ = execute(name, words, remove=False)
            assert result.returncode == 1 and b"output must not already exist" in result.stderr
            assert ppm.read_bytes() == expected
    # Sleep after drawing. VGA's next sample must join the decrementer deadline
    # in board idle scheduling; no guest polling loop forces publication here.
    words, expected = fixture(32, 264, 129, True, False)
    words = words[:-1] + load(4, 1 << 23) + [0x7C90FBA6]  # HID0[DOZE].
    words += load(5, 1_000_000) + [0x7CB603A6]  # mtdec r5: 40 ms at 25 MHz.
    words += load(6, (1 << 18) | (1 << 15) | (1 << 6)) + [0x7CC00124]  # MSR POW|EE|IP.
    setup_words = len(words)
    decrementer_vector = 0xFFF00900
    handler_index = (decrementer_vector - RESET_VECTOR) // 4
    assert len(words) < handler_index
    words += [0] * (handler_index - len(words)) + [0x38630001, STOP]  # addi r3,r3,1; stop.
    result, ppm, digest = execute("idle_publication", words)
    log = result.stderr.decode()
    assert result.returncode == 2, log
    assert named_value(log, "PC=") == decrementer_vector + 4
    # The fill loop executes four instructions per pixel, replacing one
    # statically counted iteration in the ROM's setup-word count.
    assert named_value(log, "attempted instructions=") == setup_words + 4 * (264 * 129 - 1) + 2
    assert named_value(log, "idle events=") > 1 and gprs(log)[3] == 1
    assert ppm.read_bytes() == expected
    reports.append({"fixture": "idle_publication", "rom_sha256": digest,
                    "ppm_sha256": hashlib.sha256(expected).hexdigest(), "pixels": 264 * 129,
                    "idle_events": named_value(log, "idle events=")})
    summary_path.write_text(json.dumps({"passed": True,
        "scope": "synthetic CPU to UniNorth/VGA, metadata, complete-frame PPM and file ownership; no OS or native window",
        "probe_sha256": hashlib.sha256(args.probe.read_bytes()).hexdigest(), "fixtures": reports}, indent=2) + "\n")
    print("PowerPC display: discovery, metadata, 189,264 pixels, blanking, BAR gates, idle publication and capture ownership passed")


if __name__ == "__main__":
    main()
