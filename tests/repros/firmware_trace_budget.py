#!/usr/bin/env python3
"""Generate the firmware trace storage borrow-checking reproduction.

The existing probe's control flow matters: the same arrays in a small loop
compile. This adds only history storage and one indexed write to that probe;
no firmware or media is required to reproduce the compilation failure.
Use --heap to generate the local workaround with identical history capacity.
"""
import argparse
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--heap", action="store_true")
    args = parser.parse_args()
    probe = Path(__file__).resolve().parents[1] / "powerpc_firmware_probe.yugo"
    source = probe.read_text()
    # Eight independently indexed 4096-entry columns retain the PC, emulated
    # PC, link, stack and four argument registers in the diagnostic trace.
    fields = ("pcs", "guest_pcs", "links", "stacks", "third", "fourth", "fifth", "sixth")
    storage = "core.Buffer<u32>" if args.heap else "[u32; 4096] = [0; 4096]"
    declaration = "struct Trace {\n" + "".join(
        f"    var {field}: {storage}\n" for field in fields
    ) + "}\n\n"
    initializer = "Trace()"
    if args.heap:
        initializer = "Trace(" + ", ".join(
            f"{field}: core.buffer_repeating<u32>(0, count: 4096)" for field in fields
        ) + ")"
    function = "func run(_ image:"
    loop = "    while machine.instruction_attempts() < maximum_instructions {"
    assert source.count(function) == 1 and source.count(loop) == 1
    source = source.replace(function, declaration + function)
    source = source.replace(loop, f"    var trace = {initializer}\n" + loop +
        "\n        trace.pcs[Int(machine.instruction_attempts() % 4096)] = machine.cpu.pc")
    args.output.write_text(source)


if __name__ == "__main__":
    main()
