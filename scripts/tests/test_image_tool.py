#!/usr/bin/env python3
"""skopjemu-img checks that need no QEMU: command line, info, create, measure, map, compare, convert and dd.

QCOW2 headers are encoded here from QEMU's QCOW2 specification, independently
of the Yugolang decoder. Human sizes are predicted with QEMU's size_to_str()
expression evaluated by Python's correctly rounded "%0.3g" formatting.
"""
import argparse
import fcntl
import json
import math
import os
import re
from pathlib import Path
import struct
import subprocess
import tempfile

MIB = 1024 * 1024
SECTOR_BYTES = 512  # Protocol lengths are expressed in whole 512-byte sectors.
QCOW_MAGIC = 0x514649FB  # "QFI\xfb"
QCOW_V3_HEADER_BYTES = 104  # through header_length; compression_type follows
QCOW_V3_HEADER_WITH_COMPRESSION = 112  # 104 + compression_type byte, padded to 8
EXT_BACKING_FORMAT = 0xE2792ACA
EXT_BITMAPS = 0x23852875
INCOMPATIBLE_DIRTY = 1 << 0
INCOMPATIBLE_CORRUPT = 1 << 1
INCOMPATIBLE_DATA_FILE = 1 << 2
INCOMPATIBLE_COMPRESSION = 1 << 3
INCOMPATIBLE_EXTENDED_L2 = 1 << 4
COMPATIBLE_LAZY_REFCOUNTS = 1 << 0
CHAIN_LIMIT = 16  # Skopjemu runtime chain bound, including the leaf
TIMEOUT_SECONDS = 30


def size_to_str(value):
    _, exponent = math.frexp(float(value) / (1000.0 / 1024.0))
    unit = (exponent - 1) // 10 if exponent >= 1 else 0
    return "%0.3g %sB" % (float(value) / (1 << (unit * 10)), ["", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei"][unit])


def round_sector(value):
    return (value + SECTOR_BYTES - 1) // SECTOR_BYTES * SECTOR_BYTES


def allocated(path):
    return os.stat(path).st_blocks * 512  # Darwin st_blocks unit (S_BLKSIZE)


def run(binary, *arguments, expect=0, cwd=None):
    result = subprocess.run([str(binary), *map(os.fsencode, arguments)], capture_output=True, timeout=TIMEOUT_SECONDS,
                            cwd=cwd)
    assert result.returncode == expect, (arguments, result.returncode, result.stdout, result.stderr)
    return result


def qcow2(path, *, version=3, cluster_bits=16, size=MIB, incompatible=0, compatible=0, refcount_order=4,
          compression=None, backing=None, backing_format=None, crypt=0, snapshots=0, extra_extensions=b""):
    """Write a header-only QCOW2 image: info never reads the L1/refcount tables."""
    cluster = 1 << cluster_bits
    if version == 3:
        header_length = QCOW_V3_HEADER_WITH_COMPRESSION if compression is not None else QCOW_V3_HEADER_BYTES
    else:
        header_length = 72
    extensions = bytearray(extra_extensions)
    if backing_format is not None:
        name = backing_format.encode()
        extensions += struct.pack(">II", EXT_BACKING_FORMAT, len(name)) + name + bytes(-len(name) % 8)
    extensions += struct.pack(">II", 0, 0)
    backing_name = os.fsencode(backing) if backing is not None else b""
    backing_offset = header_length + len(extensions) if backing is not None else 0
    guest_clusters = max(1, (size + cluster - 1) // cluster)
    l1_entries = max(1, (guest_clusters + cluster // 8 - 1) // (cluster // 8))
    header = struct.pack(">IIQIIQIIQQIIQ", QCOW_MAGIC, version, backing_offset, len(backing_name), cluster_bits, size,
                         crypt, l1_entries, 3 * cluster, cluster, 1, snapshots, 0)
    if version == 3:
        header += struct.pack(">QQQII", incompatible, compatible, 0, refcount_order, header_length)
        if compression is not None:
            header += bytes([compression]) + bytes(7)
    image = bytearray(header) + extensions + backing_name
    assert len(image) <= cluster
    image += bytes(4 * cluster - len(image))
    Path(path).write_bytes(image)


def info_json(binary, path, *extra):
    return json.loads(run(binary, "info", "--output=json", *extra, str(path)).stdout)


def check_usage(binary, root):
    image = root / "usage.raw"
    image.write_bytes(bytes(MIB))
    hint = b"Try 'skopjemu-img --help' for more information\n"
    cases = [
        ((), 1, b"skopjemu-img: Not enough arguments\n" + hint),
        (("bogus",), 1, b"skopjemu-img: Command not found: bogus\n" + hint),
        (("info",), 1, b"skopjemu-img: Expecting one image file name\n" + hint),
        (("info", "a", "b"), 1, b"skopjemu-img: Expecting one image file name\n" + hint),
        (("info", "-z", str(image)), 1, b"skopjemu-img: unrecognized option '-z'\n" + hint),
        (("info", "--o", "json", str(image)), 1, b"skopjemu-img: unrecognized option '--o'\n" + hint),
        (("info", "-f"), 1, b"skopjemu-img: missing argument for option '-f'\n" + hint),
        (("info", "--output=xml", str(image)), 1, b"skopjemu-img: --output must be used with human or json as argument.\n"),
        (("info", "-f", "nonsense", "x.img"), 1, b"skopjemu-img: Could not open 'x.img': Unknown driver 'nonsense'\n"),
        (("info", "-f", "vmdk", "x.img"), 1,
         b"skopjemu-img: unsupported: image format 'vmdk' (skopjemu-img supports raw, qcow2 and vhdx)\n"),
        (("info", "-U", str(image)), 1, None),
        (("info", "--image-opts", str(image)), 1, None),
        (("info", "--object", "secret,id=s", str(image)), 1, None),
        (("-T", "x", "info", str(image)), 1, None),
        (("snapshot", "-l", str(image)), 1, None),
    ]
    for arguments, status, stderr in cases:
        result = run(binary, *arguments, expect=status)
        assert result.stdout == b"", (arguments, result.stdout)
        if stderr is None:
            assert result.stderr.startswith(b"skopjemu-img: unsupported: "), (arguments, result.stderr)
        else:
            assert result.stderr == stderr, (arguments, result.stderr)
    for arguments in (("-h",), ("--help",), ("info", "-h"), ("info", "--he")):
        result = run(binary, *arguments)
        assert result.stdout.startswith(b"usage: skopjemu-img"), arguments
    assert run(binary, "-V").stdout.startswith(b"skopjemu-img: ")
    # Options and the image name may interleave; a repeated -f's last value wins.
    result = run(binary, "info", str(image), "-f", "qcow2", "--output", "json", "-fraw")
    assert json.loads(result.stdout)["format"] == "raw"
    result = run(binary, "info", "--out=json", "--", str(image))
    assert json.loads(result.stdout)["virtual-size"] == MIB


def check_raw(binary, root):
    for size in (0, 1, 511, 512, 1000, 1023488, 1024000, 197120, 3 * MIB + 7, 1 << 40):
        path = root / f"raw-{size}.img"
        with open(path, "wb") as handle:
            handle.truncate(size)
        reported = info_json(binary, path)
        length = round_sector(size)
        assert reported["format"] == "raw" and reported["virtual-size"] == length, (size, reported)
        assert reported["actual-size"] == allocated(path)
        child = reported["children"][0]
        assert child["name"] == "file" and child["info"]["virtual-size"] == length
        human = run(binary, "info", str(path)).stdout.decode()
        assert f"virtual size: {size_to_str(length)} ({length} bytes)\n" in human, human
        assert f"disk size: {size_to_str(allocated(path))}\n" in human, human
        assert "Child node '/file':\n    filename: " in human
        # Explicit raw never probes guest bytes, even when they look like QCOW2.
    disguised = root / "disguised.raw"
    qcow2(disguised)
    assert info_json(binary, disguised, "-f", "raw")["format"] == "raw"
    # Non-ASCII names are copied unchanged into human output and JSON. (APFS
    # itself rejects names that are not valid UTF-8.)
    named = root / "Ohrid-\u010dar\u0161ija.raw"
    named.write_bytes(bytes(SECTOR_BYTES))
    assert b"image: " + os.fsencode(named) + b"\n" in run(binary, "info", str(named)).stdout
    assert info_json(binary, named)["filename"] == str(named)


def check_qcow2_fields(binary, root):
    path = root / "v2.qcow2"
    qcow2(path, version=2, cluster_bits=12, size=100 * MIB)
    reported = info_json(binary, path)
    assert reported["cluster-size"] == 4096 and reported["virtual-size"] == 100 * MIB
    assert reported["format-specific"] == {"type": "qcow2", "data": {
        "compat": "0.10", "compression-type": "zlib", "refcount-bits": 16}}, reported
    assert reported["dirty-flag"] is False
    human = run(binary, "info", str(path)).stdout.decode()
    assert "lazy refcounts" not in human and "    compat: 0.10\n" in human

    path = root / "flags.qcow2"
    qcow2(path, cluster_bits=21, size=5 * MIB, incompatible=INCOMPATIBLE_DIRTY | INCOMPATIBLE_CORRUPT |
          INCOMPATIBLE_COMPRESSION | INCOMPATIBLE_EXTENDED_L2, compatible=COMPATIBLE_LAZY_REFCOUNTS,
          refcount_order=5, compression=1)
    reported = info_json(binary, path)
    assert reported["cluster-size"] == 2 * MIB and reported["dirty-flag"] is True
    assert reported["format-specific"]["data"] == {
        "compat": "1.1", "compression-type": "zstd", "lazy-refcounts": True, "refcount-bits": 32,
        "corrupt": True, "extended-l2": True}, reported
    human = run(binary, "info", str(path)).stdout.decode()
    assert "cluster_size: 2097152\ncleanly shut down: no\n" in human, human


def check_qcow2_rejections(binary, root):
    cases = [
        ({"crypt": 1}, "QCOW2 encryption is not supported"),
        ({"snapshots": 1}, "QCOW2 internal snapshots are not supported"),
        ({"incompatible": INCOMPATIBLE_DATA_FILE}, "QCOW2 external data files are not supported"),
        ({"incompatible": 1 << 5}, "QCOW2 has unknown incompatible features"),
        ({"compression": 2, "incompatible": INCOMPATIBLE_COMPRESSION}, "unsupported QCOW2 compression type"),
        ({"extra_extensions": struct.pack(">II", EXT_BITMAPS, 8) + bytes(8)},
         "QCOW2 bitmap, encryption or external-data extensions are not supported"),
        ({"version": 1}, "only QCOW2 versions 2 and 3 are supported; legacy QCOW is unsupported"),
        ({"cluster_bits": 8}, "QCOW2 cluster size must be 512 bytes through 2 MiB"),
    ]
    for index, (fields, reason) in enumerate(cases):
        path = root / f"reject-{index}.qcow2"
        qcow2(path, **fields)
        result = run(binary, "info", str(path), expect=1)
        assert result.stderr == f"skopjemu-img: Could not open '{path}': {reason}\n".encode(), result.stderr
    # An explicit container format must match the file's signature.
    raw = root / "plain.raw"
    raw.write_bytes(bytes(MIB))
    result = run(binary, "info", "-f", "qcow2", str(raw), expect=1)
    assert b"disk header does not match the requested format" in result.stderr


def check_backing(binary, root):
    directory = root / "chain"
    directory.mkdir()
    base = directory / "base.raw"
    base.write_bytes(bytes(2 * MIB))
    child = directory / "child.qcow2"
    qcow2(child, size=2 * MIB, backing="base.raw", backing_format="raw")
    reported = info_json(binary, child)
    assert reported["backing-filename"] == "base.raw" and reported["backing-filename-format"] == "raw"
    assert reported["full-backing-filename"] == str(directory / "base.raw")
    human = run(binary, "info", str(child)).stdout.decode()
    assert f"backing file: base.raw (actual path: {directory / 'base.raw'})\nbacking file format: raw\n" in human

    chain = info_json(binary, child, "--backing-chain")
    assert [entry["filename"] for entry in chain] == [str(child), str(base)]
    assert [entry["format"] for entry in chain] == ["qcow2", "raw"]
    human = run(binary, "info", "--backing-chain", str(child)).stdout.decode()
    assert human.count("image: ") == 2 and "\n\nimage: " + str(base) + "\n" in human

    # Absolute names resolve to themselves, so no "actual path" is shown.
    absolute = directory / "absolute.qcow2"
    qcow2(absolute, size=2 * MIB, backing=str(base), backing_format="raw")
    human = run(binary, "info", str(absolute)).stdout.decode()
    assert f"backing file: {base}\n" in human

    # A legacy image without a backing-format extension shows no format line,
    # and the chain reports the parent as raw, as the runtime opens it, even
    # though the parent's bytes carry a QCOW2 signature.
    middle = directory / "middle.qcow2"
    qcow2(middle, size=2 * MIB)
    legacy = directory / "legacy.qcow2"
    qcow2(legacy, size=2 * MIB, backing="middle.qcow2")
    reported = info_json(binary, legacy)
    assert "backing-filename-format" not in reported and reported["backing-filename"] == "middle.qcow2"
    chain = info_json(binary, legacy, "--backing-chain")
    assert [entry["format"] for entry in chain] == ["qcow2", "raw"], chain

    # A missing parent only matters when the chain is requested.
    orphan = directory / "orphan.qcow2"
    qcow2(orphan, size=2 * MIB, backing="missing.raw", backing_format="raw")
    assert info_json(binary, orphan)["backing-filename"] == "missing.raw"
    result = run(binary, "info", "--backing-chain", str(orphan), expect=1)
    assert result.stderr.startswith(f"skopjemu-img: Could not open '{directory / 'missing.raw'}': ".encode())

    # Cycles are detected by file identity, including through a hard link.
    first = directory / "cycle-a.qcow2"
    second = directory / "cycle-b.qcow2"
    qcow2(first, backing="cycle-b.qcow2", backing_format="qcow2")
    qcow2(second, backing="cycle-link.qcow2", backing_format="qcow2")
    os.link(first, directory / "cycle-link.qcow2")
    result = run(binary, "info", "--backing-chain", str(first), expect=1)
    assert b"backing chain contains a file identity cycle" in result.stderr, result.stderr

    # The runtime's 16-image limit applies to the reported chain as well.
    previous = "link-0.raw"
    (directory / previous).write_bytes(bytes(MIB))
    for index in range(1, CHAIN_LIMIT + 1):
        name = f"link-{index}.qcow2"
        qcow2(directory / name, backing=previous, backing_format="raw" if index == 1 else "qcow2")
        previous = name
    assert len(info_json(binary, directory / f"link-{CHAIN_LIMIT - 1}.qcow2", "--backing-chain")) == CHAIN_LIMIT
    result = run(binary, "info", "--backing-chain", str(directory / f"link-{CHAIN_LIMIT}.qcow2"), expect=1)
    assert b"exceeds the runtime limit of 16 images" in result.stderr, result.stderr


def check_locking_and_files(binary, root):
    image = root / "locked.raw"
    image.write_bytes(bytes(MIB))
    with open(image, "rb+") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = run(binary, "info", str(image), expect=1)
        assert b"disk image is in use (conflicting file lock)" in result.stderr, result.stderr
        fcntl.flock(holder, fcntl.LOCK_UN)
    # A reader's shared lock does not block another reader.
    with open(image, "rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)
        run(binary, "info", str(image))
    result = run(binary, "info", str(root), expect=1)
    assert result.stderr.startswith(f"skopjemu-img: Could not open '{root}': ".encode())
    result = run(binary, "info", str(root / "absent.raw"), expect=1)
    assert result.stderr.startswith(f"skopjemu-img: Could not open '{root / 'absent.raw'}': ".encode())


def crc32c(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return crc ^ 0xFFFFFFFF


def qcow2_guest_bytes(path):
    data = Path(path).read_bytes()
    bits, size = struct.unpack(">IQ", data[20:32])
    l1_entries, l1_offset = struct.unpack(">IQ", data[36:48])
    cluster = 1 << bits
    guest = bytearray(size)
    for index in range(l1_entries):
        l2 = struct.unpack(">Q", data[l1_offset + index * 8:l1_offset + index * 8 + 8])[0] & 0x00FFFFFFFFFFFE00
        if not l2:
            continue
        for slot in range(cluster // 8):
            entry = struct.unpack(">Q", data[l2 + slot * 8:l2 + slot * 8 + 8])[0]
            assert not entry & (1 << 62), "new images hold no compressed clusters"
            host = entry & 0x00FFFFFFFFFFFE00
            start = (index * (cluster // 8) + slot) * cluster
            if host and not entry & 1 and start < size:
                count = min(cluster, size - start)
                guest[start:start + count] = data[host:host + count].ljust(count, b"\0")
    return bytes(guest)


def vhdx_guest_bytes(path):
    data = Path(path).read_bytes()
    table = data[192 * 1024:256 * 1024]
    regions = {}
    for index in range(struct.unpack("<I", table[8:12])[0]):
        entry = table[16 + index * 32:48 + index * 32]
        regions[entry[:4].hex()] = struct.unpack("<Q", entry[16:24])[0]
    metadata = regions["06a27c8b"]
    items = {}
    for index in range(struct.unpack("<H", data[metadata + 10:metadata + 12])[0]):
        entry = data[metadata + 32 + index * 32:metadata + 64 + index * 32]
        offset, length = struct.unpack("<II", entry[16:24])
        items[entry[:4].hex()] = data[metadata + offset:metadata + offset + length]
    block = struct.unpack("<I", items["3767a1ca"][:4])[0]
    capacity = struct.unpack("<Q", items["2442a52f"])[0]
    chunk_ratio = (1 << 23) * 512 // block
    guest = bytearray(capacity)
    for index in range((capacity + block - 1) // block):
        slot = index + index // chunk_ratio
        entry = struct.unpack("<Q", data[regions["6677c22d"] + slot * 8:regions["6677c22d"] + slot * 8 + 8])[0]
        if entry & 7 == 6:  # FULLY_PRESENT
            host = entry & ~0xFFFFF
            count = min(block, capacity - index * block)
            guest[index * block:index * block + count] = data[host:host + count].ljust(count, b"\0")
    return bytes(guest)


def pattern(size):
    data = bytearray(size)
    for start, count, value in ((0, MIB, 0x5A), (3 * MIB + 512, 64 * 1024, 0xC3), (size - 4096, 4096, 0x17)):
        data[start:start + count] = bytes([value]) * count
    return bytes(data)


def verify_qcow2(path, capacity, cluster, version, preallocated, backing=None):
    data = Path(path).read_bytes()
    (magic, found_version, backing_offset, backing_bytes, bits, size, crypt, l1_entries, l1_offset, rt_offset,
     rt_clusters, snapshots, _) = struct.unpack(">IIQIIQIIQQIIQ", data[:72])
    assert (magic, found_version, size, crypt, snapshots) == (QCOW_MAGIC, version, capacity, 0, 0)
    assert 1 << bits == cluster
    if backing is None:
        assert backing_offset == 0
    else:
        assert data[backing_offset:backing_offset + backing_bytes] == backing.encode()
    if version == 3:
        assert struct.unpack(">I", data[96:100])[0] == 4  # refcount_order: 16-bit
    clusters = (len(data) + cluster - 1) // cluster
    uses = [0] * clusters

    def use(offset, count=cluster):
        assert offset % cluster == 0 and offset + count <= len(data) + cluster
        for index in range(offset // cluster, (offset + count + cluster - 1) // cluster):
            uses[index] += 1
    use(0)
    use(rt_offset, rt_clusters * cluster)
    use(l1_offset, l1_entries * 8)
    per_block = cluster // 2
    refcounts = {}
    for slot in range(rt_clusters * cluster // 8):
        block = struct.unpack(">Q", data[rt_offset + slot * 8:rt_offset + slot * 8 + 8])[0]
        if block:
            use(block)
            for entry in range(per_block):
                refcounts[slot * per_block + entry] = struct.unpack(">H", data[block + entry * 2:block + entry * 2 + 2])[0]
    guest_clusters = (capacity + cluster - 1) // cluster
    mapped = 0
    for index in range(l1_entries):
        entry = struct.unpack(">Q", data[l1_offset + index * 8:l1_offset + index * 8 + 8])[0]
        if not entry:
            continue
        assert entry & (1 << 63), "L1 entries of new images are COPIED"
        table = entry & 0x00FFFFFFFFFFFE00
        use(table)
        for slot in range(cluster // 8):
            l2 = struct.unpack(">Q", data[table + slot * 8:table + slot * 8 + 8])[0]
            if l2:
                assert l2 & (1 << 63) and not l2 & (1 << 62)
                use(l2 & 0x00FFFFFFFFFFFE00)
                mapped += 1
    if preallocated is not None:
        assert mapped == (guest_clusters if preallocated else 0)
    for index, count in enumerate(uses):
        assert count <= 1, f"cluster {index} used {count} times"
        assert refcounts.get(index, 0) == count, (index, count, refcounts.get(index))


def verify_vhdx(path, capacity, block, fixed, zero_blocks):
    data = Path(path).read_bytes()
    assert data[:8] == b"vhdxfile"
    sequences = []
    for offset in (64 * 1024, 128 * 1024):
        header = bytearray(data[offset:offset + 4096])
        assert header[:4] == b"head" and header[48:64] == bytes(16)  # LogGuid zero: nothing to replay
        stored = struct.unpack("<I", header[4:8])[0]
        header[4:8] = bytes(4)
        assert crc32c(header) == stored
        sequences.append(struct.unpack("<Q", header[8:16])[0])
    assert len(set(sequences)) == 2
    regions = {}
    tables = [data[offset:offset + 64 * 1024] for offset in (192 * 1024, 256 * 1024)]
    assert tables[0] == tables[1]
    table = bytearray(tables[0])
    stored = struct.unpack("<I", table[4:8])[0]
    table[4:8] = bytes(4)
    assert table[:4] == b"regi" and crc32c(table) == stored
    for index in range(struct.unpack("<I", table[8:12])[0]):
        entry = table[16 + index * 32:48 + index * 32]
        regions[entry[:4].hex()] = struct.unpack("<QI", entry[16:28])
    bat_offset, _ = regions["6677c22d"]
    metadata_offset, _ = regions["06a27c8b"]
    metadata = data[metadata_offset:metadata_offset + 1024 * 1024]
    assert metadata[:8] == b"metadata"
    items = {}
    for index in range(struct.unpack("<H", metadata[10:12])[0]):
        entry = metadata[32 + index * 32:64 + index * 32]
        offset, length = struct.unpack("<II", entry[16:24])
        items[entry[:4].hex()] = metadata[offset:offset + length]
    block_size, flags = struct.unpack("<II", items["3767a1ca"])
    assert block_size == block and flags == (1 if fixed else 0)
    assert struct.unpack("<Q", items["2442a52f"])[0] == capacity
    assert struct.unpack("<I", items["1dbf4181"])[0] == 512 and struct.unpack("<I", items["c748a3cd"])[0] == 512
    chunk_ratio = (1 << 23) * 512 // block
    blocks = (capacity + block - 1) // block
    payload = []
    for index in range(blocks):
        slot = index + index // chunk_ratio
        entry = struct.unpack("<Q", data[bat_offset + slot * 8:bat_offset + slot * 8 + 8])[0]
        if zero_blocks:
            assert entry == 2  # PAYLOAD_BLOCK_ZERO, no file offset
        elif fixed:
            assert entry & 7 == 6 and entry >> 20 << 20 == entry - 6  # FULLY_PRESENT at a MiB offset
            payload.append(entry - 6)
        else:
            assert entry == 0  # NOT_PRESENT
    if payload:
        assert payload == [payload[0] + index * block for index in range(blocks)]
        assert payload[-1] + block <= len(data)


def runtime_capacity(driver, path):
    result = subprocess.run([str(driver), str(path), "auto", "ro"], input=b"", capture_output=True, timeout=TIMEOUT_SECONDS)
    assert result.returncode == 0, (path, result.stderr)
    return int(result.stdout.split()[0])


def check_create(binary, driver, root):
    directory = root / "create"
    directory.mkdir()
    gib = 1024 * MIB
    cases = [
        # arguments, file, expected Formatting line, verifier
        (["-f", "qcow2"], "default.qcow2", 1 * gib,
         "fmt=qcow2 cluster_size=65536 extended_l2=off compression_type=zlib size=1073741824 lazy_refcounts=off refcount_bits=16",
         lambda path: verify_qcow2(path, gib, 65536, 3, False)),
        (["-f", "qcow2", "-o", "compat=0.10,cluster_size=512,preallocation=metadata"], "v2.qcow2", 3 * MIB + 512,
         "fmt=qcow2 cluster_size=512 extended_l2=off preallocation=metadata compression_type=zlib size=3146240 compat=0.10 "
         "lazy_refcounts=off refcount_bits=16",
         lambda path: verify_qcow2(path, 3 * MIB + 512, 512, 2, True)),
        (["-f", "qcow2", "-o", "cluster_size=4k,preallocation=full,compression_type=zstd,lazy_refcounts=on"], "full.qcow2",
         2 * MIB, "fmt=qcow2 cluster_size=4096 extended_l2=off preallocation=full compression_type=zstd size=2097152 "
         "lazy_refcounts=on refcount_bits=16",
         lambda path: verify_qcow2(path, 2 * MIB, 4096, 3, True)),
        (["-f", "vhdx"], "dynamic.vhdx", 3 * gib, "fmt=vhdx size=3221225472 log_size=1048576 block_size=0",
         lambda path: verify_vhdx(path, 3 * gib, 16 * MIB, False, True)),
        (["-f", "vhdx", "-o", "subformat=fixed,block_size=1M,block_state_zero=off"], "fixed.vhdx", 5 * MIB,
         "fmt=vhdx size=5242880 log_size=1048576 block_size=1048576 subformat=fixed block_state_zero=off",
         lambda path: verify_vhdx(path, 5 * MIB, MIB, True, False)),
        (["-f", "vhdx", "-o", "block_state_zero=off"], "sparse.vhdx", 1000,
         "fmt=vhdx size=1000 log_size=1048576 block_size=0 block_state_zero=off",  # rounded only in the image
         lambda path: verify_vhdx(path, 1024, 8 * MIB, False, False)),
        ([], "plain.raw", 3 * MIB, "fmt=raw size=3145728", lambda path: None),
    ]
    for arguments, name, size, line, verify in cases:
        result = run(binary, "create", *arguments, name, str(size), cwd=directory)
        assert result.stdout == f"Formatting '{name}', {line}\n".encode(), result.stdout
        verify(directory / name)
        expected = size if not name.endswith(".vhdx") else (size + 511) // 512 * 512
        if driver is not None:
            assert runtime_capacity(driver, directory / name) == expected, name
    full = directory / "preallocated.raw"
    run(binary, "create", "-q", "-o", "preallocation=full", str(full), "1M")
    assert full.stat().st_size == MIB and allocated(full) >= MIB
    # A backing file sets the size, and -u skips opening it.
    run(binary, "create", "-q", "-f", "qcow2", "-F", "raw", "-b", "plain.raw", "child.qcow2", cwd=directory)
    verify_qcow2(directory / "child.qcow2", 3 * MIB, 65536, 3, False, backing="plain.raw")
    assert info_json(binary, directory / "child.qcow2")["backing-filename-format"] == "raw"
    run(binary, "create", "-q", "-f", "qcow2", "-u", "-F", "qcow2", "-b", "absent.qcow2", "orphan.qcow2", "1M", cwd=directory)
    verify_qcow2(directory / "orphan.qcow2", MIB, 65536, 3, False, backing="absent.qcow2")
    # Images the runtime could not attach are refused rather than created.
    for arguments, reason in (
        (["-f", "qcow2", "zero.qcow2", "0"], "Skopjemu requires a nonzero image size in whole 512-byte sectors"),
        (["odd.raw", "1000"], "Skopjemu requires a nonzero image size in whole 512-byte sectors"),
        (["-f", "vhdx", "-o", "log_size=32M", "log.vhdx", "1M"], "Skopjemu supports VHDX logs of at most 16 MiB"),
        (["-f", "qcow2", "-o", "cluster_size=512", "huge.qcow2", "1T"], "The image size is too large for Skopjemu's 8 MiB QCOW2 L1 table"),
    ):
        result = run(binary, "create", "-q", *arguments, cwd=directory, expect=1)
        assert reason.encode() in result.stderr, result.stderr
        assert not (directory / arguments[-2]).exists()
    for arguments in (["-f", "qcow2", "-o", "refcount_bits=8"], ["-f", "qcow2", "-o", "extended_l2=on"],
                      ["-f", "qcow2", "-o", "encryption=on"], ["-f", "vmdk"]):
        result = run(binary, "create", "-q", *arguments, "unsupported.img", "1M", cwd=directory, expect=1)
        assert result.stderr.startswith(b"skopjemu-img: unsupported: "), result.stderr
    assert run(binary, "create", "-f", "qcow2", "-o", "help").stdout.startswith(b"Supported qcow2 options:\n")
    leftovers = [name for name in os.listdir(directory) if ".skopjemu-img-" in name]
    assert not leftovers, leftovers


def check_replacement(binary, root):
    directory = root / "replace"
    directory.mkdir()
    image = directory / "disk.qcow2"
    run(binary, "create", "-q", "-f", "qcow2", str(image), "1M")
    os.chmod(image, 0o640)
    before = os.stat(image)
    # Replacing publishes a new file with the old permissions.
    run(binary, "create", "-q", "-f", "qcow2", str(image), "2M")
    after = os.stat(image)
    assert after.st_ino != before.st_ino and after.st_mode & 0o777 == 0o640
    assert info_json(binary, image)["virtual-size"] == 2 * MIB
    # A request that fails after the "Formatting" line leaves the old image.
    original = image.read_bytes()
    result = run(binary, "create", "-f", "qcow2", "-o", "compat=1.2", str(image), "4M", expect=1)
    assert result.stdout.startswith(b"Formatting ") and b"Parameter 'version' does not accept value '1.2'" in result.stderr
    assert image.read_bytes() == original
    # An image in use (locked by another process) is never replaced.
    with open(image, "rb") as holder:
        fcntl.flock(holder, fcntl.LOCK_SH | fcntl.LOCK_NB)
        result = run(binary, "create", "-q", "-f", "qcow2", str(image), "8M", expect=1)
        assert b"disk image is in use (conflicting file lock)" in result.stderr, result.stderr
    assert image.read_bytes() == original
    # Symbolic and hard links are refused instead of being split from their targets.
    (directory / "link.qcow2").symlink_to("disk.qcow2")
    result = run(binary, "create", "-q", "-f", "qcow2", str(directory / "link.qcow2"), "1M", expect=1)
    assert b"destination is a symbolic link" in result.stderr
    os.link(image, directory / "hard.qcow2")
    result = run(binary, "create", "-q", "-f", "qcow2", str(image), "1M", expect=1)
    assert b"destination has other hard links" in result.stderr
    assert image.read_bytes() == original
    # A brand-new image gets 0644 subject to the umask.
    previous = os.umask(0o027)
    try:
        run(binary, "create", "-q", str(directory / "fresh.raw"), "1M")
    finally:
        os.umask(previous)
    assert os.stat(directory / "fresh.raw").st_mode & 0o777 == 0o640
    leftovers = [name for name in os.listdir(directory) if ".skopjemu-img-" in name]
    assert not leftovers, leftovers


def check_measure(binary):
    # Required and fully allocated sizes were recorded from an independent CLI run.
    for arguments, required, fully in (
        (["--size", "1G", "-O", "qcow2"], 393216, 1074135040),
        (["--size", "1G", "-O", "qcow2", "-o", "cluster_size=4k"], 2637824, 1076379648),
        (["--size", "1G", "-O", "qcow2", "-o", "preallocation=full"], 1074135040, 1074135040),
        (["--size", "1000", "-O", "qcow2"], 327680, 393216),
        (["--size", "0", "-O", "qcow2"], 196608, 196608),
        (["--size", "1000"], 1024, 1024),
    ):
        result = run(binary, "measure", *arguments)
        assert result.stdout == f"required size: {required}\nfully allocated size: {fully}\n".encode(), (arguments, result.stdout)
        reported = json.loads(run(binary, "measure", "--output=json", *arguments).stdout)
        assert reported == {"required": required, "fully-allocated": fully}
    for arguments, message in (
        (["--size", "1G", "-O", "vhdx"], b"skopjemu-img: Block driver 'vhdx' does not support size measurement\n"),
        (["-O", "qcow2"], b"skopjemu-img: Either --size N or one filename must be specified.\n"),
        (["--size", "1G", "image.raw"], b"skopjemu-img: --size N cannot be used together with a filename.\n"),
        (["--size", "1T", "-O", "qcow2", "-o", "cluster_size=512"],
         b"skopjemu-img: The image size is too large (try using a larger cluster size)\n"),
    ):
        assert run(binary, "measure", *arguments, expect=1).stderr == message, arguments


def check_inspection(binary, root):
    directory = root / "inspect"
    directory.mkdir()
    run(binary, "create", "-q", "-f", "qcow2", "empty.qcow2", "2M", cwd=directory)
    run(binary, "create", "-q", "-f", "vhdx", "zero.vhdx", "3M", cwd=directory)
    run(binary, "create", "-q", "-f", "vhdx", "-o", "block_state_zero=off", "absent.vhdx", "2M", cwd=directory)
    run(binary, "create", "-q", "-f", "vhdx", "-o", "subformat=fixed,block_size=1M,block_state_zero=off", "fixed.vhdx", "3M",
        cwd=directory)
    run(binary, "create", "-q", "-f", "qcow2", "big.qcow2", "1G", cwd=directory)

    def mapped(name):
        return json.loads(run(binary, "map", "--output=json", name, cwd=directory).stdout)
    unallocated = {"depth": 0, "present": False, "zero": True, "data": False}
    assert mapped("empty.qcow2") == [{"start": 0, "length": 2 * MIB, **unallocated}]
    assert mapped("absent.vhdx") == [{"start": 0, "length": 2 * MIB, **unallocated}]
    # PAYLOAD_BLOCK_ZERO is allocated zeros: present, but without stored data.
    assert mapped("zero.vhdx") == [{"start": 0, "length": 3 * MIB, "depth": 0, "present": True, "zero": True, "data": False}]
    fixed = mapped("fixed.vhdx")
    assert len(fixed) == 1 and fixed[0]["data"] and not fixed[0]["zero"] and fixed[0]["length"] == 3 * MIB
    assert fixed[0]["offset"] % MIB == 0
    human = run(binary, "map", "fixed.vhdx", cwd=directory).stdout.decode()
    assert human == ("Offset          Length          Mapped to       File\n"
                     f"0               {hex(3 * MIB):<16}{hex(fixed[0]['offset']):<16}fixed.vhdx\n"), human
    assert run(binary, "map", "empty.qcow2", cwd=directory).stdout == b"Offset          Length          Mapped to       File\n"

    assert run(binary, "compare", "empty.qcow2", "absent.vhdx", cwd=directory).stdout == b"Images are identical.\n"
    result = run(binary, "compare", "empty.qcow2", "zero.vhdx", cwd=directory)
    assert result.stdout == b"Warning: Image size mismatch!\nImages are identical.\n"
    result = run(binary, "compare", "-s", "empty.qcow2", "zero.vhdx", cwd=directory, expect=1)
    assert result.stdout == b"Strict mode: Image size mismatch!\n"
    assert run(binary, "compare", "-q", "empty.qcow2", "absent.vhdx", cwd=directory).stdout == b""
    result = run(binary, "compare", "empty.qcow2", "missing.qcow2", cwd=directory, expect=2)
    assert result.stderr.startswith(b"skopjemu-img: Could not open 'missing.qcow2': ")
    run(binary, "compare", "one.qcow2", cwd=directory, expect=1)

    # An image with no allocated data needs only the new image's metadata,
    # the same as measuring its size; QCOW2 v3 sources add the bitmap line.
    expected = run(binary, "measure", "-O", "qcow2", "--size", "1G").stdout
    assert run(binary, "measure", "-O", "qcow2", "big.qcow2", cwd=directory).stdout == expected + b"bitmaps size: 0\n"
    reported = json.loads(run(binary, "measure", "--output=json", "-O", "qcow2", "big.qcow2", cwd=directory).stdout)
    assert list(reported) == ["bitmaps", "required", "fully-allocated"] and reported["bitmaps"] == 0
    assert run(binary, "measure", "-O", "raw", "big.qcow2", cwd=directory).stdout == (
        b"required size: 1073741824\nfully allocated size: 1073741824\n")


def check_convert(binary, driver, root):
    directory = root / "convert"
    directory.mkdir()
    source = pattern(8 * MIB)
    (directory / "pattern.raw").write_bytes(source)
    nonzero_clusters = {0x5A: 16, 0xC3: 2, 0x17: 1}  # 64 KiB clusters holding each run
    outputs = [
        (["-O", "qcow2"], "default.qcow2", lambda path: (verify_qcow2(path, 8 * MIB, 65536, 3, None), qcow2_guest_bytes(path))),
        (["-O", "qcow2", "-o", "compat=0.10,cluster_size=4k"], "v2.qcow2",
         lambda path: (verify_qcow2(path, 8 * MIB, 4096, 2, None), qcow2_guest_bytes(path))),
        (["-O", "qcow2", "-o", "preallocation=metadata"], "metadata.qcow2",
         lambda path: (verify_qcow2(path, 8 * MIB, 65536, 3, True), qcow2_guest_bytes(path))),
        (["-O", "qcow2", "-S", "0"], "dense.qcow2", lambda path: (verify_qcow2(path, 8 * MIB, 65536, 3, True), qcow2_guest_bytes(path))),
        (["-O", "vhdx"], "default.vhdx", lambda path: (None, vhdx_guest_bytes(path))),
        (["-O", "vhdx", "-o", "block_size=1M,block_state_zero=off"], "sparse.vhdx", lambda path: (None, vhdx_guest_bytes(path))),
        (["-O", "vhdx", "-o", "subformat=fixed,block_size=1M"], "fixed.vhdx", lambda path: (None, vhdx_guest_bytes(path))),
        ([], "copy.raw", lambda path: (None, Path(path).read_bytes())),
    ]
    for arguments, name, decode in outputs:
        result = run(binary, "convert", *arguments, "pattern.raw", name, cwd=directory)
        assert result.stdout == b"" and result.stderr == b"", (name, result)
        _, guest = decode(directory / name)
        assert guest == source, name
        if driver is not None:
            assert runtime_capacity(driver, directory / name) == 8 * MIB, name
    # Only clusters holding nonzero bytes are allocated without preallocation.
    mapped = [entry for entry in json.loads(run(binary, "map", "--output=json", "default.qcow2", cwd=directory).stdout) if entry["data"]]
    assert sum(entry["length"] for entry in mapped) == sum(nonzero_clusters.values()) * 64 * 1024, mapped
    # Converting back through the runtime decoders reproduces the bytes.
    run(binary, "convert", "-f", "qcow2", "default.qcow2", "back.raw", cwd=directory)
    assert (directory / "back.raw").read_bytes() == source
    # -n writes into an existing, larger image; only differing pieces change.
    run(binary, "create", "-q", "-f", "qcow2", "target.qcow2", "16M", cwd=directory)
    run(binary, "convert", "-n", "-O", "qcow2", "pattern.raw", "target.qcow2", cwd=directory)
    assert qcow2_guest_bytes(directory / "target.qcow2")[:8 * MIB] == source
    run(binary, "create", "-q", "-f", "qcow2", "small.qcow2", "1M", cwd=directory)
    result = run(binary, "convert", "-n", "-O", "qcow2", "pattern.raw", "small.qcow2", cwd=directory, expect=1)
    assert result.stderr == b"skopjemu-img: output file is smaller than input file\n"
    # A conversion onto its own source is refused, leaving the source intact.
    result = run(binary, "convert", "pattern.raw", "pattern.raw", cwd=directory, expect=1)
    assert b"disk image is in use (conflicting file lock)" in result.stderr
    assert (directory / "pattern.raw").read_bytes() == source
    # -p prints the progress lines to standard output.
    progress = run(binary, "convert", "-p", "-O", "qcow2", "pattern.raw", "progress.qcow2", cwd=directory).stdout
    # The final 100% line appears twice, for the last update and completion.
    assert progress == (b"    (0.00/100%)\r    (25.00/100%)\r    (50.00/100%)\r    (75.00/100%)\r    (100.00/100%)\r"
                        b"    (100.00/100%)\r\n"), progress
    for arguments, status, message in (
        (["convert"], 1, b"skopjemu-img: Must specify image file name\n"),
        (["convert", "--target-is-zero", "pattern.raw", "x.raw"], 1, b"skopjemu-img: --target-is-zero requires use of -n flag\n"),
        (["convert", "-S", "100", "pattern.raw", "x.raw"], 1,
         b"skopjemu-img: Invalid buffer size for sparse output specified. Valid sizes are multiples of 512 up to 16777216. "
         b"Select 0 to disable sparse detection (fully allocates output).\n"),
        (["convert", "-n", "-o", "cluster_size=4k", "pattern.raw", "target.qcow2"], 1,
         b"skopjemu-img: -o has no effect when skipping image creation\n"),
        (["convert", "-O", "qcow2", "-o", "compat=1.2", "pattern.raw", "x.qcow2"], 1,
         b"skopjemu-img: x.qcow2: error while converting qcow2: Parameter 'version' does not accept value '1.2'\n"),
    ):
        result = run(binary, *arguments, cwd=directory, expect=status)
        assert result.stderr == message, (arguments, result.stderr)
    for arguments in (["-t", "none"], ["-W"], ["-m", "4"], ["--salvage"]):
        result = run(binary, "convert", *arguments, "-O", "qcow2", "pattern.raw", "x.qcow2", cwd=directory, expect=1)
        assert result.stderr.startswith(b"skopjemu-img: unsupported: "), (arguments, result.stderr)
    result = run(binary, "convert", "pattern.raw", "copy.raw", "x.raw", cwd=directory, expect=1)
    assert result.stderr.startswith(b"skopjemu-img: unsupported: converting several source images")

    # For dd, count bounds the input end and skip moves the start.
    run(binary, "dd", "if=pattern.raw", "of=dd1.raw", "bs=1M", "count=2", cwd=directory)
    assert (directory / "dd1.raw").read_bytes() == source[:2 * MIB]
    run(binary, "dd", "-O", "qcow2", "if=pattern.raw", "of=dd2.qcow2", "bs=64k", "skip=16", "count=64", cwd=directory)
    assert qcow2_guest_bytes(directory / "dd2.qcow2") == source[MIB:4 * MIB]
    # dd writes every block, zeros included.
    verify_qcow2(directory / "dd2.qcow2", 3 * MIB, 65536, 3, True)
    result = run(binary, "dd", "if=pattern.raw", "of=dd3.raw", "bs=1M", "skip=7", "count=5", cwd=directory, expect=1)
    assert result.stderr.startswith(b"skopjemu-img: pattern.raw: cannot skip to specified offset\n"), result.stderr
    for arguments, message in (
        (["if=pattern.raw"], b"skopjemu-img: Must specify both input and output files\n"),
        (["if=pattern.raw", "of=x.raw", "bs=0"], b"skopjemu-img: Invalid bs specified. Must be between 1 and 2147483647.\n"),
        (["if=pattern.raw", "of=x.raw", "conv=notrunc"], b"skopjemu-img: unrecognized operand conv\n"),
    ):
        assert run(binary, "dd", *arguments, cwd=directory, expect=1).stderr == message, arguments
    leftovers = [name for name in os.listdir(directory) if ".skopjemu-img-" in name]
    assert not leftovers, leftovers


def check_check(binary, root):
    directory = root / "check"
    directory.mkdir()
    (directory / "pattern.raw").write_bytes(pattern(8 * MIB))
    run(binary, "convert", "-O", "qcow2", "pattern.raw", "data.qcow2", cwd=directory)
    run(binary, "create", "-q", "-f", "vhdx", "empty.vhdx", "8M", cwd=directory)
    clean = run(binary, "check", "data.qcow2", cwd=directory)
    data = (directory / "data.qcow2").read_bytes()
    assert clean.stdout == (b"No errors were found on the image.\n"
                            b"19/128 = 14.84% allocated, 0.00% fragmented, 0.00% compressed clusters\n"
                            b"Image end offset: " + str(len(data)).encode() + b"\n"), clean.stdout
    reported = json.loads(run(binary, "check", "--output=json", "data.qcow2", cwd=directory).stdout)
    assert reported == {"image-end-offset": len(data), "total-clusters": 128, "check-errors": 0, "allocated-clusters": 19,
                        "filename": "data.qcow2", "format": "qcow2"}, reported
    assert run(binary, "check", "empty.vhdx", cwd=directory).stdout == b"No errors were found on the image.\n"

    rt = struct.unpack(">Q", data[48:56])[0]
    block = struct.unpack(">Q", data[rt:rt + 8])[0]
    l1 = struct.unpack(">Q", data[40:48])[0]
    l2 = struct.unpack(">Q", data[l1:l1 + 8])[0] & 0x00FFFFFFFFFFFE00
    first = struct.unpack(">Q", data[l2:l2 + 8])[0]
    host = (first & 0x00FFFFFFFFFFFE00) // 65536

    def damaged(name, offset, value):
        image = bytearray(data)
        image[offset:offset + len(value)] = value
        (directory / name).write_bytes(image)
    # A raised refcount on a data cluster: a leak, and a COPIED flag that no
    # longer matches its refcount (corruption, exit status 2).
    damaged("leak.qcow2", block + 2 * host, struct.pack(">H", 2))
    result = run(binary, "check", "leak.qcow2", cwd=directory, expect=2)
    assert result.stderr == (f"Leaked cluster {host} refcount=2 reference=1\n"
                             f"ERROR OFLAG_COPIED data cluster: l2_entry={first:x} refcount=2\n").encode(), result.stderr
    assert b"\n1 errors were found on the image.\n" in result.stdout and b"\n1 leaked clusters were found" in result.stdout
    # A refcount on an unused cluster is a leak and gives exit status 3.
    # Extend the file by one cluster so the checker will examine the leaked refcount.
    unused = len(data) // 65536
    damaged("spareleak.qcow2", block + 2 * unused, struct.pack(">H", 1))
    with open(directory / "spareleak.qcow2", "ab") as handle:
        handle.write(bytes(65536))
    result = run(binary, "check", "spareleak.qcow2", cwd=directory, expect=3)
    assert result.stderr == f"Leaked cluster {unused} refcount=1 reference=0\n".encode(), result.stderr
    damaged("lost.qcow2", block + 2 * host, struct.pack(">H", 0))
    result = run(binary, "check", "lost.qcow2", cwd=directory, expect=2)
    assert result.stderr.startswith(f"ERROR cluster {host} refcount=0 reference=1\n".encode()), result.stderr
    # Inspection still reads a leaky image (read-only); the runtime opener refuses it.
    assert json.loads(run(binary, "map", "--output=json", "spareleak.qcow2", cwd=directory).stdout)[0]["data"]
    for arguments, status, message in (
        (["check", "pattern.raw"], 63, b"skopjemu-img: This image format does not support checks\n"),
        (["check"], 1, b"skopjemu-img: Expecting one image file name\nTry 'skopjemu-img --help' for more information\n"),
    ):
        assert run(binary, *arguments, cwd=directory, expect=status).stderr == message, arguments
    for option in (["-r", "all"], ["-r", "leaks"], ["-T", "none"], ["-U"]):
        result = run(binary, "check", *option, "data.qcow2", cwd=directory, expect=1)
        assert result.stderr.startswith(b"skopjemu-img: unsupported: "), (option, result.stderr)


def check_resize(binary, driver, root):
    directory = root / "resize"
    directory.mkdir()
    data = pattern(8 * MIB)
    (directory / "pattern.raw").write_bytes(data)
    run(binary, "convert", "-O", "qcow2", "pattern.raw", "data.qcow2", cwd=directory)
    image = directory / "data.qcow2"
    assert run(binary, "resize", "data.qcow2", "+8M", cwd=directory).stdout == b"Image resized.\n"
    assert qcow2_guest_bytes(image) == data + bytes(8 * MIB)
    # Shrinking needs --shrink; the size is the last argument even when it
    # starts with "-".
    refused = run(binary, "resize", "data.qcow2", "-1M", cwd=directory, expect=1)
    assert refused.stderr == (b"skopjemu-img: Use the --shrink option to perform a shrink operation.\n"
                              b"skopjemu-img: warning: Shrinking an image will delete all data beyond the shrunken image's end. "
                              b"Before performing such an operation, make sure there is no important data there.\n"), refused.stderr
    cut = 3 * MIB + 512  # inside the cluster holding the 0xC3 run
    assert run(binary, "resize", "-q", "--shrink", "data.qcow2", str(cut), cwd=directory).stdout == b""
    assert qcow2_guest_bytes(image) == data[:cut]
    # Growing again shows zeros where the shrink cut the data off.
    run(binary, "resize", "data.qcow2", "8M", cwd=directory)
    assert qcow2_guest_bytes(image) == data[:cut] + bytes(8 * MIB - cut)
    assert run(binary, "check", "data.qcow2", cwd=directory).stdout.startswith(b"No errors were found on the image.\n")
    # 512-byte clusters: one L1 entry maps 32 KiB, so 2 MiB moves the L1 table.
    run(binary, "create", "-q", "-f", "qcow2", "-o", "cluster_size=512", "small.qcow2", "1M", cwd=directory)
    run(binary, "resize", "small.qcow2", "2M", cwd=directory)
    assert struct.unpack(">I", (directory / "small.qcow2").read_bytes()[36:40])[0] == 64
    assert qcow2_guest_bytes(directory / "small.qcow2") == bytes(2 * MIB)
    assert run(binary, "check", "small.qcow2", cwd=directory).stdout.startswith(b"No errors were found on the image.\n")
    if driver is not None:
        assert runtime_capacity(driver, image) == 8 * MIB
        assert runtime_capacity(driver, directory / "small.qcow2") == 2 * MIB
    # Resizing a probed raw image warns that the format was inferred.
    probed = run(binary, "resize", "pattern.raw", "9M", cwd=directory)
    assert probed.stderr.startswith(b"WARNING: Image format was not specified for 'pattern.raw' and probing guessed raw.\n")
    assert (directory / "pattern.raw").stat().st_size == 9 * MIB
    run(binary, "create", "-q", "-f", "vhdx", "empty.vhdx", "8M", cwd=directory)
    for arguments, message in (
        (["resize"], b"skopjemu-img: Not enough arguments\nTry 'skopjemu-img --help' for more information\n"),
        (["resize", "data.qcow2"], b"skopjemu-img: Not enough arguments\nTry 'skopjemu-img --help' for more information\n"),
        (["resize", "data.qcow2", "small.qcow2", "1M"],
         b"skopjemu-img: Expecting image file name and size\nTry 'skopjemu-img --help' for more information\n"),
        (["resize", "data.qcow2", "0"], b"skopjemu-img: New image size must be positive\n"),
        (["resize", "data.qcow2", "9000001"], b"skopjemu-img: The new size must be a multiple of 512\n"),
        (["resize", "--preallocation=bogus", "data.qcow2", "16M"], b"skopjemu-img: Invalid preallocation mode 'bogus'\n"),
        (["resize", "-f", "raw", "pattern.raw", "10000001"],
         b"skopjemu-img: Skopjemu requires a nonzero image size in whole 512-byte sectors\n"),
        (["resize", "empty.vhdx", "16M"], b"skopjemu-img: Image format driver does not support resize\n"),
        (["resize", "--preallocation=full", "data.qcow2", "16M"],
         b"skopjemu-img: unsupported: resize --preallocation other than 'off'\n"),
        (["resize", "--image-opts", "data.qcow2", "16M"],
         b"skopjemu-img: unsupported: option '--image-opts' (block-driver option strings)\n"),
    ):
        before = image.read_bytes()
        result = run(binary, *arguments, cwd=directory, expect=1)
        assert result.stderr == message, (arguments, result.stderr)
        assert image.read_bytes() == before, arguments


def qcow2_backing(path):
    data = Path(path).read_bytes()
    version = struct.unpack(">I", data[4:8])[0]
    name_offset, name_bytes = struct.unpack(">QI", data[8:20])
    name = data[name_offset:name_offset + name_bytes] if name_offset else None
    position = struct.unpack(">I", data[100:104])[0] if version == 3 else 72
    backing_format = None
    while True:
        kind, length = struct.unpack(">II", data[position:position + 8])
        if kind == 0:
            break
        if kind == 0xE2792ACA:  # backing format name
            backing_format = data[position + 8:position + 8 + length]
        position += 8 + (length + 7) // 8 * 8
    return version, name, backing_format


def check_rebase_and_amend(binary, driver, root):
    directory = root / "header"
    directory.mkdir()
    run(binary, "create", "-q", "-f", "raw", "base.raw", "8M", cwd=directory)
    run(binary, "create", "-q", "-f", "qcow2", "-b", "base.raw", "-F", "raw", "child.qcow2", "8M", cwd=directory)
    child = directory / "child.qcow2"
    assert run(binary, "rebase", "-u", "-b", "elsewhere/base.qcow2", "-F", "qcow2", "child.qcow2", cwd=directory).stdout == b""
    assert qcow2_backing(child) == (3, b"elsewhere/base.qcow2", b"qcow2")
    progress = run(binary, "rebase", "-u", "-p", "-b", "base.raw", "-F", "raw", "child.qcow2", cwd=directory)
    assert progress.stdout == b"    (0.00/100%)\r    (100.00/100%)\r\n", progress.stdout
    assert qcow2_backing(child) == (3, b"base.raw", b"raw")
    downgrade = run(binary, "amend", "-p", "-o", "compat=0.10", "child.qcow2", cwd=directory)
    assert downgrade.stdout == b"    (0.00/100%)\r    (100.00/100%)\r    (100.00/100%)\r\n", downgrade.stdout
    assert qcow2_backing(child) == (2, b"base.raw", b"raw")
    run(binary, "amend", "-o", "compat=1.1", "child.qcow2", cwd=directory)
    assert qcow2_backing(child) == (3, b"base.raw", b"raw")
    # The header puts the feature name table after the backing format extension.
    assert struct.unpack(">I", child.read_bytes()[128:132])[0] == 0x6803F857
    assert run(binary, "check", "child.qcow2", cwd=directory).stdout.startswith(b"No errors were found on the image.\n")
    if driver is not None:
        assert runtime_capacity(driver, child) == 8 * MIB
    # Safe rebase onto nothing keeps the guest view: the backing file's data
    # is copied into the image first.
    (directory / "pattern.raw").write_bytes(pattern(8 * MIB))
    run(binary, "rebase", "-u", "-b", "pattern.raw", "-F", "raw", "child.qcow2", cwd=directory)
    run(binary, "rebase", "-b", "", "child.qcow2", cwd=directory)
    assert qcow2_backing(child) == (3, None, None)
    assert qcow2_guest_bytes(child) == pattern(8 * MIB)
    run(binary, "rebase", "-u", "child.qcow2", cwd=directory)
    assert qcow2_backing(child) == (3, None, None)
    for arguments, message in (
        (["rebase", "-u", "a.qcow2", "b.qcow2"], b"skopjemu-img: Expecting one image file name\nTry 'skopjemu-img --help' for more information\n"),
        (["rebase", "child.qcow2"], b"skopjemu-img: Must specify backing file (-b) or use unsafe mode (-u)\n"
                                    b"Try 'skopjemu-img --help' for more information\n"),
        (["rebase", "-u", "-b", "base.raw", "-F", "bogus", "child.qcow2"], b"skopjemu-img: Invalid format name: 'bogus'\n"),
        (["rebase", "-u", "-b", "base.raw", "child.qcow2"],
         b"skopjemu-img: Could not change the backing file to 'base.raw': backing format must be specified\n"),
        (["rebase", "-u", "-f", "raw", "-b", "x", "-F", "raw", "base.raw"],
         b"skopjemu-img: Could not change the backing file to 'x': Operation not supported\n"),
        (["amend", "child.qcow2"], b"skopjemu-img: Must specify options (-o)\nTry 'skopjemu-img --help' for more information\n"),
        (["amend", "-o", "compat=0.9", "child.qcow2"], b"skopjemu-img: Unknown compatibility level 0.9\n"),
        (["amend", "-o", "cluster_size=4096", "child.qcow2"],
         b"skopjemu-img: Invalid parameter 'cluster_size'\nThis option is only supported for image creation\n"),
        (["amend", "-o", "backing_file=other.raw", "child.qcow2"],
         b"skopjemu-img: Cannot amend the backing file\nYou can use 'skopjemu-img rebase' instead.\n"),
        (["amend", "-f", "raw", "-o", "compat=1.1", "base.raw"], b"skopjemu-img: Format driver 'raw' does not support option amendment\n"),
    ):
        before = child.read_bytes()
        result = run(binary, *arguments, cwd=directory, expect=1)
        assert result.stderr == message, (arguments, result.stderr)
        if "backing_file=other.raw" not in arguments:  # The header rewrite precedes the backing-file check.
            assert child.read_bytes() == before, arguments
    help_text = run(binary, "amend", "-f", "qcow2", "-o", "help", cwd=directory).stdout
    assert help_text.startswith(b"Amend options for 'qcow2':\n") and b"compat=<str>" in help_text, help_text


def check_convert_backing(binary, driver, root):
    directory = root / "convert-backing"
    directory.mkdir()
    base = bytearray(pattern(8 * MIB))
    (directory / "base.raw").write_bytes(base)
    source = bytearray(base)
    source[0:MIB] = bytes(MIB)  # zeros over the backing file's 0x5a run
    source[6 * MIB:6 * MIB + 3000] = b"\x6b" * 3000
    (directory / "src.raw").write_bytes(source)
    run(binary, "convert", "-O", "qcow2", "-B", "base.raw", "-F", "raw", "src.raw", "out.qcow2", cwd=directory)
    assert qcow2_backing(directory / "out.qcow2") == (3, b"base.raw", b"raw")
    assert run(binary, "compare", "out.qcow2", "src.raw", cwd=directory).stdout == b"Images are identical.\n"
    if driver is not None:
        assert runtime_capacity(driver, directory / "out.qcow2") == 8 * MIB
    for arguments, message in (
        (["convert", "-O", "qcow2", "-B", "base.raw", "src.raw", "x.qcow2"],
         b"skopjemu-img: Use of backing file requires explicit backing format\n"),
        (["convert", "-O", "raw", "-B", "base.raw", "-F", "raw", "src.raw", "x.raw"],
         b"skopjemu-img: Backing file not supported for file format 'raw'\n"),
    ):
        result = run(binary, *arguments, cwd=directory, expect=1)
        assert result.stderr == message, (arguments, result.stderr)


def check_bench(binary, root):
    directory = root / "bench"
    directory.mkdir()
    run(binary, "create", "-q", "-f", "qcow2", "b.qcow2", "8M", cwd=directory)
    result = run(binary, "bench", "-c", "6", "-w", "--pattern=0x3c", "-s", "4k", "-S", "3M", "--flush-interval=2", "b.qcow2",
                 cwd=directory)
    lines = result.stdout.split(b"\n")
    assert lines[0] == b"Sending 6 write requests, 4096 bytes each, 1 in parallel (starting at offset 0, step size 3145728)", lines
    assert lines[1] == b"Sending flush every 2 requests", lines
    assert re.fullmatch(rb"Run completed in [0-9]+\.[0-9]{3} seconds\.", lines[2]), lines
    # Offsets 0, 3M, 6M, then 9M wraps to 1M, 4M and 7M.
    expected = bytearray(8 * MIB)
    for start in (0, 3 * MIB, 6 * MIB, MIB, 4 * MIB, 7 * MIB):
        expected[start:start + 4096] = b"\x3c" * 4096
    assert qcow2_guest_bytes(directory / "b.qcow2") == bytes(expected)
    for arguments, message in (
        (["bench", "-d", "8", "b.qcow2"], b"skopjemu-img: unsupported: queue depths above 1; requests are synchronous\n"),
        (["bench", "--flush-interval=2", "b.qcow2"], b"skopjemu-img: --flush-interval is only available in write tests\n"),
        (["bench", "-c", "x", "b.qcow2"], b"skopjemu-img: Invalid request count specified\n"),
        (["bench", "-c", "1", "-o", "8M", "b.qcow2"], b"skopjemu-img: Failed request: Input/output error\n"),
    ):
        failed = run(binary, *arguments, cwd=directory, expect=1)
        assert failed.stderr == message, (arguments, failed.stderr)


def check_compressed_convert(binary, driver, root):
    directory = root / "compressed"
    directory.mkdir()
    (directory / "pattern.raw").write_bytes(pattern(8 * MIB))
    for codec in ("zlib", "zstd"):
        output = f"{codec}.qcow2"
        run(binary, "convert", "-c", "-O", "qcow2", "-o", f"compression_type={codec}", "pattern.raw", output, cwd=directory)
        assert run(binary, "compare", output, "pattern.raw", cwd=directory).stdout == b"Images are identical.\n"
        report = run(binary, "check", output, cwd=directory).stdout
        # Every stored cluster of the pattern compresses.
        assert report.startswith(b"No errors were found on the image.\n") and b", 100.00% compressed" in report, report
        if driver is not None:
            assert runtime_capacity(driver, directory / output) == 8 * MIB
    failed = run(binary, "convert", "-c", "-O", "raw", "pattern.raw", "x.raw", cwd=directory, expect=1)
    assert failed.stderr == b"skopjemu-img: Compression not supported for this file format\n", failed.stderr


def check_commit(binary, driver, root):
    directory = root / "commit"
    directory.mkdir()
    base = pattern(8 * MIB)
    (directory / "base.raw").write_bytes(base)
    run(binary, "create", "-q", "-f", "qcow2", "-b", "base.raw", "-F", "raw", "top.qcow2", "8M", cwd=directory)
    changed = bytearray(base)
    changed[2 * MIB:2 * MIB + 70000] = b"\x5d" * 70000  # crosses a cluster boundary
    (directory / "changed.raw").write_bytes(changed)
    run(binary, "convert", "-n", "-O", "qcow2", "changed.raw", "top.qcow2", cwd=directory)
    top = directory / "top.qcow2"
    stored = top.read_bytes()
    # -d keeps the top image.
    assert run(binary, "commit", "-d", "top.qcow2", cwd=directory).stdout == b"Image committed.\n"
    assert (directory / "base.raw").read_bytes() == bytes(changed)
    assert top.read_bytes() == stored
    (directory / "base.raw").write_bytes(base)
    assert run(binary, "commit", "-q", "top.qcow2", cwd=directory).stdout == b""
    assert (directory / "base.raw").read_bytes() == bytes(changed)
    # The emptied top has a header, refcount table, refcount block and L1 table,
    # each in its own 64 KiB cluster.
    emptied = top.read_bytes()
    assert len(emptied) == 4 * 65536 and struct.unpack(">Q", emptied[40:48])[0] == 3 * 65536
    assert qcow2_backing(top) == (3, b"base.raw", b"raw")
    assert run(binary, "check", "top.qcow2", cwd=directory).stdout.startswith(b"No errors were found on the image.\n")
    if driver is not None:
        assert runtime_capacity(driver, top) == 8 * MIB
    for arguments, message in (
        (["commit", "base.raw"], b"skopjemu-img: Image does not have a backing file\n"),
        (["commit", "-b", "elsewhere.raw", "top.qcow2"], b"skopjemu-img: Did not find 'elsewhere.raw' in the backing chain of 'top.qcow2'\n"),
        (["commit", "-r", "1M", "top.qcow2"], b"skopjemu-img: unsupported: option '-r' (block job rate limits)\n"),
        (["commit"], b"skopjemu-img: Expecting one image file name\nTry 'skopjemu-img --help' for more information\n"),
    ):
        result = run(binary, *arguments, cwd=directory, expect=1)
        assert result.stderr == message, (arguments, result.stderr)
    assert top.read_bytes() == emptied


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--driver", type=Path, help="disk-formats-driver: reopen created images in the runtime")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="image-tool-", dir=args.output) as directory:
        root = Path(directory)
        check_usage(args.binary, root)
        check_raw(args.binary, root)
        check_qcow2_fields(args.binary, root)
        check_qcow2_rejections(args.binary, root)
        check_backing(args.binary, root)
        check_locking_and_files(args.binary, root)
        check_create(args.binary, args.driver, root)
        check_replacement(args.binary, root)
        check_measure(args.binary)
        check_inspection(args.binary, root)
        check_convert(args.binary, args.driver, root)
        check_check(args.binary, root)
        check_resize(args.binary, args.driver, root)
        check_rebase_and_amend(args.binary, args.driver, root)
        check_commit(args.binary, args.driver, root)
        check_convert_backing(args.binary, args.driver, root)
        check_bench(args.binary, root)
        check_compressed_convert(args.binary, args.driver, root)
    print("skopjemu-img command-line checks passed")


if __name__ == "__main__":
    main()
