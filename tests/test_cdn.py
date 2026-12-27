import io
import random
import unittest
import zipfile

from honorfw.cdn import (
    BASE_URL,
    WINDOW,
    Package,
    RangeFile,
    fetch_package,
    file_url,
    open_package,
    read_version,
)
from honorfw.http import Reply, Unanswered

FILE = "<file><spath>{}</spath><operation>c</operation><sha256>{}</sha256><size>{}</size></file>"


class Site:
    """Stands in for Client: serves files from memory and records what was asked for."""

    def __init__(self, files):
        self.files = files
        self.ranges = []

    def get(self, url, first=None, last=None):
        self.ranges.append((first, last))
        if url not in self.files:
            return Reply(404, {}, b"no such file")
        if first is None:
            return Reply(200, {}, self.files[url])
        return Reply(206, {}, self.files[url][first : last + 1])


def file_list(role, kind, *files):
    solution = f"<packageSolution>{role}</packageSolution>" if role else ""
    entries = "".join(FILE.format(*file) for file in files)
    text = f"<packageType>{kind}</packageType>{solution}<files>{entries}</files>"
    return f'<?xml version="1.0" encoding="utf-8"?>\n<root>{text}</root>'.encode()


def firmware(files, comment=b""):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
        archive.comment = comment
    return output.getvalue()


class FetchPackageTest(unittest.TestCase):
    def fetch(self, listing):
        return fetch_package(Site({file_url(7, "filelist.xml"): listing}), 7)

    def test_url(self):
        self.assertEqual(file_url(7, "a.zip"), BASE_URL + "v7/f1/full/a.zip")

    def test_full_package(self):
        listing = file_list("base", "full", ("update_full_base.zip", "AB" * 32, 8154087659))
        expected = Package(7, "base", True, "update_full_base.zip", 8154087659, "ab" * 32)
        self.assertEqual(self.fetch(listing), expected)

    def test_incremental_package(self):
        self.assertFalse(self.fetch(file_list("cust", "increment", ("a.zip", "", 1))).full)

    def test_the_zip_need_not_be_listed_first(self):
        package = self.fetch(file_list("", "", ("changelog.xml", "", 5), ("update.zip", "", 9)))
        self.assertEqual((package.role, package.name, package.size), ("", "update.zip", 9))

    def test_a_list_without_a_zip(self):
        self.assertEqual(self.fetch(file_list("res", "full")), Package(7, "res", True, "", 0, ""))

    def test_absent(self):
        self.assertIsNone(fetch_package(Site({}), 7))

    def test_a_garbled_list_is_not_an_answer(self):
        for listing in b"<html><body>Please wait", file_list("base", "full", ("a.zip", "", "?")):
            with self.subTest(listing=listing), self.assertRaises(Unanswered):
                self.fetch(listing)


class RangeFileTest(unittest.TestCase):
    def setUp(self):
        self.content = random.Random(1).randbytes(3 * WINDOW + 1234)
        self.site = Site({"u": self.content})
        self.file = RangeFile(self.site, "u", len(self.content))

    def test_reads_like_a_local_file(self):
        local = io.BytesIO(self.content)
        chance = random.Random(2)
        for _ in range(300):
            offset, length = chance.randrange(len(self.content) + 99), chance.randrange(2 * WINDOW)
            local.seek(offset)
            self.file.seek(offset)
            self.assertEqual(self.file.read(length), local.read(length))
            self.assertEqual(self.file.tell(), local.tell())
        self.file.seek(0)
        self.assertEqual(self.file.read(), self.content)

    def test_seeks_from_every_origin(self):
        self.assertEqual(self.file.seek(-10, io.SEEK_END), len(self.content) - 10)
        self.assertEqual(self.file.read(99), self.content[-10:])
        self.assertEqual(self.file.read(99), b"")
        self.assertEqual(self.file.seek(5), 5)
        self.assertEqual(self.file.seek(3, io.SEEK_CUR), 8)
        with self.assertRaises(OSError):
            self.file.seek(-1)

    def test_neighbouring_reads_share_a_request(self):
        for offset in range(0, WINDOW, 1024):
            self.file.seek(offset)
            self.file.read(1024)
        self.assertEqual(self.site.ranges, [(0, WINDOW - 1)])

    def test_a_read_near_the_end_fetches_the_whole_tail(self):
        self.file.seek(-22, io.SEEK_END)
        self.file.read()
        self.file.seek(-WINDOW, io.SEEK_END)
        self.file.read()
        self.assertEqual(self.site.ranges, [(len(self.content) - WINDOW, len(self.content) - 1)])

    def test_a_long_read_is_one_request(self):
        self.file.seek(10)
        self.file.read(2 * WINDOW)
        self.assertEqual(self.site.ranges, [(10, 2 * WINDOW + 9)])

    def test_a_short_reply_is_not_an_answer(self):
        file = RangeFile(self.site, "u", len(self.content) + 1)
        file.seek(-1, io.SEEK_END)
        with self.assertRaises(Unanswered):
            file.read()

    def test_a_vanished_file(self):
        with self.assertRaises(FileNotFoundError):
            RangeFile(self.site, "gone", 100).read(1)


class ReadVersionTest(unittest.TestCase):
    def read(self, content):
        package = Package(7, "base", True, "a.zip", len(content), "")
        self.site = Site({file_url(7, "a.zip"): content})
        return read_version(self.site, package)

    def test_first_line(self):
        files = {"VERSION.mbn": "XYZ-LGRP1-CHN 1.0.0.1(SP2)\r\nmore\n"}
        self.assertEqual(self.read(firmware(files)), "XYZ-LGRP1-CHN 1.0.0.1(SP2)")

    def test_one_request_even_with_an_archive_comment(self):
        files = {"payload.bin": random.Random(3).randbytes(4 * WINDOW), "VERSION.mbn": "X 1\n"}
        self.assertEqual(self.read(firmware(files, comment=b"signature" * 200)), "X 1")
        self.assertEqual(len(self.site.ranges), 1)

    def test_no_version(self):
        self.assertEqual(self.read(firmware({"package/plugin.apk": b"apk"})), "")
        self.assertEqual(self.read(b""), "")
        self.assertEqual(read_version(Site({}), Package(7, "base", True, "a.zip", 999, "")), "")

    def test_no_answer_is_not_a_missing_version(self):
        package = Package(7, "base", True, "a.zip", 999, "")
        with self.assertRaises(Unanswered):
            read_version(Site({file_url(7, "a.zip"): b"cut off"}), package)

    def test_the_package_opens_as_a_zip(self):
        content = firmware({"a.txt": b"text"})
        package = Package(7, "base", True, "a.zip", len(content), "")
        site = Site({file_url(7, "a.zip"): content})
        with zipfile.ZipFile(open_package(site, package)) as archive:
            self.assertEqual(archive.read("a.txt"), b"text")


if __name__ == "__main__":
    unittest.main()
