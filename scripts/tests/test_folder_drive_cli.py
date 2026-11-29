#!/usr/bin/env python3
"""Synthetic PC acceptance: folder slave PIO/DMA, write rejection and other media."""
import argparse
from pathlib import Path
import struct
import subprocess
import tempfile

from test_pc_cli import bzimage


def fixture():
    code = bytearray(b'\xfa\xfc')  # CLI; CLD, deterministic polling and forward INS.
    buffer, prd, dma = 0x20000, 0x1000, 0xc000
    ata = 0x1f0

    def dx(port):
        code.extend(b'\x66\xba' + struct.pack('<H', port))  # MOV DX,port.

    def out(port, value, width=1):
        dx(port)
        code.extend(bytes((0xb0, value, 0xee)) if width == 1 else
                    b'\xb8' + struct.pack('<I', value) + b'\xef')

    def expect(port, mask, value):
        dx(port)
        code.extend(bytes((0xec, 0x24, mask, 0x3c, value, 0x74, 2, 0x0f, 0x0b)))

    def wait(port, mask, value):
        dx(port)
        code.extend(bytes((0xec, 0x24, mask, 0x3c, value, 0x75, 0xf9)))

    def store(address, value):
        code.extend(b'\xc7\x05' + struct.pack('<II', address, value))

    def memory(address, value, width=4):
        if width == 2:
            code.extend(b'\x0f\xb7\x05' + struct.pack('<I', address))  # MOVZX EAX,word [address].
        else:
            code.extend(b'\xa1' + struct.pack('<I', address))  # MOV EAX,moffs32.
        code.extend(b'\x3d' + struct.pack('<I', value) + b'\x74\x02\x0f\x0b')

    def select(lba, slave=True):
        out(ata + 6, 0xf0 if slave else 0xe0)  # LBA mode, primary slave/master.
        out(ata + 2, 1)
        for lane in range(3):
            out(ata + 3 + lane, (lba >> (lane * 8)) & 255)

    def pio(lba, slave=True):
        select(lba, slave)
        out(ata + 7, 0x20)  # ATA READ SECTORS.
        wait(ata + 7, 0x88, 8)  # BSY clear, DRQ set.
        dx(ata)
        code.extend(b'\xbf' + struct.pack('<I', buffer) + b'\xb9\x00\x01\x00\x00\xf3\x66\x6d')
        expect(ata + 7, 0x89, 0)  # REP INSW transferred one sector, no error.

    pio(0, slave=False)
    memory(buffer, 0x41414141)  # The ordinary primary-master disk is untouched.
    pio(0)
    memory(buffer + 510, 0xaa55, 2)
    memory(buffer + 454, 63)  # Independent partition-start expectation.
    # Device soft reset retains the snapshot and sibling media.
    out(0x3f6, 4)
    out(0x3f6, 0)
    pio(63)
    memory(buffer + 11, 512, 2)
    memory(buffer + 17, 512, 2)
    select(0)
    out(ata + 7, 0x30)  # WRITE SECTORS must ABRT before requesting any payload.
    expect(ata + 7, 0x89, 1)
    expect(ata + 1, 4, 4)  # ATA error ABRT.

    out(0xcf8, 0x80000804, 4)  # PCI 00:01.0 Command.
    out(0xcfc, 5, 4)  # Enable I/O decode and bus mastering.
    store(prd, buffer)
    store(prd + 4, (1 << 31) | 512)  # PRD.EOT, one 512-byte transfer.
    out(dma + 4, prd, 4)
    select(0)
    out(ata + 7, 0xc8)  # READ DMA.
    out(dma, 9)  # Start, device-to-memory direction.
    wait(dma + 2, 7, 4)  # IRQ set; ACTIVE and ERROR clear.
    out(dma, 8)
    memory(buffer + 510, 0xaa55, 2)
    select(0)
    out(ata + 7, 0xca)  # WRITE DMA also rejects a read-only backend.
    expect(ata + 7, 0x89, 1)
    pio(0)
    memory(buffer + 510, 0xaa55, 2)

    # Secondary-master ATAPI identity still exists alongside both hard disks.
    out(0x176, 0xa0)
    out(0x177, 0xa1)  # IDENTIFY PACKET DEVICE.
    wait(0x177, 0x88, 8)
    dx(0x170)
    code.extend(b'\xbf' + struct.pack('<I', buffer) + b'\xb9\x00\x01\x00\x00\xf3\x66\x6d')
    memory(buffer, 0x8580, 2)  # CD-ROM, removable, polled DRQ, 12-byte packets.
    dx(0x404)
    code.extend(b'\x66\xb8\x00\x34\x66\xef\x0f\x0b')  # ACPI S5; UD2 if not powered off.
    return bzimage(code)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--x86', required=True, type=Path)
    parser.add_argument('--x64', required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='folder-drive-cli-') as temporary:
        root = Path(temporary)
        folder = root / 'files'
        folder.mkdir()
        (folder / 'hello.txt').write_bytes(b'hello')
        kernel = root / 'synthetic.bz'
        kernel.write_bytes(fixture())
        disk = root / 'disk.raw'
        disk.write_bytes(b'A' * 512)
        for binary in (args.x86.resolve(), args.x64.resolve()):
            for backend in ('interp', 'jit'):
                for policy in ([], ['--disk-writable'], ['--disk-ephemeral']):
                    command = [str(binary), '--kernel', str(kernel), '--disk', str(disk),
                               '--cdrom-empty', '--folder-drive', str(folder), '--backend', backend,
                               '--timeout-ms', '10000', *policy]
                    result = subprocess.run(command, input=b'', capture_output=True, timeout=30)
                    assert result.returncode == 0, (command, result.stderr.decode())
                    assert result.stdout == b'' and b'snapshot ready' in result.stderr
                    assert disk.read_bytes() == b'A' * 512
                    assert (folder / 'hello.txt').read_bytes() == b'hello'
            for extra in (['--folder-drive', str(folder), '--folder-drive', str(folder)],
                          ['--folder-drive', ''], ['--folder-drive']):
                result = subprocess.run([str(binary), '--kernel', str(kernel), *extra],
                                        input=b'', capture_output=True, timeout=10)
                assert result.returncode != 0
    print('Both PC launchers: folder slave PIO/DMA, reset, read-only enforcement and disk/CD coexistence passed')


if __name__ == '__main__':
    main()
