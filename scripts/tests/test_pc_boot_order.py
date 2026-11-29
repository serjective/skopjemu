#!/usr/bin/env python3
"""PC boot preference checks; --bios adds real SeaBIOS El Torito/HDD boots."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile

from test_pc_cli import bzimage

ROM_BYTES = 64 * 1024
RESET_OFFSET = 0xfff0  # RESET enters the last 16 bytes of the system ROM.
ISO_SECTOR_BYTES = 2048
DISK_SECTOR_BYTES = 512
ISO_BLOCKS = 32
CATALOG_LBA = 19  # After PVD, boot record and descriptor terminator at 16..18.
BOOT_IMAGE_LBA = 20
CMOS_BOOT_ORDER = 0x3d
DIAGNOSTIC_PORT = 0x402
SYNTHETIC_TIMEOUT_MS = 250
FIRMWARE_TIMEOUT_MS = 10000
HOST_GRACE_SECONDS = 5


def rom(code):
    result = bytearray(ROM_BYTES)
    result[:len(code)] = code
    result[RESET_OFFSET:RESET_OFFSET+5] = b'\xea\x00\x00\x00\xf0'  # JMP FAR F000:0.
    return result


def cmos_probe():
    # CLI; MOV AL,3Dh; OUT 70h,AL; IN AL,71h; MOV DX,402h; OUT DX,AL;
    # HLT; JMP back. Report the raw firmware byte, then wait for host timeout.
    return rom(bytes((0xfa, 0xb0, CMOS_BOOT_ORDER, 0xe6, 0x70, 0xe4, 0x71,
                      0xba, 2, 4, 0xee, 0xf4, 0xeb, 0xfd)))


def boot_sector(marker):
    # Both MBR and no-emulation El Torito entry run this real-mode code.
    # It uses no inherited segments or stack, and performs no disk writes.
    code = bytearray(b'\xfa\xba' + struct.pack('<H', DIAGNOSTIC_PORT))  # CLI; MOV DX,402h.
    for byte in marker:
        code.extend(bytes((0xb0, byte, 0xee)))  # MOV AL,imm8; OUT DX,AL.
    code.extend(b'\xf4\xeb\xfd')  # HLT; JMP back, with interrupts disabled.
    assert len(code) <= DISK_SECTOR_BYTES - 2
    code.extend(bytes(DISK_SECTOR_BYTES - 2 - len(code)))
    code.extend(b'\x55\xaa')  # BIOS MBR signature; ignored for no-emulation CD boot.
    return code


def optical_fixture(bootable):
    image = bytearray(ISO_BLOCKS * ISO_SECTOR_BYTES)
    primary = 16 * ISO_SECTOR_BYTES
    image[primary:primary+7] = b'\x01CD001\x01'
    # ISO 9660 PVD: volume identifier at 40, volume-space size at 80/84,
    # and logical-block size at 128/130. Numeric fields use both byte orders.
    image[primary+40:primary+72] = b'SKOPJEMU BOOT ORDER TEST'.ljust(32, b' ')
    struct.pack_into('<I', image, primary+80, ISO_BLOCKS)
    struct.pack_into('>I', image, primary+84, ISO_BLOCKS)
    struct.pack_into('<H', image, primary+128, ISO_SECTOR_BYTES)
    struct.pack_into('>H', image, primary+130, ISO_SECTOR_BYTES)
    boot_record = 17 * ISO_SECTOR_BYTES
    image[boot_record:boot_record+7] = b'\x00CD001\x01'
    image[boot_record+7:boot_record+39] = b'EL TORITO SPECIFICATION'.ljust(32, b'\0')
    # El Torito boot record byte 71 contains the little-endian catalog LBA.
    struct.pack_into('<I', image, boot_record+71, CATALOG_LBA)
    terminator = 18 * ISO_SECTOR_BYTES
    image[terminator:terminator+7] = b'\xffCD001\x01'
    # El Torito validation entry: header 1, platform 0 (x86), checksum at
    # byte 28 over sixteen little-endian words, and key bytes 55/AA at 30.
    # The 32-byte initial entry follows the 32-byte validation entry.
    catalog = CATALOG_LBA * ISO_SECTOR_BYTES
    image[catalog] = 1
    image[catalog+30:catalog+32] = b'\x55\xaa'
    checksum = (-sum(struct.unpack_from('<16H', image, catalog))) & 0xffff
    struct.pack_into('<H', image, catalog+28, checksum)
    entry = catalog+32
    image[entry] = 0x88 if bootable else 0  # 88h: bootable; 00h: not bootable.
    image[entry+1] = 0  # No emulation; no synthetic floppy/ATA geometry.
    # Load segment 0 means 07C0h. The sector count at byte 6 is in 512-byte
    # virtual sectors; the image LBA at byte 8 uses 2048-byte optical sectors.
    struct.pack_into('<H', image, entry+6, 1)
    struct.pack_into('<I', image, entry+8, BOOT_IMAGE_LBA)
    start = BOOT_IMAGE_LBA * ISO_SECTOR_BYTES
    image[start:start+DISK_SECTOR_BYTES] = boot_sector(b'CD-BOOT-OK\n')
    return image


def run(binary, *options, timeout_ms=SYNTHETIC_TIMEOUT_MS):
    return subprocess.run([str(binary), *map(str, options), '--timeout-ms', str(timeout_ms)],
                          input=b'', capture_output=True, timeout=timeout_ms/1000+HOST_GRACE_SECONDS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--bios', type=Path, help='Optional real SeaBIOS ROM, kept read-only')
    args = parser.parse_args()
    binary = args.binary.resolve()
    with tempfile.TemporaryDirectory(prefix='skopjemu-boot-order-') as temporary:
        root = Path(temporary)
        probe = root/'probe.rom'
        probe.write_bytes(cmos_probe())
        cdrom = root/'boot.iso'
        original_cd = optical_fixture(True)
        cdrom.write_bytes(original_cd)
        for backend in ('interp', 'jit'):
            for preference, expected in (((), 2), (('--boot', 'disk'), 2), (('--boot', 'cdrom'), 0x23)):
                result = run(binary, '--bios', probe, '--cdrom', cdrom, '--ram-mib', 16,
                             '--backend', backend, *preference)
                assert result.returncode == 124 and result.stdout == b'', result
                assert result.stderr.startswith(bytes((expected,))+b'PC execution timed out\n'), result
        for options, message in (
            (('--bios', probe, '--boot', 'floppy'), b'boot device must be disk or cdrom'),
            (('--bios', probe, '--boot', 'cdrom'), b'--boot cdrom requires --cdrom'),
            (('--kernel', root/'unused', '--boot', 'disk'), b'--boot requires BIOS boot'),
            (('--kernel', root/'unused', '--cdrom', cdrom, '--boot', 'cdrom'), b'--boot requires BIOS boot'),
        ):
            result = run(binary, *options)
            assert result.returncode == 2 and message in result.stderr, result
        kernel = root/'halt.bzImage'
        kernel.write_bytes(bzimage(b'\xfa\xf4'))  # Attaching CD data remains legal for direct boot.
        result = run(binary, '--kernel', kernel, '--cdrom', cdrom, '--ram-mib', 16)
        assert result.returncode == 124, result
        print('PC CMOS boot preference, default, CLI validation and data-CD checks passed', flush=True)
        if args.bios:
            disk = root/'disk.raw'
            original_disk = boot_sector(b'HDD-BOOT-OK\n') + bytes(2*1024*1024 - DISK_SECTOR_BYTES)
            disk.write_bytes(original_disk)
            nonbootable = root/'nonbootable.iso'
            nonbootable.write_bytes(optical_fixture(False))
            for backend in ('interp', 'jit'):
                for preference, optical, expected in (
                    ('disk', cdrom, b'HDD-BOOT-OK\n'),
                    ('cdrom', cdrom, b'CD-BOOT-OK\n'),
                    ('cdrom', nonbootable, b'HDD-BOOT-OK\n'),
                ):
                    result = run(binary, '--bios', args.bios.resolve(), '--disk', disk, '--cdrom', optical,
                                 '--boot', preference, '--ram-mib', 64, '--backend', backend,
                                 timeout_ms=FIRMWARE_TIMEOUT_MS)
                    assert result.returncode == 124 and expected in result.stderr, (backend, preference, result)
                    unwanted = b'CD-BOOT-OK\n' if expected.startswith(b'HDD') else b'HDD-BOOT-OK\n'
                    assert unwanted not in result.stderr, (backend, preference, result.stderr)
                    assert result.stdout == b'', result.stdout
                    print(f'SeaBIOS {backend}: {preference}, {optical.name}: {expected.decode().strip()}', flush=True)
            assert disk.read_bytes() == original_disk
        assert cdrom.read_bytes() == original_cd


if __name__ == '__main__':
    main()
