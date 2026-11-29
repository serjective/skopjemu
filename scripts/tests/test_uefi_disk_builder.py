#!/usr/bin/env python3
import struct
import unittest
import zlib
import script_paths  # noqa: F401 -- puts the other scripts/ groups on sys.path
from build_uefi_disk import disk_image, unified_kernel


class DiskFixtureTests(unittest.TestCase):
    def test_primary_backup_gpt_and_fat_payload(self):
        payload = bytes(range(256)) * 5 + b'end of EFI fixture'
        image = disk_image(payload)
        sector_count = len(image) // 512
        self.assertEqual(image[450], 0xee)
        self.assertEqual(image[510:512], b'\x55\xaa')
        arrays = []
        for location, alternate in ((1, sector_count - 1), (sector_count - 1, 1)):
            header = bytearray(image[location * 512:(location + 1) * 512])
            self.assertEqual(header[:8], b'EFI PART')
            size, checksum = struct.unpack_from('<II', header, 12)
            struct.pack_into('<I', header, 16, 0)
            self.assertEqual(zlib.crc32(header[:size]), checksum)
            self.assertEqual(struct.unpack_from('<QQ', header, 24), (location, alternate))
            array, count, stride, crc = struct.unpack_from('<QIII', header, 72)
            entries = image[array * 512:array * 512 + count * stride]
            self.assertEqual(zlib.crc32(entries), crc)
            arrays.append(entries)
        self.assertEqual(*arrays)
        first, last = struct.unpack_from('<QQ', arrays[0], 32)
        volume = image[first * 512:(last + 1) * 512]
        sector, cluster_sectors, reserved, copies = struct.unpack_from('<HBHB', volume, 11)
        fat_sectors = struct.unpack_from('<I', volume, 36)[0]
        root = struct.unpack_from('<I', volume, 44)[0]
        self.assertEqual((sector, cluster_sectors, copies), (512, 1, 2))
        self.assertEqual(volume[:512], volume[6 * 512:7 * 512])
        fat = volume[reserved * sector:(reserved + fat_sectors) * sector]
        self.assertEqual(fat, volume[(reserved + fat_sectors) * sector:(reserved + 2 * fat_sectors) * sector])
        data_start = (reserved + copies * fat_sectors) * sector
        cluster_bytes = sector * cluster_sectors
        self.assertGreaterEqual((len(volume) - data_start) // cluster_bytes, 65525)

        def chain(cluster):
            data = bytearray()
            visited = set()
            while cluster < 0x0ffffff8:
                self.assertGreaterEqual(cluster, 2)
                self.assertNotIn(cluster, visited)
                visited.add(cluster)
                offset = data_start + (cluster - 2) * cluster_bytes
                data += volume[offset:offset + cluster_bytes]
                cluster = struct.unpack_from('<I', fat, cluster * 4)[0] & 0x0fffffff
            return data

        def child(cluster, name):
            directory = chain(cluster)
            for offset in range(0, len(directory), 32):
                entry = directory[offset:offset + 32]
                if entry[:11] == name:
                    high = struct.unpack_from('<H', entry, 20)[0]
                    low, size = struct.unpack_from('<HI', entry, 26)
                    return (high << 16) | low, size
            self.fail(f'FAT entry {name!r} not found')

        efi, _ = child(root, b'EFI        ')
        boot, _ = child(efi, b'BOOT       ')
        file, size = child(boot, b'BOOTAA64EFI')
        self.assertEqual(chain(file)[:size], payload)

    def test_uki_preserves_stub_and_adds_aligned_sections(self):
        # Minimal independent PE32+ fixture with reserved headers and one code
        # section. This is structure testing; real EDK II executes the real stub.
        stub = bytearray(8192)
        stub[:2] = b'MZ'
        struct.pack_into('<I', stub, 60, 64)
        stub[64:68] = b'PE\0\0'
        struct.pack_into('<HH', stub, 68, 0xaa64, 1)
        struct.pack_into('<H', stub, 84, 240)
        optional = 88
        struct.pack_into('<H', stub, optional, 0x20b)
        struct.pack_into('<II', stub, optional + 32, 4096, 512)
        struct.pack_into('<II', stub, optional + 56, 8192, 4096)
        struct.pack_into('<8sIIII', stub, 328, b'.text', 4096, 4096, 4096, 4096)
        stub[4096:] = b'X' * 4096
        uki = unified_kernel(bytes(stub), b'kernel', b'initrd', 'serial=yes')
        self.assertEqual(uki[4096:8192], stub[4096:8192])
        self.assertEqual(struct.unpack_from('<H', uki, 70)[0], 4)
        end = 8192
        for index, (expected_name, data) in enumerate(((b'.cmdline', b'serial=yes\0'), (b'.linux', b'kernel'), (b'.initrd', b'initrd')), 1):
            name, size, rva, raw_size, raw = struct.unpack_from('<8sIIII', uki, 328 + 40 * index)
            self.assertEqual(name.rstrip(b'\0'), expected_name)
            self.assertEqual(size, len(data))
            self.assertEqual(uki[raw:raw + size], data)
            self.assertGreaterEqual(rva, end)
            self.assertEqual(rva % 4096, 0)
            self.assertEqual(raw % 512, 0)
            self.assertEqual(raw_size % 512, 0)
            end = rva + size
        self.assertGreaterEqual(struct.unpack_from('<I', uki, optional + 56)[0], end)
        with self.assertRaises(ValueError):
            unified_kernel(b'bad stub', b'kernel', b'initrd')
        with self.assertRaises(ValueError):
            unified_kernel(bytes(stub), b'kernel', b'initrd', 'bad\0command')


if __name__ == '__main__':
    unittest.main()
