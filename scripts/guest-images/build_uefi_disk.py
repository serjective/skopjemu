#!/usr/bin/env python3
"""Build an offline, deterministic Arm64 UKI on a GPT/FAT32 EFI System Partition.

The supplied systemd stub and Linux files are guest fixtures, not emulator code.
No mounts, privileges, native cross-linker, or host filesystem utilities needed.
This image is unsigned; it tests PCI firmware boot, not Secure Boot acceptance.
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import uuid
import zlib

SECTOR = 512
PARTITION_START = 2048  # one MiB alignment, leaving room for primary GPT
ESP_SECTORS = 96 * 1024 * 1024 // SECTOR
DISK_SECTORS = ESP_SECTORS + 2 * PARTITION_START
GPT_ENTRIES = 128
GPT_ENTRY_BYTES = 128
GPT_ARRAY_SECTORS = GPT_ENTRIES * GPT_ENTRY_BYTES // SECTOR
FAT_RESERVED = 32  # includes boot sector, FSInfo, and their backup copies
FAT_COPIES = 2
FAT_END = 0x0FFFFFFF  # FAT32 end-of-chain; upper nibble is reserved
ROOT_CLUSTER, EFI_CLUSTER, BOOT_CLUSTER, FILE_CLUSTER = 2, 3, 4, 5
ESP_TYPE = uuid.UUID('c12a7328-f81f-11d2-ba4b-00a0c93ec93b')
DISK_GUID = uuid.UUID('4a1fe523-d8dc-4b1e-9991-4c46f00e6a64')
ESP_GUID = uuid.UUID('43cc422f-c3d3-41bc-8844-a51821ff0643')
CMDLINE = 'console=ttyAMA0 earlycon=pl011,0x09000000 rdinit=/init acpi=force skopjemu.disk_boot=1'


def aligned(value, alignment):
    return (value + alignment - 1) // alignment * alignment


def unified_kernel(stub, kernel, initrd, commandline=CMDLINE):
    if len(stub) < 64 or stub[:2] != b'MZ':
        raise ValueError('EFI stub is not a PE image')
    pe = struct.unpack_from('<I', stub, 60)[0]
    if pe + 24 > len(stub) or stub[pe:pe + 4] != b'PE\0\0':
        raise ValueError('invalid PE signature')
    machine, count = struct.unpack_from('<HH', stub, pe + 4)
    optional_size = struct.unpack_from('<H', stub, pe + 20)[0]
    optional = pe + 24
    if machine != 0xAA64 or optional_size < 240 or optional + optional_size > len(stub):
        raise ValueError('expected an AArch64 PE32+ EFI stub')
    if struct.unpack_from('<H', stub, optional)[0] != 0x20B:
        raise ValueError('expected PE32+ optional header')
    section_alignment, file_alignment = struct.unpack_from('<II', stub, optional + 32)
    image_size, headers_size = struct.unpack_from('<II', stub, optional + 56)
    if section_alignment != 4096 or file_alignment != 512:
        raise ValueError('fixture builder requires 4 KiB sections and 512-byte file alignment')
    # Certificate table is data-directory entry 4. Never silently invalidate an
    # input signature or claim that the resulting image is still authenticated.
    if any(struct.unpack_from('<II', stub, optional + 112 + 4 * 8)):
        raise ValueError('supply an unsigned EFI stub')
    if '\0' in commandline:
        raise ValueError('kernel command line contains NUL')
    sections = [(b'.cmdline', commandline.encode() + b'\0'), (b'.linux', kernel), (b'.initrd', initrd)]
    table = optional + optional_size
    if table + (count + len(sections)) * 40 > min(headers_size, len(stub)):
        raise ValueError('stub has insufficient reserved section-header space')
    first_raw = len(stub)
    existing_names = set()
    for index in range(count):
        name, size, address, raw_size, raw = struct.unpack_from('<8sIIII', stub, table + index * 40)
        existing_names.add(name.rstrip(b'\0'))
        if raw_size:
            first_raw = min(first_raw, raw)
        if raw + raw_size > len(stub) or address + size > image_size:
            raise ValueError('stub section outside image')
    if table + (count + len(sections)) * 40 > first_raw or existing_names.intersection(name for name, _ in sections):
        raise ValueError('stub section layout overlaps UKI additions')
    result = bytearray(stub)
    initialized = struct.unpack_from('<I', stub, optional + 8)[0]
    address = aligned(image_size, section_alignment)
    for index, (name, data) in enumerate(sections, count):
        raw = aligned(len(result), file_alignment)
        raw_size = aligned(len(data), file_alignment)
        result.extend(bytes(raw - len(result)) + data + bytes(raw_size - len(data)))
        # IMAGE_SCN_CNT_INITIALIZED_DATA | IMAGE_SCN_MEM_READ. These are payload,
        # not executable stub code; the stub invokes the embedded EFI kernel.
        struct.pack_into('<8sIIIIIIHHI', result, table + index * 40,
                         name, len(data), address, raw_size, raw, 0, 0, 0, 0, 0x40000040)
        address = aligned(address + len(data), section_alignment)
        initialized += raw_size
    struct.pack_into('<H', result, pe + 6, count + len(sections))
    struct.pack_into('<I', result, optional + 8, initialized)
    struct.pack_into('<I', result, optional + 56, address)  # SizeOfImage
    struct.pack_into('<I', result, optional + 64, 0)  # optional PE checksum
    return bytes(result)


def directory_entry(name, cluster, *, directory=False, size=0):
    if len(name) != 11:
        raise ValueError('fixture names must use the FAT 8.3 on-disk encoding')
    entry = bytearray(32)
    entry[:11] = name
    entry[11] = 0x10 if directory else 0x20  # directory / archive attributes
    struct.pack_into('<H', entry, 20, cluster >> 16)
    struct.pack_into('<H', entry, 26, cluster & 0xFFFF)
    # DOS dates: 1980-01-01; fixed timestamps make generated bytes reproducible.
    for offset in (16, 18, 24):
        struct.pack_into('<H', entry, offset, 33)
    struct.pack_into('<I', entry, 28, size)
    return entry


def fat_partition(efi):
    # One sector per cluster. Solve FAT capacity >= data_clusters + 2 reserved
    # entries, accounting for both FAT copies; each sector holds 128 u32 entries.
    fat_sectors = (ESP_SECTORS - FAT_RESERVED + 2 + 129) // 130
    data_start = FAT_RESERVED + FAT_COPIES * fat_sectors
    clusters = ESP_SECTORS - data_start
    file_clusters = aligned(len(efi), SECTOR) // SECTOR
    if clusters < 65525 or file_clusters + 3 > clusters:
        raise ValueError('image does not fit the FAT32 fixture volume')
    result = bytearray(ESP_SECTORS * SECTOR)
    result[:11] = b'\xeb\x58\x90SKOPJEMU'
    # BPB: bytes/sector, sectors/cluster, reserved, FATs, root entries, small
    # total, media, FAT16 size, geometry, hidden sectors, 32-bit sector count.
    struct.pack_into('<HBHBHHBHHHII', result, 11, SECTOR, 1, FAT_RESERVED, FAT_COPIES,
                     0, 0, 0xF8, 0, 63, 255, PARTITION_START, ESP_SECTORS)
    struct.pack_into('<IHHIHH', result, 36, fat_sectors, 0, 0, ROOT_CLUSTER, 1, 6)
    struct.pack_into('<BBB I 11s 8s', result, 64, 0x80, 0, 0x29, 0x534B4F50, b'SKOPJEMU   ', b'FAT32   ')
    result[510:512] = b'\x55\xaa'
    info = bytearray(SECTOR)
    struct.pack_into('<I', info, 0, 0x41615252)  # FSInfo lead signature
    struct.pack_into('<IIII', info, 484, 0x61417272, clusters - file_clusters - 3,
                     FILE_CLUSTER + file_clusters, 0)
    struct.pack_into('<I', info, 508, 0xAA550000)
    result[SECTOR:2 * SECTOR] = info
    result[6 * SECTOR:7 * SECTOR] = result[:SECTOR]
    result[7 * SECTOR:8 * SECTOR] = info
    fat = bytearray(fat_sectors * SECTOR)
    struct.pack_into('<II', fat, 0, 0x0FFFFFF8, FAT_END)  # media + reserved cluster
    for cluster in (ROOT_CLUSTER, EFI_CLUSTER, BOOT_CLUSTER):
        struct.pack_into('<I', fat, cluster * 4, FAT_END)
    for cluster in range(FILE_CLUSTER, FILE_CLUSTER + file_clusters):
        following = cluster + 1 if cluster + 1 < FILE_CLUSTER + file_clusters else FAT_END
        struct.pack_into('<I', fat, cluster * 4, following)
    for copy in range(FAT_COPIES):
        offset = (FAT_RESERVED + copy * fat_sectors) * SECTOR
        result[offset:offset + len(fat)] = fat

    def write_cluster(cluster, data):
        offset = (data_start + cluster - 2) * SECTOR
        result[offset:offset + len(data)] = data

    write_cluster(ROOT_CLUSTER, directory_entry(b'EFI        ', EFI_CLUSTER, directory=True))
    dots = lambda here, parent: directory_entry(b'.          ', here, directory=True) + directory_entry(b'..         ', parent, directory=True)
    write_cluster(EFI_CLUSTER, dots(EFI_CLUSTER, 0) + directory_entry(b'BOOT       ', BOOT_CLUSTER, directory=True))
    write_cluster(BOOT_CLUSTER, dots(BOOT_CLUSTER, EFI_CLUSTER) + directory_entry(b'BOOTAA64EFI', FILE_CLUSTER, size=len(efi)))
    write_cluster(FILE_CLUSTER, efi)
    return result


def disk_image(efi):
    entries = bytearray(GPT_ENTRIES * GPT_ENTRY_BYTES)
    partition_end = PARTITION_START + ESP_SECTORS - 1
    struct.pack_into('<16s16sQQQ72s', entries, 0, ESP_TYPE.bytes_le, ESP_GUID.bytes_le,
                     PARTITION_START, partition_end, 0, 'Skopjemu ESP'.encode('utf-16le'))
    last = DISK_SECTORS - 1

    def header(current, alternate, array):
        data = bytearray(SECTOR)
        # UEFI GPT revision 1.0, 92-byte header, CRC initially zero; usable LBAs
        # exclude the primary/backup tables. Each copy has its own header CRC.
        struct.pack_into('<8sIIIIQQQQ16sQIII', data, 0, b'EFI PART', 0x10000, 92, 0, 0,
                         current, alternate, 2 + GPT_ARRAY_SECTORS, last - GPT_ARRAY_SECTORS - 1,
                         DISK_GUID.bytes_le, array, GPT_ENTRIES, GPT_ENTRY_BYTES, zlib.crc32(entries))
        struct.pack_into('<I', data, 16, zlib.crc32(data[:92]))
        return data

    result = bytearray(DISK_SECTORS * SECTOR)
    # Protective MBR: one type-EE partition covering the GPT disk after LBA0.
    struct.pack_into('<B3sB3sII', result, 446, 0, b'\0\x02\0', 0xEE, b'\xff\xff\xff', 1, last)
    result[510:512] = b'\x55\xaa'
    result[SECTOR:2 * SECTOR] = header(1, last, 2)
    result[2 * SECTOR:(2 + GPT_ARRAY_SECTORS) * SECTOR] = entries
    result[(last - GPT_ARRAY_SECTORS) * SECTOR:last * SECTOR] = entries
    result[last * SECTOR:] = header(last, 1, last - GPT_ARRAY_SECTORS)
    result[PARTITION_START * SECTOR:(partition_end + 1) * SECTOR] = fat_partition(efi)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('stub', 'kernel', 'initrd', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    parser.add_argument('--append', default=CMDLINE)
    args = parser.parse_args()
    inputs = {name: getattr(args, name).read_bytes() for name in ('stub', 'kernel', 'initrd')}
    uki = unified_kernel(**inputs, commandline=args.append)
    image = disk_image(uki)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation protects user-supplied disks from accidental overwrite.
    with args.output.open('xb') as output:
        output.write(image)
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()}
    hashes.update(uki=hashlib.sha256(uki).hexdigest(), disk=hashlib.sha256(image).hexdigest())
    args.output.with_suffix('.json').write_text(json.dumps({'sha256': hashes, 'cmdline': args.append}, indent=2) + '\n')
    print(f'Built {args.output}: {len(image)} bytes, EFI/BOOT/BOOTAA64.EFI')


if __name__ == '__main__':
    main()
