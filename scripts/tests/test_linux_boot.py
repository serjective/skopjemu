#!/usr/bin/env python3
"""Validate Linux loading/DTB/CLI without requiring an external Linux image."""
import argparse
import json
from pathlib import Path
import struct
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
RAM_BASE = 0x40000000
DTB_RESERVATION = 65536


def decode_tree(blob):
    magic, total, structure, strings, reserve, version, compatible, cpu, names_size, structure_size = struct.unpack_from(">10I", blob)
    assert (magic, total, version, compatible, cpu) == (0xd00dfeed, len(blob), 17, 16, 0)
    assert reserve == 40 and structure >= reserve + 32 and strings == structure + structure_size
    assert strings + names_size == total
    names = blob[strings:]
    at = structure
    stack = []
    nodes = {}
    while at < strings:
        token = struct.unpack_from(">I", blob, at)[0]
        at += 4
        if token == 1:
            end = blob.index(0, at)
            stack.append(blob[at:end].decode())
            nodes["/".join(stack)] = {}
            at = (end + 4) & ~3
        elif token == 2:
            stack.pop()
        elif token == 3:
            size, offset = struct.unpack_from(">II", blob, at)
            at += 8
            assert offset < names_size and at + size <= strings
            name = names[offset:names.index(0, offset)].decode()
            nodes["/".join(stack)][name] = blob[at:at + size]
            at = (at + size + 3) & ~3
        elif token == 9:
            assert not stack and at == strings
            return nodes, struct.unpack_from(">4Q", blob, reserve)
        else:
            raise AssertionError(f"invalid FDT token {token}")
    raise AssertionError("missing FDT_END")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    binary = str(args.binary.resolve())
    original = (ROOT / "build/guests/linux_boot.bin").read_bytes()
    results = []

    def run(arguments):
        return subprocess.run([binary, *arguments, "--timeout-ms", "5000"], input=b"", capture_output=True, timeout=8)

    debug = run(["--backend", "hvf", "--image", str(ROOT / "build/guests/hvf_debug.elf")])
    assert debug.returncode == 0 and debug.stdout == b"D" and not debug.stderr, debug
    enabled = run(["--backend", "hvf", "--image", str(ROOT / "build/guests/hvf_debug_enable.elf")])
    assert enabled.returncode == 0 and enabled.stdout == b"D\n" and not enabled.stderr, enabled
    results.append("HVF debug storage and native guest breakpoint/watchpoint/step exceptions")

    with tempfile.TemporaryDirectory(prefix="skopjemu-linux-boot-") as folder:
        kernel = Path(folder) / "Image"
        initrd = Path(folder) / "initrd"
        initrd.write_bytes(b"A\0\xff")
        commandline = 'console=ttyAMA0 test="spaces stay intact"'
        for ram_mib, offset, with_initrd in ((64, 0, True), (128, 0x80000, True), (64, 0, False),
                                           (4096, 0x80000, True), (8192, 0x80000, True)):
            image = bytearray(original)
            struct.pack_into("<Q", image, 8, offset)
            kernel.write_bytes(image)
            arguments = ["--kernel", str(kernel), "--ram-mib", str(ram_mib), "--append", commandline]
            if ram_mib == 64 and offset == 0 and with_initrd:
                # Linux's implicit HVF selection also accepts the explicit cycle
                # compatibility mode, without advertising a PMUv3 device.
                arguments += ["--pmu", "cycles"]
            large_ram = ram_mib > 1024
            if large_ram:
                arguments += ["--machine", "virt-aarch64-v2"]
            if with_initrd:
                arguments += ["--initrd", str(initrd)]
            if not with_initrd:
                arguments += ["--display", "headless"]
            result = run(arguments)
            assert result.returncode == 0 and not result.stderr, result
            dtb, reserved_registers, zero_tail, initrd_word = struct.unpack_from("<4Q", result.stdout)
            expected_dtb = RAM_BASE + ram_mib * 1024 * 1024 - DTB_RESERVATION
            assert (dtb, reserved_registers, zero_tail) == (expected_dtb, 0, 0)
            assert initrd_word == (0xff0041 if with_initrd else 0)
            nodes, reserve = decode_tree(result.stdout[32:])
            assert reserve == (dtb, DTB_RESERVATION, 0, 0)
            assert nodes["/chosen"]["bootargs"] == commandline.encode() + b"\0"
            if with_initrd:
                start = struct.unpack(">Q", nodes["/chosen"]["linux,initrd-start"])[0]
                end = struct.unpack(">Q", nodes["/chosen"]["linux,initrd-end"])[0]
                assert (start, end) == (dtb - DTB_RESERVATION, dtb - DTB_RESERVATION + 3)
            else:
                assert "linux,initrd-start" not in nodes["/chosen"]
            assert nodes["/timer"]["compatible"] == b"arm,armv8-timer\0"
            expected_timers = (0, 1, 1, 14, 4, 1, 1, 11, 4, 0) if large_ram else (0, 0, 1, 1, 11, 4, 0)
            assert nodes["/timer"]["interrupts-extended"] == struct.pack(f'>{len(expected_timers)}I', *expected_timers)
            assert struct.unpack('>2Q', nodes['/memory@40000000']['reg']) == (RAM_BASE, ram_mib * 1024 * 1024)
            assert "interrupts" not in nodes["/timer"]
            assert nodes["/psci"]["method"] == b"smc\0"
            rtc = nodes["/rtc@9010000"]
            assert rtc["compatible"] == b"arm,pl031\0arm,primecell\0"
            assert struct.unpack(">4I", rtc["reg"]) == (0, 0x09010000, 0, 4096)
            assert struct.unpack(">3I", rtc["interrupts"]) == (0, 2, 4)
            assert rtc["clocks"] == struct.pack(">I", 2) and rtc["clock-names"] == b"apb_pclk\0"
            if not with_initrd:
                gpu = nodes["/virtio_mmio@a000600"]
                assert gpu["compatible"] == b"virtio,mmio\0"
                assert struct.unpack(">4I", gpu["reg"]) == (0, 0x0a000600, 0, 512)
                assert struct.unpack(">3I", gpu["interrupts"]) == (0, 19, 4) # SPI 19, level high
                # Graphics profile also describes distinct keyboard/pointer
                # devices in the next 512-byte slots, with SPI20 and SPI21.
                for address, spi in ((0x0a000800, 20), (0x0a000a00, 21)):
                    node = nodes[f"/virtio_mmio@{address:x}"]
                    assert node["compatible"] == b"virtio,mmio\0"
                    assert struct.unpack(">4I", node["reg"]) == (0, address, 0, 512)
                    assert struct.unpack(">3I", node["interrupts"]) == (0, spi, 4)
            else:
                assert "/virtio_mmio@a000600" not in nodes
                assert "/virtio_mmio@a000800" not in nodes and "/virtio_mmio@a000a00" not in nodes
            results.append(f"boot contract: {ram_mib} MiB, offset {offset}, initrd {with_initrd}")

        mutations = [
            ("magic", 56, "<I", 0), ("legacy size", 16, "<Q", 0),
            ("short size", 16, "<Q", 64), ("size overflow", 16, "<Q", 2**64 - 1),
            ("unaligned entry", 8, "<Q", 1), ("offset overflow", 8, "<Q", 2**64 - 1),
            ("big endian", 24, "<Q", 11), ("16K pages", 24, "<Q", 12),
            ("unknown flags", 24, "<Q", 26), ("DTB overlap", 16, "<Q", 64 * 1024 * 1024),
            ("initrd overlap", 16, "<Q", 64 * 1024 * 1024 - DTB_RESERVATION),
        ]
        for name, at, encoding, value in mutations:
            image = bytearray(original)
            struct.pack_into(encoding, image, at, value)
            kernel.write_bytes(image)
            result = run(["--kernel", str(kernel), "--initrd", str(initrd), "--ram-mib", "64"])
            assert result.returncode == 1 and not result.stdout and result.stderr, (name, result)
            results.append("reject " + name)
        kernel.write_bytes(original[:63])
        result = run(["--kernel", str(kernel)])
        assert result.returncode == 1 and b"truncated" in result.stderr
        results.append("reject truncated header")
        kernel.write_bytes(original)
        for arguments in (
            ["--kernel", str(kernel), "--image", str(kernel)],
            ["--kernel", str(kernel), "--backend", "interp"],
            ["--image", str(kernel), "--initrd", str(initrd)],
            ["--image", str(kernel), "--append", "x"],
            ["--kernel", str(kernel), "--append", "x" * 2048],
        ):
            result = run(arguments)
            assert result.returncode == 2 and not result.stdout and result.stderr, result
        results.append("reject five conflicting/unsupported CLI combinations")
        initrd.write_bytes(b"")
        result = run(["--kernel", str(kernel), "--initrd", str(initrd)])
        assert result.returncode == 1 and b"empty Linux initrd" in result.stderr
        results.append("reject empty initrd")

    (ROOT / "build" / f"{args.binary.parent.name}-linux-boot.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"Linux boot contract: {len(results)} checks passed")


if __name__ == "__main__":
    main()
