"""Partition images inside a firmware ZIP, read without unpacking the rest of payload.bin."""

import bz2
import hashlib
import lzma
import os
import re
import shutil
import struct
import subprocess
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import cached_property, lru_cache
from operator import itemgetter
from typing import BinaryIO

MAGIC = b"CrAU"
HEAD = 64 * 1024  # reaches from the start of the ZIP past the manifest entries of small partitions
BLOCK = 4096
CHUNK = 2 * 1024 * 1024
ZERO = 6
_PROPERTY = re.compile(rb"com\.android\.build\.system\.(os_version|security_patch)\0([^\0]+)\0")


@dataclass(frozen=True)
class Operation:
    """One compressed piece of an image, and the (offset, length) ranges of the image it fills."""

    kind: int
    offset: int
    length: int
    targets: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class Partition:
    """One image in the payload."""

    name: str
    size: int
    sha256: str
    operations: tuple[Operation, ...] = field(repr=False)


class Payload:
    """The payload.bin of a full firmware ZIP.

    It is stored uncompressed right behind a short metadata entry, so its own magic number in the
    first bytes of the ZIP gives its place, and every later read goes straight to the data.
    """

    def __init__(self, firmware: BinaryIO) -> None:
        self._firmware = firmware
        firmware.seek(0)
        head = firmware.read(HEAD)
        start = head.find(MAGIC)
        if start < 0:
            raise ValueError("this ZIP has no payload.bin")
        self._manifest_size, signature = struct.unpack_from(">QI", head, start + 12)
        self._manifest_start = start + 24
        self._data_start = self._manifest_start + self._manifest_size + signature
        manifest = head[self._manifest_start : self._data_start - signature]
        self._first = {partition.name: partition for partition in _partitions(manifest)}

    @cached_property
    def partitions(self) -> list[Partition]:
        self._firmware.seek(self._manifest_start)
        return list(_partitions(self._firmware.read(self._manifest_size)))

    def read(self, name: str) -> bytes:
        """The whole image of a small partition, checked against its SHA-256."""
        partition = self._partition(name)
        image = self.reader(name)(0, partition.size)
        _check(partition, hashlib.sha256(image).hexdigest())
        return image

    def reader(self, name: str) -> Callable[[int, int], bytes]:
        """A read(offset, length) on one image that unpacks only the operations it needs."""
        partition = self._partition(name)
        pieces = _layout(partition)
        unpack = lru_cache(maxsize=8)(self._unpack)

        def read(offset: int, length: int) -> bytes:
            end = min(offset + length, partition.size)
            image = bytearray(max(0, end - offset))
            nearest = bisect_right(pieces, offset, key=itemgetter(0)) - 1
            for start, size, skipped, operation in pieces[max(0, nearest) :]:
                low, high = max(start, offset), min(start + size, end)
                if low >= end:
                    break
                if low < high:
                    source = skipped + low - start
                    piece = unpack(operation)[source : source + high - low]
                    image[low - offset : high - offset] = piece
            return bytes(image)

        return read

    def extract(self, name: str, path: str) -> None:
        """Write a whole image. It gets its final name only once its SHA-256 has been checked."""
        partition = self._partition(name)
        read = self.reader(name)
        digest = hashlib.sha256()
        unchecked = f"{path}.part"
        with open(unchecked, "wb") as image:
            for offset in range(0, partition.size, CHUNK):
                piece = read(offset, CHUNK)
                digest.update(piece)
                image.write(piece)
        _check(partition, digest.hexdigest())
        os.replace(unchecked, path)

    def _partition(self, name: str) -> Partition:
        """Small partitions are listed first; the rest of the manifest is read only if needed."""
        if name in self._first:
            return self._first[name]
        for partition in self.partitions:
            if partition.name == name:
                return partition
        raise KeyError(name)

    def _unpack(self, operation: Operation) -> bytes:
        decode = _DECODERS.get(operation.kind)
        if decode is None:
            raise ValueError(f"operation type {operation.kind} does not occur in full firmware")
        self._firmware.seek(self._data_start + operation.offset)
        output = decode(self._firmware.read(operation.length))
        if len(output) != sum(length for _, length in operation.targets):
            raise ValueError("an operation unpacks to the wrong size")
        return output


def android_release(payload: Payload) -> tuple[int, str]:
    """Android version and security patch date, from the signed properties of the system image."""
    found = dict(_PROPERTY.findall(payload.read("vbmeta_system")))
    if len(found) < 2:
        raise ValueError("vbmeta_system does not name an Android version and patch date")
    return int(found[b"os_version"]), found[b"security_patch"].decode()


def _check(partition: Partition, sha256: str) -> None:
    if sha256 != partition.sha256:
        raise ValueError(f"{partition.name}: SHA-256 is {sha256}, expected {partition.sha256}")


def _layout(partition: Partition) -> list[tuple[int, int, int, Operation]]:
    """Where output lands: offset in the image, length, offset in the output, its operation.

    Zero-filled and unmentioned ranges are left out, because images start out as zeros.
    """
    pieces = []
    for operation in partition.operations:
        skipped = 0
        for start, length in operation.targets if operation.kind != ZERO else ():
            pieces.append((start, length, skipped, operation))
            skipped += length
    return sorted(pieces, key=itemgetter(0))


def _partitions(manifest: bytes) -> Iterator[Partition]:
    return (_read_partition(value) for number, value in _fields(manifest) if number == 13)


def _read_partition(message: bytes) -> Partition:
    values = dict(_fields(message))
    info = dict(_fields(values[7]))
    operations = tuple(_read_operation(value) for number, value in _fields(message) if number == 8)
    return Partition(values[1].decode(), info[1], info[2].hex(), operations)


def _read_operation(message: bytes) -> Operation:
    values = dict(_fields(message))
    extents = [dict(_fields(value)) for number, value in _fields(message) if number == 6]
    targets = tuple((extent.get(1, 0) * BLOCK, extent[2] * BLOCK) for extent in extents)
    return Operation(values[1], values.get(2, 0), values.get(3, 0), targets)


def _fields(message: bytes) -> Iterator[tuple[int, int | bytes]]:
    """Numbers and values of a protobuf message, up to the last field that is complete."""
    position = 0
    while position < len(message):
        try:
            key, position = _varint(message, position)
            value, position = _varint(message, position)
        except IndexError:
            return
        if key & 7 == 2:
            value, position = message[position : position + value], position + value
        elif key & 7 != 0:
            raise ValueError("not a payload manifest")
        if position <= len(message):
            yield key >> 3, value


def _varint(message: bytes, position: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = message[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, position
        shift += 7


def _unzstd(data: bytes) -> bytes:
    try:
        from compression import zstd
    except ImportError:
        command = shutil.which("zstd")
        if command is None:
            raise RuntimeError("this image needs Python 3.14 or the zstd command") from None
        return subprocess.run([command, "-dc"], input=data, capture_output=True, check=True).stdout
    return zstd.decompress(data)


_DECODERS: dict[int, Callable[[bytes], bytes]] = {
    0: bytes,
    1: bz2.decompress,
    8: lzma.decompress,
    14: _unzstd,
}
