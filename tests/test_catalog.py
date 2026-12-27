import io
import json
import os
import tempfile
import unittest
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

from honorfw import catalog, files
from honorfw.api import KeysRefused, State
from honorfw.cdn import Package
from honorfw.devices import REGIONS, Devices, FirmwareName
from honorfw.http import GaveUp, Reply, Unanswered
from honorfw.index import Index
from honorfw.match import Lane, Record

DEVICES = [
    {"name": "Magic7 Pro", "series": "Magic", "models": {"PTP-N49": "PTP-N49"}},
    {"name": "Magic8", "series": "Magic", "models": {"BKQ-N49": "BKQ-NX9"}},
    {"name": "X9d", "series": "X", "models": {"MTN-N21": "MTN-NX1"}},
    {"name": "X70", "series": "X", "models": {"MTN-AN80": "MTN-AN80"}},
    {"name": "X80i", "series": "X", "models": {"XEI-AN00": "XEI-AN00"}},
    {"name": "X70 Pro Max", "series": "X", "models": {"MTN-AN90": "MTN-AN90"}},
]
SHA256 = "ab" * 32


def record(build: str, first_id: int = 100) -> Record:
    """A confirmed build such as "PTP-N49 11.0.0.129(C431E5R2P1)"."""
    model, _, rest = build.partition(" ")
    variant = rest.rpartition("R")[2].partition("P")[0]
    state = State("", "", f"{model}-PRELOAD 11.0.0.1(C431R{variant})")
    return Record(build, (first_id, first_id + 1, first_id + 2), state)


class FakePackages:
    """Every package is there, except the dead ones."""

    silent = ["package 7"]

    def __init__(self, dead: dict[int, Exception] | None = None) -> None:
        self.dead = dead or {}

    def files(self, ids: tuple[int, ...]) -> dict[int, list]:
        for number in ids:
            if number in self.dead:
                raise self.dead[number]
        named = zip(ids, catalog.ROLES)
        return {number: [f"{role}.zip", number * 10, SHA256] for number, role in named}

    def release(self, base: int) -> tuple[int, str]:
        return 17, "2026-11-01"


def publish(confirmed, packages=None, uploads=(), last=None):
    problems = defaultdict(list)
    packages = packages or FakePackages()
    made = catalog.publish(
        confirmed, Devices(DEVICES), packages, Counter(uploads), last or {}, problems
    )
    return made, dict(problems)


class PublishTest(unittest.TestCase):
    def test_shape(self):
        made, problems = publish(
            {("BKQ-N49", "C431", "R2"): record("BKQ-N49 11.0.0.112(SP6C431E5R2P1)")}
        )
        build = {
            "model": "BKQ-N49",
            "label": "BKQ-NX9",
            "variant": "R2",
            "version": "11.0.0.112(SP6)",
            "build": "C431E5R2P1",
            "android": 17,
            "patch": "2026-11-01",
            "files": [100, 101, 102],
        }
        region = {"code": "C431", "name": "Europe", "builds": [build]}
        files = {
            "100": ["base.zip", 1000, SHA256],
            "101": ["cust.zip", 1010, SHA256],
            "102": ["preload.zip", 1020, SHA256],
        }
        series = {"name": "Magic", "models": [{"name": "Magic8", "regions": [region]}]}
        self.assertEqual(made, {"files": files, "series": [series]})
        self.assertEqual(problems, {})

    def test_series_models_and_regions_are_in_picker_order(self):
        places = [
            ("MTN-N21", "C431"),
            ("MTN-AN90", "C00"),
            ("MTN-AN80", "C00"),
            ("XEI-AN00", "C00"),
            ("PTP-N49", "C431"),
            ("PTP-N49", "C430"),
            ("PTP-N49", "C69"),
            ("BKQ-N49", "C185"),
        ]
        made, _ = publish(
            {(*place, "R2"): record(f"{place[0]} 11.0.0.1({place[1]}E1R2P1)") for place in places}
        )
        order = [
            (series["name"], model["name"])
            for series in made["series"]
            for model in series["models"]
        ]
        self.assertEqual(
            order,
            [
                ("Magic", "Magic8"),
                ("Magic", "Magic7 Pro"),
                ("X", "X80i"),
                ("X", "X70"),
                ("X", "X70 Pro Max"),
                ("X", "X9d"),
            ],
        )
        regions = made["series"][0]["models"][1]["regions"]
        self.assertEqual(
            [(region["code"], region["name"]) for region in regions],
            [entry for entry in REGIONS.items() if entry[0] in ("C431", "C430", "C69")],
        )

    def test_every_tag_of_a_region_stands_for_itself_with_the_newest_first(self):
        versions = {"C00": "8.0.0.9", "CHNC00": "7.0.0.9", "CNC00": "10.0.0.1", "C01": "11.0.0.1"}
        made, _ = publish(
            {
                ("MTN-AN80", tag, "R2"): record(f"MTN-AN80 {version}({tag}E1R2P1)")
                for tag, version in versions.items()
            }
        )
        regions = made["series"][0]["models"][0]["regions"]
        self.assertEqual(
            [(region["code"], region["name"]) for region in regions],
            [
                ("CNC00", "China"),
                ("C00", "China"),
                ("CHNC00", "China"),
                ("C01", REGIONS["C01"]),
            ],
        )
        for region in regions:
            self.assertTrue(region["builds"][0]["build"].startswith(f"{region['code']}E"))

    def test_default_is_newest_then_most_common_then_lowest_variant(self):
        found = {
            "R1": "11.0.0.112(C431E1R1P1)",
            "R2": "11.0.0.112(SP6C431E1R2P1)",
            "R103": "11.0.0.112(SP6C431E1R103P1)",
            "R20": "11.0.0.112(SP6C431E1R20P1)",
            "R3": "11.0.0.99(C431E1R3P1)",
        }
        made, _ = publish(
            {("PTP-N49", "C431", name): record(f"PTP-N49 {text}") for name, text in found.items()},
            uploads={("PTP-N49", "C431", "R103"): 5, ("PTP-N49", "C431", "R3"): 9},
        )
        order = [build["variant"] for _, _, build in catalog.builds(made)]
        self.assertEqual(order, ["R103", "R2", "R20", "R1", "R3"])

    def test_unnamed_models_and_regions_are_reported_not_published(self):
        made, problems = publish(
            {
                ("NEW-N01", "C431", "R2"): record("NEW-N01 11.0.0.1(C431E1R2P1)"),
                ("PTP-N49", "C999", "R2"): record("PTP-N49 11.0.0.1(C999E1R2P1)"),
            }
        )
        self.assertEqual((made["files"], made["series"]), ({}, []))
        self.assertEqual(
            problems,
            {
                "the model has no name": ["NEW-N01 C431"],
                "region C999 has no name": ["PTP-N49 C999"],
            },
        )

    def test_a_series_that_does_not_exist_is_reported(self):
        devices = Devices([{"name": "GT", "series": "Gt", "models": {"PTP-N49": "PTP-N49"}}])
        with mock.patch(f"{__name__}.Devices", return_value=devices):
            _, problems = publish(
                {("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")}
            )
        self.assertEqual(problems, {"unknown series 'Gt'": ["PTP-N49 C431"]})

    def test_a_build_with_a_dead_file_is_reported_not_published(self):
        made, problems = publish(
            {("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")},
            FakePackages({101: ValueError("gone")}),
        )
        self.assertEqual((made["files"], made["series"]), ({}, []))
        place = ["PTP-N49 C431 R2"]
        self.assertEqual(problems, {"gone": place, "left off the page": place})

    def test_the_last_build_stays_when_the_new_one_cannot_be_checked(self):
        place = ("PTP-N49", "C431", "R2")
        last, _ = publish({place: record("PTP-N49 11.0.0.1(C431E1R2P1)", 100)})
        made, problems = publish(
            {place: record("PTP-N49 11.0.0.2(C431E1R2P1)", 200)},
            FakePackages({202: Unanswered("timeout")}),
            last=last,
        )
        self.assertEqual(made, last)
        self.assertEqual(problems, {catalog.NO_ANSWER: ["PTP-N49 C431 R2"]})

    def test_the_last_build_also_stays_when_the_variant_has_changed(self):
        last, _ = publish({("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)", 100)})
        made, _ = publish(
            {
                ("PTP-N49", "C431", "R3"): record("PTP-N49 11.0.0.2(C431E1R3P1)", 200),
                ("PTP-N49", "C431", "R4"): record("PTP-N49 11.0.0.2(C431E1R4P1)", 200),
            },
            FakePackages({200: Unanswered("timeout")}),
            last=last,
        )
        self.assertEqual(made, last)

    def test_a_replaced_build_does_not_come_back_for_another_variant(self):
        last, _ = publish({("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)", 100)})
        made, _ = publish(
            {
                ("PTP-N49", "C431", "R3"): record("PTP-N49 11.0.0.2(C431E1R3P1)", 200),
                ("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.2(C431E1R2P1)", 300),
            },
            FakePackages({200: Unanswered("timeout")}),
            last=last,
        )
        self.assertEqual([build["files"][0] for _, _, build in catalog.builds(made)], [300])

    def test_the_build_of_another_phone_never_stands_in(self):
        others = [("PTP-N49", "C430"), ("PTP-N49", "CHNC431"), ("BKQ-N49", "C431")]
        last, _ = publish(
            {(*place, "R2"): record(f"{place[0]} 11.0.0.1({place[1]}E1R2P1)") for place in others}
        )
        made, problems = publish(
            {("PTP-N49", "C431", "R3"): record("PTP-N49 11.0.0.2(C431E1R3P1)", 200)},
            FakePackages({200: Unanswered("timeout")}),
            last=last,
        )
        self.assertEqual(made["series"], [])
        self.assertEqual(problems["left off the page"], ["PTP-N49 C431 R3"])

    def test_a_lost_connection_ends_the_run(self):
        with self.assertRaises(GaveUp):
            publish(
                {("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")},
                FakePackages({100: GaveUp("gave up")}),
            )


class NamingTest(unittest.TestCase):
    def name(self, official: FirmwareName) -> tuple[Devices, list[str], dict]:
        phones, problems = Devices([]), defaultdict(list)
        confirmed = {
            ("NEW-N01", region, "R2"): record(f"NEW-N01 11.0.0.1({region}E1R2P1)")
            for region in ("C431", "C900")
        }
        with (
            mock.patch.object(catalog, "fetch_package"),
            mock.patch.object(catalog, "read_names", return_value={"NEW-N01": official}),
        ):
            named = catalog._name_new_phones(mock.Mock(), confirmed, phones, problems)
        return phones, named, dict(problems)

    def test_a_new_phone_gets_the_name_in_its_firmware(self):
        phones, named, problems = self.name(FirmwareName("NEW-NX1", "HONOR Magic9", {}))
        self.assertEqual(named, ["Magic9 (NEW-N01 C431)", "Magic9 (NEW-N01 C900)"])
        self.assertEqual(phones.find("NEW-N01", "C900").label, "NEW-NX1")
        self.assertEqual(problems, {})

    def test_a_region_without_an_english_name_does_not_stop_the_others(self):
        official = FirmwareName("NEW-NX1", "荣耀新词", {"C431": "HONOR Magic9"})
        phones, named, problems = self.name(official)
        self.assertEqual(named, ["Magic9 (NEW-N01 C431)"])
        self.assertIsNone(phones.find("NEW-N01", "C900"))
        self.assertEqual(problems, {"no English for 荣耀新词": ["NEW-N01 C900"]})

    def test_a_known_phone_is_left_alone(self):
        confirmed = {("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")}
        with mock.patch.object(catalog, "fetch_package") as fetch_package:
            catalog._name_new_phones(mock.Mock(), confirmed, Devices(DEVICES), defaultdict(list))
        fetch_package.assert_not_called()

    def test_a_region_without_a_label_is_not_worth_the_trouble(self):
        confirmed = {("NEW-N01", "C999", "R2"): record("NEW-N01 11.0.0.1(C999E1R2P1)")}
        with mock.patch.object(catalog, "fetch_package") as fetch_package:
            catalog._name_new_phones(mock.Mock(), confirmed, Devices([]), defaultdict(list))
        fetch_package.assert_not_called()

    def test_a_lost_connection_ends_the_run(self):
        confirmed = {("NEW-N01", "C431", "R2"): record("NEW-N01 11.0.0.1(C431E1R2P1)")}
        with (
            mock.patch.object(catalog, "fetch_package", side_effect=GaveUp("gave up")),
            self.assertRaises(GaveUp),
        ):
            catalog._name_new_phones(mock.Mock(), confirmed, Devices([]), defaultdict(list))

    def test_a_codename_is_no_name(self):
        phones, named, problems = self.name(FirmwareName("NEW-NX1", "", {}))
        self.assertIsNone(phones.find("NEW-N01", "C431"))
        self.assertEqual((named, problems), ([], {}))  # publishing reports the model


class UploadsTest(unittest.TestCase):
    def test_variants_are_counted_for_every_tag_of_its_own(self):
        index = Index()
        for number, tag in enumerate(("C00", "C00", "CHNC00")):
            index.add(number, f"MTN-AN80-PRELOAD 11.0.0.{number}({tag}R2)", "all/cn")
        counted = catalog._uploads(index)
        self.assertEqual(counted["MTN-AN80", "C00", "R2"], 2)
        self.assertEqual(counted["MTN-AN80", "CHNC00", "R2"], 1)


class NewestTest(unittest.TestCase):
    def test_the_newer_version_wins_whatever_its_ids(self):
        old = record("ELZ-AN10 7.0.0.9(C00E1R6P1)", 700)
        new = record("ELZ-AN10 8.0.0.7(C00E1R6P1)", 500)
        lanes = [
            (Lane("ELZ-AN10", "C00", "all/cn", "R5"), new),
            (Lane("ELZ-AN10", "C00", "all/cn", "R6"), old),
        ]
        for order in lanes, lanes[::-1]:
            found = catalog.newest(dict(order))
            self.assertEqual(list(found), [("ELZ-AN10", "C00", "R6")])
            self.assertIs(found["ELZ-AN10", "C00", "R6"][1], new)

    def test_different_tags_are_different_places(self):
        lanes = {
            Lane("ELZ-AN10", tag, "all/cn", "R6"): record(f"ELZ-AN10 8.0.0.7({tag}E1R6P1)")
            for tag in ("C00", "CHNC00", "CNC00")
        }
        self.assertEqual(
            sorted(catalog.newest(lanes)),
            [("ELZ-AN10", tag, "R6") for tag in ("C00", "CHNC00", "CNC00")],
        )

    def test_the_variant_is_that_of_the_files(self):
        moved = record("LGN-AN10S 9.0.0.236(C00E214R102P1)")
        found = catalog.newest({Lane("LGN-AN10S", "C00", "all/cn", "R101"): moved})
        self.assertEqual(list(found), [("LGN-AN10S", "C00", "R102")])

    def test_lanes_without_a_build_are_left_out(self):
        self.assertEqual(catalog.newest({Lane("PTP-N49", "C431", "def/eea", "R2"): Record()}), {})


class FakeServer:
    """Has every file that the fake packages have, except deleted ones, and may stay silent."""

    def __init__(self, gone: tuple[int, ...] = (), silent: tuple[int, ...] = ()) -> None:
        self.gone, self.silent = gone, silent
        self.asked: list[int] = []

    def get(self, url: str, first: int, last: int) -> Reply:
        number = int(url.split("/v")[1].split("/")[0])
        self.asked.append(number)
        if number in self.silent:
            raise Unanswered("timeout")
        if number in self.gone:
            return Reply(404, {}, b"")
        return Reply(206, {"Content-Range": f"bytes {first}-{last}/{number * 10}"}, b"P")


class PublishedFilesTest(unittest.TestCase):
    """What is on the page already has to be on HONOR's server still."""

    PLACE = ("PTP-N49", "C431", "R2")
    OLD = record("PTP-N49 11.0.0.1(C431E1R2P1)", 100)
    NEW = record("PTP-N49 11.0.0.2(C431E1R2P1)", 200)

    def setUp(self):
        self.last, _ = publish({self.PLACE: self.OLD})

    def run_again(self, newest: Record, server: FakeServer) -> tuple[dict, dict, list[str]]:
        roles = dict(zip(newest.ids, catalog.ROLES))
        packages = catalog.Packages(server, self.last)
        with (
            mock.patch.object(catalog, "fetch_package") as fetch_package,
            mock.patch.object(catalog, "Payload"),
            mock.patch.object(catalog, "android_release", return_value=(17, "2026-11-01")),
        ):
            fetch_package.side_effect = lambda client, number: Package(
                number, roles[number], True, f"{roles[number]}.zip", number * 10, SHA256
            )
            made, problems = publish({self.PLACE: newest}, packages, last=self.last)
        self.looked_up = [call.args[1] for call in fetch_package.call_args_list]
        return made, problems, packages.silent

    def test_known_files_are_asked_for_once_and_not_looked_up(self):
        server = FakeServer()
        self.assertEqual(self.run_again(self.OLD, server), (self.last, {}, []))
        self.assertEqual((server.asked, self.looked_up), ([100, 101, 102], []))

    def test_a_build_leaves_the_page_when_a_file_is_gone(self):
        made, problems, _ = self.run_again(self.OLD, FakeServer(gone=(101,)))
        self.assertEqual((made["files"], made["series"]), ({}, []))
        self.assertEqual(
            problems,
            {
                "the file of package 101 is gone": ["PTP-N49 C431 R2"],
                "left off the page": ["PTP-N49 C431 R2"],
            },
        )

    def test_the_last_build_stands_in_only_while_it_is_complete(self):
        made, problems, _ = self.run_again(self.NEW, FakeServer(gone=(202,)))
        self.assertEqual(made, self.last)
        self.assertEqual(problems, {"the file of package 202 is gone": ["PTP-N49 C431 R2"]})
        made, problems, _ = self.run_again(self.NEW, FakeServer(gone=(202, 100)))
        self.assertEqual((made["files"], made["series"]), ({}, []))
        self.assertEqual(problems["left off the page"], ["PTP-N49 C431 R2"])

    def test_silence_removes_nothing(self):
        for newest in self.OLD, self.NEW:
            server = FakeServer(silent=(101, 102, 201))
            made, _, silent = self.run_again(newest, server)
            self.assertEqual(made, self.last)
            self.assertEqual(silent, ["package 101", "package 102"])
            self.assertEqual(server.asked.count(101), 1)


class PackagesTest(unittest.TestCase):
    def setUp(self):
        self.package = Package(7, "base", True, "update_full_base.zip", 5, SHA256)
        self.client = mock.Mock()
        self.client.get.return_value = Reply(206, {"Content-Range": "bytes 0-0/5"}, b"P")
        patch = mock.patch.object(catalog, "fetch_package", return_value=self.package)
        self.fetch_package = patch.start()
        self.addCleanup(patch.stop)
        self.packages = catalog.Packages(self.client, {})

    def test_a_new_package_is_looked_up_once(self):
        for _ in range(2):
            self.assertEqual(self.packages.files([7]), {7: ["update_full_base.zip", 5, SHA256]})
        self.fetch_package.assert_called_once_with(self.client, 7)

    def test_only_full_packages_of_the_right_role_count(self):
        for package in replace(self.package, full=False), replace(self.package, role="cust"), None:
            self.fetch_package.return_value = package
            with (
                self.subTest(package),
                self.assertRaisesRegex(ValueError, "no full base package 7"),
            ):
                self.packages.files([7])

    def test_a_file_without_name_size_or_checksum_is_incomplete(self):
        for gap in {"name": ""}, {"size": 0}, {"sha256": ""}:
            self.fetch_package.return_value = replace(self.package, **gap)
            with self.subTest(gap), self.assertRaisesRegex(ValueError, "package 7 is incomplete"):
                self.packages.files([7])

    def test_a_new_file_has_to_be_there_in_full(self):
        self.client.get.return_value = Reply(206, {"Content-Range": "bytes 0-0/4"}, b"P")
        with self.assertRaisesRegex(ValueError, "package 7 is gone"):
            self.packages.files([7])

    def test_a_new_file_does_not_count_until_there_is_an_answer(self):
        self.client.get.side_effect = Unanswered("timeout")
        for _ in range(2):
            with self.assertRaises(Unanswered):
                self.packages.files([7])
        self.assertEqual(self.packages.silent, [])

    def test_a_lost_connection_is_more_than_silence(self):
        last, _ = publish({("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")})
        self.client.get.side_effect = GaveUp("gave up")
        with self.assertRaises(GaveUp):
            catalog.Packages(self.client, last).files([100])


class UpdateTest(unittest.TestCase):
    """A whole run in a directory of its own, with HONOR's side replaced."""

    MODELS = ("BAD-N01", "NEW-N01", "PTP-N49", "SIL-N01", "SIL-NXX", "TAG-560")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(folder.name)
        Path("data").mkdir()
        Path("docs/data").mkdir(parents=True)
        lines = (
            f"{number}\t{model}-PRELOAD 11.0.0.1(C431R2)\tdef/eea\n"
            for number, model in enumerate(self.MODELS, 1)
        )
        others = "7\tPTP-LGRP2-OVS 11.0.0.1\t\n8\tDEM-N01-PRELOAD 11.0.0.1(C735R2)\tdemo/cn\n"
        Path(catalog.PACKAGES).write_text("".join(lines) + others)
        Path(catalog.SCAN).write_text('{"next": 9, "retry": []}')
        Path(catalog.LANES).write_text("{}")
        Path(catalog.DEVICES).write_text(json.dumps(DEVICES))
        names = {"NEW-N01": FirmwareName("NEW-NX1", "荣耀Magic9", {})}
        for target, replacement in {
            "scan": self.scan,
            "read_names": lambda client, base, models: names,
            "fetch_package": lambda client, number: number,
            "Packages": lambda client, last: FakePackages(),
            "match.refresh_all": self.refresh_all,
        }.items():
            self.replace(target, replacement)

    def replace(self, target: str, replacement: object) -> None:
        patch = mock.patch(f"honorfw.catalog.{target}", replacement)
        patch.start()
        self.addCleanup(patch.stop)

    def update(self) -> str:
        with redirect_stdout(io.StringIO()):
            return catalog.update(mock.Mock(), mock.Mock(), catalog.load())

    def scan(self, client, index, cursor):
        index.add(9, "PTP-N49-PRELOAD 11.0.0.2(C430R2)", "opr/eea")
        cursor.next, cursor.retry = 12, [10]
        return {10: Unanswered("timeout"), 12: ValueError("a strange file list")}

    def refresh_all(self, server, index, records, wanted):
        silent = {}
        for lane in wanted:
            if lane.model == "BAD-N01":
                raise ValueError("a surprise")
            if lane.model == "SIL-N01":
                silent[lane] = "HTTP 500"
            elif lane.tag == "C431":
                first_id = {"NEW-N01": 100, "PTP-N49": 200}[lane.model]
                records[lane] = record(f"{lane.model} 11.0.0.1(C431E1R2P1)", first_id)
        return silent

    def test_trouble_with_one_model_is_reported_and_the_rest_is_published(self):
        summary = self.update()
        published = [(name, build["label"]) for name, _, build in catalog.builds(catalog.load())]
        self.assertEqual(published, [("Magic9", "NEW-NX1"), ("Magic7 Pro", "PTP-N49")])
        self.assertEqual(
            summary.splitlines(),
            [
                "- 1 new packages, up to id 11",
                "- 2 builds published, 2 of them new",
                "- named from firmware: Magic9 (NEW-N01 C431)",
                "- not on the page: without a name (BAD-N01 C431), Magic7 Pro (PTP-N49 C430), "
                "without a name (SIL-N01 C431)",
                "- not asked about: SIL-NXX",
                f"- {catalog.NO_ANSWER}: package 10, package 7",
                "- a strange file list: package 12",
                "- a surprise: BAD-N01",
                f"- {catalog.NO_ANSWER} (HTTP 500): SIL-N01 C431 R2",
            ],
        )

    def test_everything_found_is_saved(self):
        written = []
        with mock.patch.object(files, "write", side_effect=files.write) as write:
            self.update()
        written = [call.args[0] for call in write.call_args_list]
        self.assertEqual(
            written,
            [catalog.PACKAGES, catalog.SCAN, catalog.LANES, catalog.DEVICES, catalog.CATALOG],
        )
        self.assertIn("9\tPTP-N49-PRELOAD 11.0.0.2(C430R2)", Path(catalog.PACKAGES).read_text())
        self.assertEqual(Path(catalog.SCAN).read_text(), '{"next": 12, "retry": [10]}\n')
        self.assertIn("PTP-N49 C431 def/eea R2", Path(catalog.LANES).read_text())
        self.assertIn("NEW-NX1", Path(catalog.DEVICES).read_text())

    def test_an_unchanged_catalog_is_not_written_again(self):
        self.update()
        with mock.patch.object(files, "write", side_effect=files.write) as write:
            self.update()
        self.assertNotIn(catalog.CATALOG, [call.args[0] for call in write.call_args_list])

    def test_each_place_is_reported_once(self):
        self.replace(
            "newest", lambda records: {("OLD-N01", "C431", v): (None, record("x")) for v in "12"}
        )
        self.assertIn("- the model has no name: OLD-N01 C431\n", self.update() + "\n")

    def test_the_run_ends_without_touching_the_page_when_going_on_is_hopeless(self):
        self.update()
        page = Path(catalog.CATALOG).read_text()
        Path(catalog.LANES).write_text("{}")

        def lose_connection(server, index, records, wanted):
            self.refresh_all(
                server, index, records, [lane for lane in wanted if "NEW" in lane.model]
            )
            if wanted[0].model == "PTP-N49":
                raise problem
            return {}

        for problem in GaveUp("gave up"), KeysRefused("no"):
            Path(catalog.SCAN).write_text('{"next": 9, "retry": []}')
            with (
                self.subTest(problem=problem),
                mock.patch("honorfw.catalog.match.refresh_all", lose_connection),
                self.assertRaises(type(problem)),
            ):
                self.update()
            self.assertIn('"next": 12', Path(catalog.SCAN).read_text())
            self.assertIn("NEW-N01 C431 def/eea R2", Path(catalog.LANES).read_text())
            self.assertEqual(Path(catalog.CATALOG).read_text(), page)

    def test_a_connection_lost_during_the_search_ends_the_run_too(self):
        def lose_connection(client, index, cursor):
            self.scan(client, index, cursor)
            raise GaveUp("gave up")

        self.replace("scan", lose_connection)
        with self.assertRaises(GaveUp):
            self.update()
        self.assertIn("9\tPTP-N49-PRELOAD 11.0.0.2(C430R2)", Path(catalog.PACKAGES).read_text())
        self.assertIn('"next": 12', Path(catalog.SCAN).read_text())
        self.assertEqual(Path(catalog.LANES).read_text(), "{}")

    def test_a_run_without_a_single_answer_fails(self):
        def only_nonsense(server, index, records, wanted):
            if wanted[0].model == "BAD-N01":
                raise ValueError("a surprise")
            return dict.fromkeys(wanted, "no verdict")

        self.replace("match.refresh_all", only_nonsense)
        with self.assertRaisesRegex(Unanswered, "a surprise; .*no verdict"):
            self.update()
        self.assertFalse(Path(catalog.CATALOG).exists())


if __name__ == "__main__":
    unittest.main()
