"""Read single files out of an EROFS image through random access, without unpacking the image."""

import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import islice

_MAGIC = 0xE0F5E1E2
_PLAIN, _INLINE, _COMPRESSED = 0, 2, 3  # file layouts
_STORED, _CONTINUED = 0, 2  # kinds of compression index entries; the others start an LZ4 cluster


@dataclass(frozen=True)
class _Inode:
    folder: bool
    layout: int
    size: int
    block: int  # first data block
    tail: int  # where the inode ends; short data or the compression index follows


class Erofs:
    """A file system image whose bytes come from read(offset, length)."""

    def __init__(self, read: Callable[[int, int], bytes]) -> None:
        superblock = read(1024, 64)
        if struct.unpack_from("<I", superblock)[0] != _MAGIC:
            raise ValueError("not an EROFS image")
        self._bytes = read
        self._block = 1 << superblock[12]
        self._root = struct.unpack_from("<H", superblock, 14)[0]
        self._inodes = struct.unpack_from("<I", superblock, 40)[0] * self._block
        self._folders: dict[int, dict[str, int]] = {}

    def read(self, path: str) -> bytes | None:
        """The content of a file, or None when the image has no such file."""
        number = self._root
        for name in path.split("/"):
            entries = self._entries(number)
            if name not in entries:
                return None
            number = entries[name]
        inode = self._inode(number)
        return None if inode.folder else self._content(inode)

    def _entries(self, number: int) -> dict[str, int]:
        """Names and inode numbers in a folder; empty for anything else."""
        if number not in self._folders:
            inode = self._inode(number)
            data = self._content(inode) if inode.folder else b""
            blocks = (data[at : at + self._block] for at in range(0, len(data), self._block))
            self._folders[number] = dict(entry for block in blocks for entry in _names(block))
        return self._folders[number]

    def _inode(self, number: int) -> _Inode:
        start = self._inodes + number * 32
        raw = self._bytes(start, 32)
        form, attributes, mode = struct.unpack_from("<HHH", raw)
        extended = form & 1
        size = struct.unpack_from("<Q" if extended else "<I", raw, 8)[0]
        block = struct.unpack_from("<I", raw, 16)[0]
        tail = start + (64 if extended else 32) + (4 * attributes + 8 if attributes else 0)
        return _Inode(mode & 0xF000 == 0x4000, form >> 1 & 7, size, block, tail)

    def _content(self, inode: _Inode) -> bytes:
        if inode.layout == _COMPRESSED:
            return self._decompressed(inode)
        if inode.layout not in (_PLAIN, _INLINE):
            raise ValueError(f"unsupported EROFS file layout {inode.layout}")
        beside_inode = inode.size % self._block if inode.layout == _INLINE else 0
        in_blocks = inode.size - beside_inode
        parts = (inode.block * self._block, in_blocks), (inode.tail, beside_inode)
        return b"".join(self._bytes(offset, length) for offset, length in parts if length)

    def _decompressed(self, inode: _Inode) -> bytes:
        header = -(-inode.tail // 8) * 8
        advice, method, cluster_size = struct.unpack("<HBB", self._bytes(header + 4, 4))
        if advice & ~1 or method or cluster_size:
            raise ValueError("unsupported EROFS compression, only LZ4 in one-block clusters works")
        count = -(-inode.size // self._block)
        found = self._clusters(header + 8, count, dense=bool(advice))
        clusters = [cluster for cluster in found if cluster[0] < inode.size]  # the rest is padding
        ends = [start for start, _, _ in clusters[1:]] + [inode.size]
        output = bytearray()
        for (start, kind, block), end in zip(clusters, ends):
            raw, length = self._bytes(block * self._block, self._block), end - start
            output += raw[:length] if kind == _STORED else _lz4(raw.lstrip(b"\0"), length)
        return bytes(output)

    def _clusters(self, position: int, count: int, dense: bool) -> Iterator[tuple[int, int, int]]:
        """Where each cluster starts in the file, its kind, and the block that holds it.

        The index has one entry per file block, in packs that each end with a block number. A pack
        has two entries in 8 bytes; a dense index also has aligned packs of sixteen in 32 bytes.
        """
        lead = -position % 32 // 4
        dense_end = lead + (count - lead) // 16 * 16 if dense else 0
        offset_bits = max(12, self._block.bit_length() - 1)
        number = 0
        while number < count:
            entries, length = (16, 32) if lead <= number < dense_end else (2, 8)
            pack = self._bytes(position, length)
            fields, block = (int.from_bytes(part, "little") for part in (pack[:-4], pack[-4:]))
            width = (length - 4) * 8 // entries
            for index in range(entries):
                field = fields >> index * width
                kind = field >> offset_bits & 3
                if kind != _CONTINUED:
                    block += 1
                    offset = field & (1 << offset_bits) - 1
                    yield (number + index) * self._block + offset, kind, block
            number += entries
            position += length


def _names(block: bytes) -> Iterator[tuple[str, int]]:
    """Entries of one folder block, which holds all records first and then their names."""
    count = struct.unpack_from("<H", block, 8)[0] // 12
    records = [struct.unpack_from("<QH", block, index * 12) for index in range(count)]
    ends = [start for _, start in records[1:]] + [len(block)]
    for (number, start), end in zip(records, ends):
        yield block[start:end].split(b"\0")[0].decode("utf-8", "replace"), number


def _lz4(source: bytes, size: int) -> bytes:
    """Decode an LZ4 block: runs of new bytes, each followed by a copy of earlier output."""
    output, data = bytearray(), iter(source)
    while True:
        token = next(data)
        output.extend(islice(data, _length(token >> 4, data)))
        if len(output) >= size:
            return bytes(output[:size])
        distance = next(data) | next(data) << 8
        for _ in range(_length(token & 15, data) + 4):
            output.append(output[-distance])


def _length(value: int, data: Iterator[int]) -> int:
    """A length of four bits; 15 means that more bytes follow, up to the first one below 255."""
    if value == 15:
        for extra in data:
            value += extra
            if extra < 255:
                break
    return value
