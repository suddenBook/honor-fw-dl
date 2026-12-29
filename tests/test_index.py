import io
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from honorfw import index
from honorfw.http import GaveUp, Reply, Unanswered
from honorfw.index import Cursor, Index, scan, vendor_country
from tests.test_cdn import whole_package

BASE = "MTN-LGRP7-CHN 10.0.0.175"
CUST = "MTN-AN80-CUST 10.0.0.157(C00)"
PRELOAD = "MTN-AN80-PRELOAD 9.0.0.1(C00R103)"
CUST_FILE = "update_full_cust_MTN-AN80_all_cn.zip"
TEST_BASE = "MTN-LGRP7-CHN 10.0.0.135(log)"
WHOLE = f"{BASE} + {CUST} + {PRELOAD}"


class FakeCdn:
    """Holds packages by id and answers like the CDN, except for ids that stay silent."""

    def __init__(self, silent: set[int] = frozenset()) -> None:
        self.silent = silent
        self.silent_archives: set[int] = set()
        self.files: dict[str, bytes] = {}
        self.asked: list[int] = []

    def put(
        self,
        id: int,
        version: str,
        name: str = "update_full_base.zip",
        role: str = "base",
        kind: str = "full",
        stored: bool = True,
        content: bytes = b"",
    ) -> None:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as file:
            file.writestr("VERSION.mbn", version + "\n")
        content = content or archive.getvalue()
        self.files[f"v{id}/f1/full/filelist.xml"] = (
            f"<root><packageType>{kind}</packageType><packageSolution>{role}</packageSolution>"
            f"<files><file><spath>{name}</spath><size>{len(content)}</size></file></files></root>"
        ).encode()
        if stored:
            self.files[f"v{id}/f1/full/{name}"] = content

    def get(self, url: str, first: int | None = None, last: int | None = None) -> Reply:
        path = url[url.index("/v") + 1 :]
        id = int(re.match(r"v(\d+)", path)[1])
        self.asked.append(id)
        if id in self.silent or id in self.silent_archives and path.endswith(".zip"):
            raise Unanswered(url)
        if path not in self.files:
            return Reply(404, {}, b"")
        if first is None:
            return Reply(200, {}, self.files[path])
        return Reply(206, {}, self.files[path][first : last + 1])


def run(cdn: FakeCdn, cursor: Cursor) -> list[tuple[int, str, str]]:
    found = Index()
    with mock.patch.multiple(index, FRONTIER=40, BATCH=10, OVERLAP=10):
        scan(cdn, found, cursor)
    return [(upload.id, upload.version.text, upload.vendor_country) for upload in found]


class IndexTest(unittest.TestCase):
    def test_a_saved_index_loads_in_order_of_upload(self):
        original = Index()
        original.add(30, CUST, "all/cn")
        original.add(7, BASE, "")
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory, "packages.tsv"))
            original.save(path)
            self.assertEqual(Path(path).read_text(), f"7\t{BASE}\t\n30\t{CUST}\tall/cn\n")
            self.assertEqual(list(Index.load(path)), list(original))

    def test_names_of_other_kinds_are_left_out(self):
        found = Index()
        found.add(1, "LightUpdate-OTA 26.8.0.116", "")
        found.add(2, "", "")
        self.assertEqual(len(found), 0)

    def test_releases_are_all_but_test_bases_and_whole_packages(self):
        original = Index()
        for number, version in enumerate((BASE, TEST_BASE, WHOLE, CUST, PRELOAD)):
            original.add(number, version, "all/cn")
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory, "packages.tsv"))
            original.save(path)
            saved = Index.load(path)
        self.assertEqual(list(saved), list(original))
        uploads = list(saved)
        self.assertEqual(list(saved.releases()), [uploads[0], *uploads[3:]])
        self.assertEqual(len(saved), 5)

    def test_vendor_country_comes_from_the_file_name(self):
        names = {
            CUST_FILE: "all/cn",
            "update_full_preload_PNM-N49_def_spcseas_R203.zip": "def/spcseas",
            "update_full_cust_.zip": "",
            "update_full_base.zip": "",
        }
        for name, expected in names.items():
            with self.subTest(name=name):
                self.assertEqual(vendor_country(name), expected)


class ScanTest(unittest.TestCase):
    def test_new_packages_are_added_and_the_next_scan_starts_after_the_last(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        cdn.put(100, BASE)
        cdn.put(103, CUST, CUST_FILE, "cust")
        cdn.put(135, PRELOAD, "update_full_preload_MTN-AN80_all_cn_R103.zip", "preload")
        self.assertEqual(
            run(cdn, cursor), [(100, BASE, ""), (103, CUST, "all/cn"), (135, PRELOAD, "all/cn")]
        )
        self.assertEqual(cursor, Cursor(136, []))

    def test_test_bases_and_whole_packages_are_added_too(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        cdn.put(100, TEST_BASE)
        content = whole_package(BASE, CUST, PRELOAD)
        cdn.put(101, BASE, role="combine", content=content)
        cdn.put(102, BASE, "update_full_combine.zip", content=content)
        self.assertEqual(
            run(cdn, cursor), [(100, TEST_BASE, ""), (101, WHOLE, ""), (102, WHOLE, "")]
        )

    def test_other_packages_only_move_the_cursor(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        cdn.put(101, BASE, kind="increment")
        cdn.put(102, BASE, role="dcota")
        cdn.put(103, "LightUpdate-OTA 26.8.0.116")
        cdn.put(104, BASE, stored=False)
        self.assertEqual(run(cdn, cursor), [])
        self.assertEqual(cursor, Cursor(105, []))

    def test_a_package_that_arrives_after_later_ones_is_found_by_the_next_scan(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        cdn.put(103, CUST, CUST_FILE, "cust")
        run(cdn, cursor)
        cdn.put(101, BASE)
        self.assertIn((101, BASE, ""), run(cdn, cursor))
        self.assertEqual(cursor, Cursor(104, []))

    def test_the_cursor_never_moves_back(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        cdn.put(95, BASE)
        run(cdn, cursor)
        self.assertEqual(cursor, Cursor(100, []))

    def test_the_frontier_counts_from_the_last_package(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        for id in (130, 165, 200):
            cdn.put(id, BASE)
        self.assertEqual(len(run(cdn, cursor)), 3)

    def test_the_scan_ends_at_a_long_stretch_of_free_ids(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        cdn.put(130, BASE)
        cdn.put(300, BASE)
        run(cdn, cursor)
        self.assertEqual(cursor.next, 131)
        self.assertLess(max(cdn.asked), 200)

    def test_an_unanswered_id_is_asked_again_next_time(self):
        cdn, cursor = FakeCdn(silent={101, 120}), Cursor(100, [50])
        cdn.put(101, BASE)
        cdn.put(110, BASE)
        run(cdn, cursor)
        self.assertEqual(cursor, Cursor(111, [101]))  # 120 comes after the last package anyway
        cdn.silent = set()
        self.assertIn((101, BASE, ""), run(cdn, cursor))
        self.assertEqual(cursor, Cursor(111, []))

    def test_a_package_whose_archive_is_silent_or_damaged_is_tried_again(self):
        cdn, cursor = FakeCdn(), Cursor(100, [])
        for id in (100, 101, 102):
            cdn.put(id, BASE)
        cdn.silent_archives = {100}
        name = "v101/f1/full/update_full_base.zip"
        archive = bytearray(cdn.files[name])
        archive[41] = 0xFF  # the first byte of the compressed text, now of no valid kind
        cdn.files[name] = bytes(archive)
        self.assertEqual(run(cdn, cursor), [(102, BASE, "")])
        self.assertEqual(cursor, Cursor(103, [100, 101]))

    def test_a_lost_connection_ends_the_scan_without_losing_ids(self):
        cdn, cursor = FakeCdn(), Cursor(100, [50])
        cdn.put(105, BASE)
        cdn.put(115, BASE)
        answer = cdn.get

        def lost(url: str, *window: int) -> Reply:
            if int(re.search(r"/v(\d+)/", url)[1]) >= 107:
                raise GaveUp("no answer for a long time")
            return answer(url, *window)

        cdn.get = lost
        with self.assertRaises(GaveUp):
            run(cdn, cursor)
        self.assertEqual(cursor, Cursor(106, []))
        cdn.get = answer
        self.assertIn((115, BASE, ""), run(cdn, cursor))

    def test_every_failure_is_reported_with_its_reason(self):
        cdn = FakeCdn(silent={50, 120})
        cdn.put(101, BASE)
        cdn.files["v101/f1/full/filelist.xml"] = b"<root><files><file><spath>a.zip</spath><size>x"
        cdn.put(110, BASE)
        with mock.patch.multiple(index, FRONTIER=40, BATCH=10, OVERLAP=10):
            failed = scan(cdn, Index(), Cursor(100, [50]))
        self.assertEqual(list(failed), [50, 101, 120])
        self.assertIn("/v50/", str(failed[50]))
        self.assertIn("not a file list", str(failed[101]))

    def test_an_interrupted_scan_keeps_what_it_has(self):
        cdn, cursor, found = FakeCdn(), Cursor(100, []), Index()
        cdn.put(105, BASE)
        answer = cdn.get

        def interrupted(url: str, *window: int) -> Reply:
            if "/v117/" in url:
                raise KeyboardInterrupt
            return answer(url, *window)

        cdn.get = interrupted
        limits = mock.patch.multiple(index, FRONTIER=40, BATCH=10, OVERLAP=10)
        with limits, self.assertRaises(KeyboardInterrupt):
            scan(cdn, found, cursor)
        self.assertEqual((len(found), cursor), (1, Cursor(106, [])))

    def test_the_cursor_survives_saving(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory, "scan.json"))
            cursor = Cursor(12, [3, 4], "2026-12-28")
            cursor.save(path)
            self.assertEqual(
                Path(path).read_text(),
                '{"next": 12, "retry": [3, 4], "checked": "2026-12-28", "behind": false}\n',
            )
            self.assertEqual(Cursor.load(path), cursor)


if __name__ == "__main__":
    unittest.main()
