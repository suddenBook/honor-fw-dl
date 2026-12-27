import bz2
import hashlib
import io
import lzma
import os
import random
import struct
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

import honorfw.payload
from honorfw.cdn import RangeFile
from honorfw.http import Reply
from honorfw.payload import BLOCK, Payload, android_release

RAW, BZIP2, ZERO, XZ, ZSTD = 0, 1, 6, 8, 14
PACK = {RAW: bytes, BZIP2: bz2.compress, ZERO: lambda data: b"", XZ: lzma.compress}


def varint(value):
    low, rest = value & 0x7F, value >> 7
    return bytes([low | 0x80]) + varint(rest) if rest else bytes([low])


def number(field, value):
    return varint(field << 3) + varint(value)


def message(field, body):
    return varint(field << 3 | 2) + varint(len(body)) + body


class Firmware:
    """Builds a firmware ZIP: a metadata entry first, then a stored payload.bin."""

    def __init__(self):
        self.entries = self.data = b""

    def add(self, name, image, *operations, sha256=None):
        """Each operation is a kind and the (first block, block count) runs that it fills."""
        packed = b""
        for kind, runs in operations:
            content = b"".join(image[a * BLOCK : (a + n) * BLOCK] for a, n in runs)
            packed += self.operation(kind, content, runs)
        digest = sha256 or hashlib.sha256(image).digest()
        info = number(1, len(image)) + message(2, digest)
        self.entries += message(13, message(1, name.encode()) + message(7, info) + packed)
        return self

    def operation(self, kind, content, runs):
        data = PACK[kind](content)
        place = number(2, len(self.data)) + number(3, len(data))
        self.data += data
        extents = b"".join(message(6, number(1, a) + number(2, n)) for a, n in runs)
        return message(8, number(1, kind) + place + extents)

    def zip(self):
        manifest = number(3, BLOCK) + self.entries + number(14, 1)
        header = b"CrAU" + struct.pack(">QQI", 2, len(manifest), 9)
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("META-INF/com/android/metadata", "ota-type=AB\n")
            archive.writestr("payload.bin", header + manifest + b"signature" + self.data)
        return output.getvalue()

    def payload(self):
        return Payload(io.BytesIO(self.zip()))


def image(blocks, seed=0):
    return random.Random(seed).randbytes(blocks * BLOCK)


def properties(**values):
    """An image with vbmeta-style properties: each key and value ends in a zero byte."""
    pairs = (f"com.android.build.system.{key}\0{value}\0".encode() for key, value in values.items())
    return (b"AVB0" + bytes(60) + b"".join(pairs)).ljust(BLOCK, b"\0")


class PayloadTest(unittest.TestCase):
    def setUp(self):
        self.mixed = image(4) + bytes(2 * BLOCK) + image(3, seed=1) + bytes(BLOCK)
        self.runs = [(XZ, [(2, 2)]), (RAW, [(0, 1), (7, 1)]), (ZERO, [(4, 2)])]
        self.runs += [(BZIP2, [(8, 1), (1, 1), (6, 1)])]  # block 9 is not mentioned at all
        self.payload = (
            Firmware()
            .add("vbmeta", image(1, seed=2), (XZ, [(0, 1)]))
            .add("boot", self.mixed, *self.runs)
            .payload()
        )

    def test_partitions(self):
        found = [(part.name, part.size, part.sha256) for part in self.payload.partitions]
        images = {"vbmeta": image(1, seed=2), "boot": self.mixed}
        expected = [(n, len(i), hashlib.sha256(i).hexdigest()) for n, i in images.items()]
        self.assertEqual(found, expected)
        self.assertNotIn("Operation", repr(self.payload.partitions[1]))

    def test_read_joins_every_kind_of_operation(self):
        self.assertEqual(self.payload.read("vbmeta"), image(1, seed=2))
        self.assertEqual(self.payload.read("boot"), self.mixed)

    def test_reader_matches_the_image_everywhere(self):
        read = self.payload.reader("boot")
        chance = random.Random(4)
        for _ in range(300):
            offset, length = chance.randrange(len(self.mixed) + 99), chance.randrange(3 * BLOCK)
            self.assertEqual(read(offset, length), self.mixed[offset : offset + length])

    def test_reader_unpacks_only_what_it_needs(self):
        unpack = mock.Mock(side_effect=lzma.decompress)
        with mock.patch.dict(honorfw.payload._DECODERS, {XZ: unpack, RAW: None, BZIP2: None}):
            read = self.payload.reader("boot")
            for offset in range(2 * BLOCK, 4 * BLOCK, 100):
                read(offset, 50)
        self.assertEqual(unpack.call_count, 1)

    def test_extract(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "boot.img")
            self.payload.extract("boot", path)
            with open(path, "rb") as file:
                self.assertEqual(file.read(), self.mixed)
            self.assertEqual(os.listdir(folder), ["boot.img"])

    def test_a_wrong_checksum_is_an_error(self):
        firmware = Firmware().add("boot", image(1), (RAW, [(0, 1)]), sha256=bytes(32))
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            firmware.payload().read("boot")
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "boot.img")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                firmware.payload().extract("boot", path)
            self.assertFalse(os.path.exists(path))

    def test_unknown_partition(self):
        with self.assertRaises(KeyError):
            self.payload.read("absent")

    def test_a_zip_without_payload(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("UPDATE.APP", b"other format")
        with self.assertRaisesRegex(ValueError, "payload.bin"):
            Payload(output)

    def test_incremental_operations_are_refused(self):
        with mock.patch.dict(PACK, {4: bytes}):
            payload = Firmware().add("boot", image(1), (4, [(0, 1)])).payload()
        with self.assertRaisesRegex(ValueError, "operation type 4"):
            payload.read("boot")

    def test_an_operation_of_the_wrong_size_is_an_error(self):
        with mock.patch.dict(PACK, {XZ: lambda data: lzma.compress(data[1:])}):
            payload = Firmware().add("boot", image(1), (XZ, [(0, 1)])).payload()
        with self.assertRaisesRegex(ValueError, "wrong size"):
            payload.read("boot")


class ZstdTest(unittest.TestCase):
    FRAME = bytes.fromhex("28b52ffd 6000 0f 038000 5a")  # one run of 4096 times "Z"

    def setUp(self):
        with mock.patch.dict(PACK, {ZSTD: lambda data: self.FRAME}):
            self.payload = Firmware().add("boot", b"Z" * BLOCK, (ZSTD, [(0, 1)])).payload()

    def test_unpacks(self):
        try:
            self.assertEqual(self.payload.read("boot"), b"Z" * BLOCK)
        except RuntimeError as error:
            self.skipTest(str(error))

    def test_says_what_is_missing(self):
        with mock.patch.dict(sys.modules, {"compression": None}):
            with mock.patch("shutil.which", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "Python 3.14 or the zstd command"):
                    self.payload.read("boot")


class AndroidReleaseTest(unittest.TestCase):
    def test_reads_the_system_properties(self):
        values = properties(os_version="17", fingerprint="A/b/c:17", security_patch="2026-11-01")
        payload = Firmware().add("vbmeta_system", values, (XZ, [(0, 1)])).payload()
        self.assertEqual(android_release(payload), (17, "2026-11-01"))

    def test_missing_properties_are_an_error(self):
        values = properties(os_version="17")
        payload = Firmware().add("vbmeta_system", values, (XZ, [(0, 1)])).payload()
        with self.assertRaises(ValueError):
            android_release(payload)

    def test_two_requests_even_when_the_manifest_is_long(self):
        values = properties(os_version="16", security_patch="2026-02-01")
        firmware = Firmware().add("modem", image(100), (RAW, [(0, 100)]))
        firmware.add("vbmeta_system", values, (XZ, [(0, 1)]))
        firmware.add("system", bytes(BLOCK), *[(ZERO, [(0, 1)])] * 9000)
        content = firmware.zip()
        ranges = []

        class Site:
            def get(self, url, first, last):
                ranges.append((first, last))
                return Reply(206, {}, content[first : last + 1])

        payload = Payload(RangeFile(Site(), "u", len(content)))
        self.assertEqual(android_release(payload), (16, "2026-02-01"))
        self.assertEqual(len(ranges), 2)
        names = [partition.name for partition in payload.partitions]
        self.assertEqual(names, ["modem", "vbmeta_system", "system"])


if __name__ == "__main__":
    unittest.main()
