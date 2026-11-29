#!/usr/bin/env python3
"""Create synthetic VGA/OHCI firmware for native-window input acceptance.

The guest enumerates the two HID devices and sends successive keyboard/pointer
reports over SCC A. It contains no operating system and reads no installation
media. Wire encodings follow the independent powerpc_session_usb test fixture.
"""
import argparse
import hashlib
import json
from pathlib import Path

import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from test_powerpc_cli import SCC_DATA, console
from test_powerpc_display import PCI_SELECT, PCI_DATA, STOP, fixture, load, read, store
from test_powerpc_firmware_probe import rom

OHCI_BASE = 0x80100000
OHCI_SELECT = 0x80006800  # Main PCI bus, device13/function0, compatibility enable.
ENDPOINT = 0x100  # HCCA occupies the first 256 bytes of guest RAM at GPA zero.
SETUP_TD = 0x200
STATUS_TD = 0x210
TAIL_TD = 0x220  # Software sentinel, never executed.
SETUP_BYTES = 0x3000
REPORT_BYTES = 0x4000
# Independent periodic ED/TD pools, all 16-byte aligned and outside HCCA and
# the enumeration descriptors. Each endpoint has one active TD and a sentinel.
KEYBOARD_ED, POINTER_ED = 0x140, 0x150
KEYBOARD_TD, KEYBOARD_TAIL = 0x240, 0x250
POINTER_TD, POINTER_TAIL = 0x260, 0x270
POINTER_REPORT_BYTES = REPORT_BYTES + 16
HCCA_DONE_HEAD = 0x84
PERIODIC_SLOTS = 32  # HCCA interrupt table, indexed by frame number modulo32.
HC_OPERATIONAL = 2 << 6  # HcControl.HCFS[7:6].
PERIODIC_ENABLE = 1 << 2  # HcControl.PLE; enumeration uses CLE instead.
RECORD_FORMAT = "hid-endpoints-v2"  # K+keyboard+R or P+pointer+R, independently emitted.
MAX_PACKET_64 = 64 << 16  # Endpoint descriptor MPS[26:16].
TD_SETUP = 0xF2000000  # CC=not-accessed, DATA0, SETUP, immediate done interrupt.
TD_INPUT = 0xF3140000  # CC=not-accessed, DATA1, IN, short-packet rounding.
WRITEBACK_DONE = 2  # HcInterruptStatus.WDH, bit1; W1C acknowledgment.
SCANOUT_WAIT_TICKS = 500_000  # 20 ms at 25 MHz, covering one 60-Hz VGA sample after the fill.


class Program:
    def __init__(self, words: list[int]):
        self.words = words
        self.labels: dict[str, int] = {}
        self.branches: list[tuple[int, str, int]] = []

    def label(self, name: str):
        assert name not in self.labels
        self.labels[name] = len(self.words)

    def branch(self, label: str, condition: str = "always"):
        # PPC I-form b (26-bit displacement) or B-form beq/bne (16-bit), testing
        # CR0. Both include two zero alignment bits. Signed byte offsets are
        # relative to the branch instruction, not to its successor.
        opcode = {"always": 0x48000000, "equal": 0x41820000, "unequal": 0x40820000}[condition]
        self.branches.append((len(self.words), label, opcode))
        self.words.append(opcode)

    def finish(self) -> bytes:
        for index, label, opcode in self.branches:
            displacement = (self.labels[label] - index) * 4
            bits = 26 if opcode == 0x48000000 else 16
            assert -(1 << (bits - 1)) <= displacement < 1 << (bits - 1)
            self.words[index] = opcode | (displacement & ((1 << bits) - 4))
        return rom(self.words)

    def write(self, address: int, value: int):
        # PCI MMIO and RAM descriptors are little endian, independent of PPC.
        self.words += store(address, value)

    def descriptor(self, address: int, flags: int, start: int, following: int, end: int):
        for offset, value in zip((0, 4, 8, 12), (flags, start, following, end)):
            self.write(address + offset, value)

    def submit(self, device: int):
        self.descriptor(ENDPOINT, MAX_PACKET_64 | device, TAIL_TD, SETUP_TD, 0)  # ED.EN=control0.
        self.write(OHCI_BASE + 8, 2)  # HcCommandStatus.ControlListFilled.
        self.words += load(4, OHCI_BASE + 0x0C)
        # Big-endian lwz sees the little-endian WDH byte in bits31:24.
        self.words += [0x80A40000, 0x74A50200, 0x4182FFF8]  # lwz; andis. WDH; beq poll.
        self.write(OHCI_BASE + 0x0C, WRITEBACK_DONE)

    def control(self, request: int, value: int, address: int, request_type: int = 0):
        self.write(SETUP_BYTES, value << 16 | request << 8 | request_type)
        self.write(SETUP_BYTES + 4, 0)
        self.descriptor(SETUP_TD, TD_SETUP, SETUP_BYTES, STATUS_TD, SETUP_BYTES + 7)
        self.descriptor(STATUS_TD, TD_INPUT, 0, TAIL_TD, 0)
        self.submit(address)

    def arm_report(self, endpoint: int, transfer: int, tail: int, buffer: int, count: int):
        self.descriptor(transfer, TD_INPUT, buffer, tail, buffer + count - 1)
        # Publish the new ED head last. The controller cannot see a partly
        # initialized TD while its old head still equals the tail sentinel.
        self.write(endpoint + 8, transfer)

    def completed_report(self, tag: str, endpoint: int, transfer: int, tail: int, buffer: int, count: int):
        self.label(tag)
        # Only a published done-list TD is software-owned. Preserve its reverse
        # link in r8 before reusing it; r4/r5/r6 are the emission scratch registers.
        self.words += read(transfer + 8, 8)
        self.words += load(4, transfer + 3) + [0x88A40000, 0x70A500F0]  # lbz; andi. CC[31:28].
        self.branch("fault", "unequal")  # Never emit a failed DMA transfer as input.
        self.words += store(SCC_DATA, ord(tag), 1)
        self.words += load(4, buffer) + load(6, SCC_DATA)
        for index in range(count):
            self.words += [0x88A40000 | index, 0x98A60000]  # lbz r5,index(r4); stb r5,0(r6).
        self.words += store(SCC_DATA, ord("R"), 1)
        self.arm_report(endpoint, transfer, tail, buffer, count)
        self.branch("next_done")


def build(pointer: str, idle_device: int | None = None) -> tuple[bytes, bytes]:
    words, pixels = fixture(32, 264, 129, ports=False, little=False)
    words[-1:] = load(7, SCANOUT_WAIT_TICKS) + [0x7CE903A6, 0x42000000]  # mtctr; bdnz .
    guest = Program(words + console())
    guest.write(PCI_SELECT, OHCI_SELECT + 0x10)
    guest.write(PCI_DATA, OHCI_BASE)
    guest.write(PCI_SELECT, OHCI_SELECT + 4)
    guest.write(PCI_DATA, 6)  # PCI memory decode and bus mastering.
    guest.write(OHCI_BASE + 0x20, ENDPOINT)  # HcControlHeadED.
    guest.write(OHCI_BASE + 4, 0x90)  # HCFS operational | control-list enable.
    for port in (1, 2):
        guest.write(OHCI_BASE + 0x50 + port * 4, 0x10)  # Root-port reset exposes just this new device at0.
        guest.control(5, port, address=0)  # SET_ADDRESS, applied after status completion.
        guest.control(9, 1, address=port)  # SET_CONFIGURATION(1).
    if idle_device is not None:
        assert idle_device in (1, 2)
        # HID SET_IDLE, duration1=4ms, report ID0; only for automated preflights.
        # The other endpoint remains idle/NAKing after its initial released report.
        guest.control(10, 1 << 8, address=idle_device, request_type=0x21)

    pointer_count = 7 if pointer == "absolute" else 5
    guest.write(OHCI_BASE + 4, HC_OPERATIONAL)  # Stop the drained enumeration list.
    guest.write(HCCA_DONE_HEAD, 0)
    endpoint_one = 1 << 7  # ED.EN[10:7], HID interrupt endpoint1.
    guest.descriptor(KEYBOARD_ED, MAX_PACKET_64 | endpoint_one | 1, KEYBOARD_TAIL, KEYBOARD_TAIL, POINTER_ED)
    guest.descriptor(POINTER_ED, MAX_PACKET_64 | endpoint_one | 2, POINTER_TAIL, POINTER_TAIL, 0)
    guest.arm_report(KEYBOARD_ED, KEYBOARD_TD, KEYBOARD_TAIL, REPORT_BYTES, 8)
    guest.arm_report(POINTER_ED, POINTER_TD, POINTER_TAIL, POINTER_REPORT_BYTES, pointer_count)
    for slot in range(PERIODIC_SLOTS):
        guest.write(slot * 4, KEYBOARD_ED)  # Both endpoints are visited every 1-ms USB frame.
    guest.write(OHCI_BASE + 4, HC_OPERATIONAL | PERIODIC_ENABLE)
    guest.label("wait_done")
    guest.words += read(OHCI_BASE + 0x0C, 5) + [0x70A50002]  # andi. r5,r5,WDH.
    guest.branch("wait_done", "equal")
    guest.words += read(HCCA_DONE_HEAD, 7)
    guest.words += [0x54E70036]  # rlwinm r7,r7,0,0,27: clear done-head flag/alignment bits.
    guest.label("consume_done")
    guest.words += [0x2C070000 | KEYBOARD_TD]  # cmpwi r7,KEYBOARD_TD.
    guest.branch("K", "equal")
    guest.words += [0x2C070000 | POINTER_TD]  # cmpwi r7,POINTER_TD.
    guest.branch("P", "equal")
    guest.branch("fault")  # Unknown completion pointer is a fixture failure.
    guest.completed_report("K", KEYBOARD_ED, KEYBOARD_TD, KEYBOARD_TAIL, REPORT_BYTES, 8)
    guest.completed_report("P", POINTER_ED, POINTER_TD, POINTER_TAIL, POINTER_REPORT_BYTES, pointer_count)
    guest.label("next_done")
    guest.words += [0x7D074378, 0x2C070000]  # mr r7,r8; cmpwi r7,0.
    guest.branch("consume_done", "unequal")
    guest.write(HCCA_DONE_HEAD, 0)
    guest.write(OHCI_BASE + 0x0C, WRITEBACK_DONE)  # Permit the controller's next completion publication.
    guest.branch("wait_done")
    guest.label("fault")
    guest.words += [STOP]
    return guest.finish(), pixels


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new fixture directory")
    parser.add_argument("--pointer", choices=("absolute", "relative"), default="absolute")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    firmware, pixels = build(args.pointer)
    (args.output / "firmware.elf").write_bytes(firmware)
    (args.output / "expected.ppm").write_bytes(pixels)
    (args.output / "fixture.json").write_text(json.dumps({
        "firmware_sha256": hashlib.sha256(firmware).hexdigest(),
        "pointer": args.pointer,
        "keyboard_bytes": 8,
        "pointer_bytes": 7 if args.pointer == "absolute" else 5,
        "record_format": RECORD_FORMAT,
        "terminator": "R",
        "note": "Keyboard and pointer reports complete independently; native input is still required for acceptance.",
    }, indent=2) + "\n")
    print(args.output / "firmware.elf")


if __name__ == "__main__":
    main()
