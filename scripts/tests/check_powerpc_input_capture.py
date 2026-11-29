#!/usr/bin/env python3
"""Validate retained HID/PPM evidence from build_powerpc_input_fixture.py.

This reads local artifacts only. Native input must come from desktop automation
or a person; a passing synthetic preflight is not native-input acceptance.
"""
import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

LEFT_BUTTON = 1  # Bit0 in the shared HID pointer report's button byte.
KEYBOARD_BYTES = 8  # USB boot-keyboard report: modifiers, reserved byte, six usages.
PAIRED_FORMAT = "hid-pairs-v1"  # Legacy fixtures omitted the record_format field.
ENDPOINT_FORMAT = "hid-endpoints-v2"


@dataclass
class Reports:
    keyboard: list[bytes]
    pointer: list[bytes]
    records: int
    incomplete_tail: bytes


def parse_reports(serial: bytes, pointer_size: int, record_format: str) -> Reports:
    assert pointer_size in (5, 7), "unexpected HID pointer report size"
    keyboard, pointer = [], []
    offset = 0
    records = 0
    assert record_format in (PAIRED_FORMAT, ENDPOINT_FORMAT), "unknown capture record format"
    while offset < len(serial):
        if record_format == PAIRED_FORMAT:
            size = KEYBOARD_BYTES + pointer_size + 1
            if len(serial) - offset < size:
                break
            record = serial[offset:offset + size]
            assert record[-1:] == b"R", "unexpected report framing"
            keyboard.append(record[:KEYBOARD_BYTES])
            pointer.append(record[KEYBOARD_BYTES:-1])
        else:
            tag = serial[offset:offset + 1]
            assert tag in (b"K", b"P"), "unexpected endpoint tag"
            size = (KEYBOARD_BYTES if tag == b"K" else pointer_size) + 2
            if len(serial) - offset < size:
                break
            record = serial[offset:offset + size]
            assert record[-1:] == b"R", "unexpected report framing"
            (keyboard if tag == b"K" else pointer).append(record[1:-1])
        offset += size
        records += 1
    # Host stop can interrupt endpoint polling or the per-byte SCC writes.
    # Partial output must never count as an observed key/button/motion report.
    return Reports(keyboard, pointer, records, serial[offset:])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True, help="exact executable used for this capture")
    parser.add_argument("--serial", type=Path, required=True)
    parser.add_argument("--frame", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new JSON validation result")
    args = parser.parse_args()
    manifest = json.loads((args.fixture / "fixture.json").read_text())
    firmware = (args.fixture / "firmware.elf").read_bytes()
    assert hashlib.sha256(firmware).hexdigest() == manifest["firmware_sha256"]
    serial = args.serial.read_bytes()
    pointer_size = manifest["pointer_bytes"]
    assert manifest["pointer"] in ("absolute", "relative"), "unknown pointer mode"
    assert pointer_size == (7 if manifest["pointer"] == "absolute" else 5)
    record_format = manifest.get("record_format", PAIRED_FORMAT)
    reports = parse_reports(serial, pointer_size, record_format)
    assert reports.keyboard and reports.pointer, "missing complete keyboard/pointer reports"
    keyboard, pointer = reports.keyboard, reports.pointer
    # USB HID usages 4/5 are A/B. Check the exact boot-keyboard report, including
    # modifier/reserved bytes; arbitrary serial text must not count as input.
    for usage in (4, 5):
        pressed = bytes([0, 0, usage, 0, 0, 0, 0, 0])
        assert pressed in keyboard, f"missing native key usage {usage}"
        assert bytes(8) in keyboard[keyboard.index(pressed) + 1:], "key release did not reach the guest"
    pressed_index = next((i for i, report in enumerate(pointer) if report[0] & LEFT_BUTTON), None)
    assert pressed_index is not None, "missing left-button press"
    assert any((report[0] & LEFT_BUTTON) == 0 for report in pointer[pressed_index + 1:]), "missing left-button release"
    if manifest["pointer"] == "absolute":
        positions = [(int.from_bytes(report[1:3], "little"), int.from_bytes(report[3:5], "little")) for report in pointer]
        assert all(x <= 32767 and y <= 32767 for x, y in positions), "absolute coordinates exceed HID logical range"
        assert len(set(positions) - {(0, 0)}) >= 2, "move/click at two different guest positions"
    else:
        assert any(report[1] or report[2] for report in pointer), "missing relative mouse motion"
    frame = args.frame.read_bytes()
    assert frame == (args.fixture / "expected.ppm").read_bytes(), "final frame differs from the guest pixels"
    result = {"passed": True, "pointer": manifest["pointer"], "record_format": record_format,
              "records": reports.records, "keyboard_reports": len(keyboard), "pointer_reports": len(pointer),
              "incomplete_tail_hex": reports.incomplete_tail.hex(),
              "binary_sha256": hashlib.sha256(args.binary.read_bytes()).hexdigest(),
              "firmware_sha256": manifest["firmware_sha256"],
              "serial_sha256": hashlib.sha256(serial).hexdigest(), "frame_sha256": hashlib.sha256(frame).hexdigest(),
              "checks": ["A/B press and release", "left-button press and release", "pointer motion", "exact final guest frame"]}
    with args.output.open("x") as output:
        output.write(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
