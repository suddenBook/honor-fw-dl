import io
import json
import os
import tempfile
import unittest
import zipfile
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from honorfw import catalog, files
from honorfw.api import KeysRefused, Offer, Refusal, State
from honorfw.cdn import Package
from honorfw.devices import REGIONS, Devices, FirmwareName
from honorfw.http import GaveUp, Reply, Unanswered
from honorfw.index import Index
from honorfw.match import Lane, Record
from tests import test_cli
from tests.test_payload import RAW, Firmware, image, properties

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

    def test_a_phone_without_a_released_preload_has_two_files(self):
        new = replace(record("PTP-N49 11.0.0.1(C431E1R2P1)"), ids=(100, 101, None))
        made, problems = publish({("PTP-N49", "C431", "R2"): new})
        [(_, _, build)] = catalog.builds(made)
        self.assertEqual((build["variant"], build["files"]), ("R2", [100, 101]))
        self.assertEqual(list(made["files"]), ["100", "101"])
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

    def test_demo_units_and_company_editions_follow_the_regions(self):
        tags = "GDAC01", "ENTC217", "C01", "ENTC185", "C735", "C00", "ENTC227"
        made, problems = publish(
            {
                ("MTN-AN80", tag, "R2"): record(f"MTN-AN80 11.0.0.{number}({tag}E1R2P1)", number)
                for number, tag in enumerate(tags, 100)
            }
        )
        regions = made["series"][0]["models"][0]["regions"]
        self.assertEqual(
            [(region["code"], region["name"], region.get("edition")) for region in regions],
            [
                ("C00", "China", None),
                ("C01", "China, China Mobile", None),
                ("C735", "China, demo unit", "demo"),
                ("ENTC185", "China, company edition", "company"),
                ("ENTC217", "China, company edition", "company"),
                ("ENTC227", "China, SF Express", "company"),
                ("GDAC01", "China, China Mobile GoTone", "company"),
            ],
        )
        self.assertEqual(problems, {})

    def test_all_editions_of_a_phone_go_by_its_name_in_the_shops(self):
        devices = Devices([{"name": "700", "series": "Number", "models": {"FAA-AN00@C00": "FAA"}}])
        with mock.patch(f"{__name__}.Devices", return_value=devices):
            made, problems = publish(
                {
                    ("FAA-AN00", tag, "R2"): record(f"FAA-AN00 11.0.0.1({tag}E1R2P1)")
                    for tag in ("C00", "C735", "ENTC217")
                }
            )
        self.assertEqual([name for name, _, _ in catalog.builds(made)], ["700"] * 3)
        self.assertEqual(problems, {})

    def test_a_company_that_nobody_has_looked_at_is_reported(self):
        made, problems = publish(
            {("MTN-AN80", "ENTC999", "R2"): record("MTN-AN80 11.0.0.1(ENTC999E1R2P1)")}
        )
        [(name, region, _)] = catalog.builds(made)
        self.assertEqual((name, region["name"]), ("X70", "China, company edition"))
        self.assertEqual(problems, {"company without a name": ["ENTC999 (MTN-AN80, package 101)"]})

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

    def test_whatever_has_no_name_is_reported_and_goes_by_its_number(self):
        made, problems = publish(
            {
                ("NEW-N01", "C431", "R2"): record("NEW-N01 11.0.0.1(C431E1R2P1)", 100),
                ("PTP-N49", "C999", "R2"): record("PTP-N49 11.0.0.1(C999E1R2P1)", 200),
                ("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)", 300),
            }
        )
        shown = [(name, region["code"], region["name"]) for name, region, _ in catalog.builds(made)]
        self.assertEqual(
            shown,
            [
                ("Magic7 Pro", "C431", "Europe"),
                ("Magic7 Pro", "C999", "Other region"),
                ("NEW-N01", "C431", "Europe"),
            ],
        )
        self.assertEqual([series["name"] for series in made["series"]], ["Magic", "Other"])
        self.assertEqual(
            problems,
            {"phone without a name": ["NEW-N01 C431"], "region without a name": ["C999"]},
        )

    def test_a_series_that_does_not_exist_is_reported(self):
        devices = Devices([{"name": "GT", "series": "Gt", "models": {"PTP-N49": "PTP-N49"}}])
        with mock.patch(f"{__name__}.Devices", return_value=devices):
            made, problems = publish(
                {("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")}
            )
        self.assertEqual([series["name"] for series in made["series"]], ["Other"])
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
    def name(self, official: FirmwareName) -> tuple[Devices, tuple[list[str], dict], dict]:
        phones, problems = Devices([]), defaultdict(list)
        confirmed = {
            ("NEW-N01", region, "R2"): record(f"NEW-N01 11.0.0.1({region}E1R2P1)")
            for region in ("C431", "C900")
        }
        with (
            mock.patch.object(catalog, "fetch_package"),
            mock.patch.object(catalog, "read_names", return_value={"NEW-N01": official}),
        ):
            found = catalog._name_new_phones(mock.Mock(), confirmed, phones, problems)
        return phones, found, dict(problems)

    def test_a_new_phone_gets_the_name_in_its_firmware(self):
        phones, found, problems = self.name(FirmwareName("NEW-NX1", "HONOR Magic9", {}))
        self.assertEqual(found, (["Magic9 (NEW-N01 C431)", "Magic9 (NEW-N01 C900)"], {}))
        self.assertEqual(phones.find("NEW-N01", "C900").label, "NEW-NX1")
        self.assertEqual(problems, {})

    def test_a_name_with_an_unknown_word_only_yields_a_stand_in(self):
        official = FirmwareName("NEW-NX1", "荣耀X90 新词", {"C431": "HONOR Magic9"})
        phones, (named, stand_ins), problems = self.name(official)
        self.assertEqual(named, ["Magic9 (NEW-N01 C431)"])
        self.assertIsNone(phones.find("NEW-N01", "C900"))
        self.assertEqual(stand_ins, {("NEW-N01", "C900"): ("X90 (NEW-N01)", "NEW-NX1")})
        self.assertEqual(problems, {"no English for 荣耀X90 新词": ["NEW-N01 C900"]})

    def test_a_known_phone_is_left_alone(self):
        confirmed = {
            ("PTP-N49", tag, "R2"): record(f"PTP-N49 11.0.0.1({tag}E1R2P1)")
            for tag in ("C431", "DEMC819", "ENTC217")
        }
        with mock.patch.object(catalog, "fetch_package") as fetch_package:
            catalog._name_new_phones(mock.Mock(), confirmed, Devices(DEVICES), defaultdict(list))
        fetch_package.assert_not_called()

    def test_a_lost_connection_ends_the_run(self):
        confirmed = {("NEW-N01", "C431", "R2"): record("NEW-N01 11.0.0.1(C431E1R2P1)")}
        with (
            mock.patch.object(catalog, "fetch_package", side_effect=GaveUp("gave up")),
            self.assertRaises(GaveUp),
        ):
            catalog._name_new_phones(mock.Mock(), confirmed, Devices([]), defaultdict(list))

    def test_all_editions_of_a_new_phone_share_the_name_from_the_shops(self):
        phones, problems = Devices([]), defaultdict(list)
        confirmed = {
            ("NEW-AN00", tag, "R2"): record(f"NEW-AN00 11.0.0.1({tag}E1R2P1)")
            for tag in ("C735", "ENTC217", "C00")
        }
        for text, stand_ins in ("荣耀X90", {}), ("荣耀X90 新词", {("NEW-AN00", "C00")}):
            official = FirmwareName("NEW-AN00", text, {})
            with (
                self.subTest(text),
                mock.patch.object(catalog, "fetch_package"),
                mock.patch.object(
                    catalog, "read_names", return_value={"NEW-AN00": official}
                ) as read,
            ):
                _, found = catalog._name_new_phones(mock.Mock(), confirmed, phones, problems)
                read.assert_called_once()
            self.assertEqual(set(found), set(stand_ins))
            self.assertEqual(phones.find("NEW-AN00", "C00") is None, bool(stand_ins))
            phones = Devices([])

    def test_a_phone_that_is_not_in_the_shops_yet_is_named_for_the_page_only(self):
        phones, problems = Devices([]), defaultdict(list)
        confirmed = {("NEW-AN00", "C735", "R2"): record("NEW-AN00 11.0.0.1(C735E1R2P1)")}
        official = FirmwareName("NEW-AN00", "荣耀X90", {})
        with (
            mock.patch.object(catalog, "fetch_package"),
            mock.patch.object(catalog, "read_names", return_value={"NEW-AN00": official}),
        ):
            found = catalog._name_new_phones(mock.Mock(), confirmed, phones, problems)
        self.assertEqual(found, ([], {("NEW-AN00", "C00"): ("X90", "NEW-AN00")}))
        self.assertIsNone(phones.find("NEW-AN00", "C00"))
        self.assertEqual(problems, {})

    def test_a_codename_is_no_name(self):
        phones, found, problems = self.name(FirmwareName("NEW-NX1", "", {}))
        self.assertIsNone(phones.find("NEW-N01", "C431"))
        self.assertEqual((found, problems), (([], {}), {}))  # publishing reports the phone


class AbsentTest(unittest.TestCase):
    def absent(self, *shown: tuple[str, str]) -> list[str]:
        index = Index()
        for number, tag in enumerate(("C00", "CHNC00", "C01")):
            index.add(number, f"MTN-AN80-CUST 11.0.0.1({tag})", "all/cn")
        return catalog._absent(index, {}, Devices(DEVICES), dict.fromkeys(shown, ""))

    def test_a_phone_without_any_build_for_its_region_is_named(self):
        lines = ["C00", "C01", "CHNC00"]
        self.assertEqual(self.absent(), [f"X70 (MTN-AN80 {tag})" for tag in lines])

    def test_one_firmware_line_of_a_region_is_enough(self):
        self.assertEqual(self.absent(("MTN-AN80", "CHNC00")), ["X70 (MTN-AN80 C01)"])

    def test_a_company_with_the_same_number_does_not_stand_for_a_region(self):
        shown = ("MTN-AN80", "C00"), ("MTN-AN80", "GDAC01")
        self.assertEqual(self.absent(*shown), ["X70 (MTN-AN80 C01)"])

    def test_demo_units_and_company_editions_are_only_counted(self):
        index = Index()
        for number, tag in enumerate(("C735", "ENTC217", "ENTC244")):
            index.add(number, f"MTN-AN80-CUST 11.0.0.1({tag})", "all/cn")
        for shown, count in ((), 3), ((("MTN-AN80", "ENTC217"),), 2):
            absent = catalog._absent(index, {}, Devices(DEVICES), dict.fromkeys(shown, ""))
            self.assertEqual(absent, [f"demo units and company editions ({count})"])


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

    def test_a_released_preload_is_newer_than_none(self):
        complete = record("PTP-N49 11.0.0.1(C431E1R2P1)")
        without = replace(complete, ids=(100, 101, None))
        lanes = [
            (Lane("PTP-N49", "C431", "def/eea", v), r)
            for v, r in (("R2", complete), ("R3", without))
        ]
        for order in lanes, lanes[::-1]:
            [(_, found)] = catalog.newest(dict(order)).values()
            self.assertIs(found, complete)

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


class InClone(unittest.TestCase):
    """A directory of its own with the data files of a clone."""

    def prepare(self, packages: str, next_id: int) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(folder.name)
        Path("data").mkdir()
        Path("docs/data").mkdir(parents=True)
        Path(catalog.PACKAGES).write_text(packages)
        Path(catalog.SCAN).write_text(json.dumps({"next": next_id, "retry": []}))
        Path(catalog.LANES).write_text("{}")
        Path(catalog.DEVICES).write_text(json.dumps(DEVICES))

    def update(self, client: object, server: object) -> str:
        with redirect_stdout(io.StringIO()):
            return catalog.update(client, server, catalog.load())


class NewPhoneTest(InClone):
    """A phone that nobody has heard of, from its first packages to its place on the page.

    Only HONOR's two servers and the file system inside the firmware are replaced.
    """

    STATE = State(
        "FAA-LGRP1-CHN 11.0.0.120(SP8)",
        "FAA-AN00-CUST 11.0.0.115(C00)",
        "FAA-AN00-PRELOAD 11.0.0.2(C00R101)",
    )
    PRODUCT = {
        "hn_oem/FAA-AN00/prop/local.prop": (
            "ro.config.marketing_name=荣耀700\nro.product.model=FAA-AN00\n".encode()
        )
    }

    def setUp(self):
        # How phones for China usually start out is what tells the name of the preload.
        self.prepare("900\tOLD-AN00-PRELOAD 11.0.0.2(C00R101)\tall/cn\n", next_id=1000)
        release = properties(os_version="17", security_patch="2026-12-01")
        firmware = (
            Firmware()
            .add("vbmeta_system", release, (RAW, [(0, 1)]))
            .add("product_h", image(1), (RAW, [(0, 1)]))
            .zip()
        )
        self.cdn = test_cli.FakeServer({})
        base, cust = (
            self.with_version(firmware, self.STATE.base),
            self.with_version(b"", self.STATE.cust),
        )
        self.cdn.add_package(1001, "base", base)
        self.cdn.add_package(1002, "cust", cust, "_FAA-AN00_all_cn")
        product = SimpleNamespace(read=self.PRODUCT.get)
        patch = mock.patch("honorfw.devices.Erofs", return_value=product)
        patch.start()
        self.addCleanup(patch.stop)

    def with_version(self, firmware: bytes, version: str) -> bytes:
        """The ZIP with the entry that names its release."""
        output = io.BytesIO(firmware)
        with zipfile.ZipFile(output, "a") as archive:
            archive.writestr("VERSION.mbn", f"{version}\n")
        return output.getvalue()

    def recovery(self, model: str, vendor_country: str, state: State) -> Offer | Refusal:
        """The update server. It leaves out the preload, which was never uploaded."""
        if (model, vendor_country, state) != ("FAA-AN00", "all/cn", self.STATE):
            return Refusal.UNREGISTERED
        return Offer(state, (1001, 1002, None), "FAA-AN00 11.0.0.120(SP8C00E115R101P2)")

    def test_one_run_finds_matches_names_sorts_and_publishes_it(self):
        summary = self.update(self.cdn, self)
        page = catalog.load()
        [(series, phone, region, build)] = [
            (series["name"], phone["name"], region, build)
            for series in page["series"]
            for phone in series["models"]
            for region in phone["regions"]
            for build in region["builds"]
        ]
        self.assertEqual((series, phone), ("Number", "700"))
        self.assertEqual((region["code"], region["name"]), ("C00", "China"))
        self.assertEqual((build["model"], build["label"]), ("FAA-AN00", "FAA-AN00"))
        self.assertEqual(build["version"], "11.0.0.120(SP8)")
        self.assertEqual((build["android"], build["patch"]), (17, "2026-12-01"))
        self.assertEqual((build["variant"], build["files"]), ("R101", [1001, 1002]))
        self.assertEqual(
            [name for name, _, _ in page["files"].values()],
            ["update_full_base.zip", "update_full_cust_FAA-AN00_all_cn.zip"],
        )
        self.assertEqual(
            summary.splitlines(),
            [
                "- 2 new packages, up to id 1002",
                "- 1 builds published, 1 of them new",
                "- new on the page: 700 (FAA-AN00 C00)",
                "- named from firmware: 700 (FAA-AN00 C00)",
                "- not on the page: without a name (OLD-AN00 C00)",
            ],
        )

    def test_an_unknown_word_in_its_name_does_not_keep_it_away(self):
        path = "hn_oem/FAA-AN00/prop/local.prop"
        text = self.PRODUCT[path].decode().replace("荣耀700", "荣耀700 新词版").encode()
        with mock.patch.dict(self.PRODUCT, {path: text}):
            summary = self.update(self.cdn, self)
        series = catalog.load()["series"]
        shown = [(each["name"], phone["name"]) for each in series for phone in each["models"]]
        self.assertEqual(shown, [("Number", "700 (FAA-AN00)")])
        self.assertIn("- no English for 荣耀700 新词版: FAA-AN00 C00", summary)
        # As soon as the word is known, the phone gets its proper name
        with mock.patch("honorfw.devices.VOCABULARY", (("荣耀", ""), ("新词版", "New Edition"))):
            with mock.patch.dict(self.PRODUCT, {path: text}):
                self.update(self.cdn, self)
        self.assertEqual(catalog.load()["series"][0]["models"][0]["name"], "700 New Edition")


class UpdateTest(InClone):
    """A whole run with a surprise or two, and HONOR's side replaced."""

    MODELS = ("BAD-N01", "NEW-N01", "PTP-N49", "SIL-N01", "SIL-NXX")

    def setUp(self):
        lines = (
            f"{number}\t{model}-PRELOAD 11.0.0.1(C431R2)\tdef/eea\n"
            for number, model in enumerate(self.MODELS, 1)
        )
        others = (
            "7\tPTP-LGRP2-OVS 11.0.0.1\t\n"
            "8\tDEM-N01-PRELOAD 11.0.0.1(C735R2)\tdemo/cn\n"
            "9\tPTP-NXX-CUST 11.0.0.1(C431)\t\n"
            "10\tOLD-NXX-CUST 11.0.0.1(C901)\t\n"
            "11\tSIL-N01-CUST 11.0.0.1(C430)\topr/eea\n"
        )
        self.prepare("".join(lines) + others, next_id=12)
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
        return super().update(mock.Mock(), mock.Mock())

    def scan(self, client, index, cursor):
        index.add(12, "PTP-N49-PRELOAD 11.0.0.2(C430R2)", "opr/eea")
        cursor.next, cursor.retry = 15, [13]
        return {13: Unanswered("timeout"), 14: ValueError("a strange file list")}

    def refresh_all(self, server, index, records, wanted):
        silent = {}
        for lane in wanted:
            if lane.model == "BAD-N01":
                raise ValueError("a surprise")
            if lane.model == "SIL-N01" and lane.tag == "C431":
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
                "- 1 new packages, up to id 14",
                "- 2 builds published, 2 of them new",
                "- new on the page: Magic9 (NEW-N01 C431), Magic7 Pro (PTP-N49 C431)",
                "- named from firmware: Magic9 (NEW-N01 C431)",
                "- not on the page: without a name (BAD-N01 C431), without a name (OLD-NXX C901), "
                "Magic7 Pro (PTP-N49 C430), without a name (SIL-N01 C430), "
                "without a name (SIL-N01 C431), without a name (SIL-NXX C431), "
                "demo units and company editions (1)",
                f"- {catalog.NO_ANSWER}: package 13, package 7",
                "- a strange file list: package 14",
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
            [
                *(catalog.PACKAGES, catalog.SCAN, catalog.LANES, catalog.DEVICES),
                *(catalog.CATALOG, catalog.SCAN),
            ],
        )
        self.assertIn("12\tPTP-N49-PRELOAD 11.0.0.2(C430R2)", Path(catalog.PACKAGES).read_text())
        scan = json.loads(Path(catalog.SCAN).read_text())
        self.assertEqual((scan["next"], scan["retry"]), (15, [13]))
        self.assertIn("PTP-N49 C431 def/eea R2", Path(catalog.LANES).read_text())
        self.assertIn("NEW-NX1", Path(catalog.DEVICES).read_text())

    def test_only_a_run_that_gets_to_the_end_is_the_check_of_the_day_it_began(self):
        def clock(zone):
            """Late on a Monday in UTC, and on Tuesday when the builds are published."""
            nonlocal hours
            hours += 2
            return datetime(2026, 12, 28, 21, tzinfo=UTC).astimezone(zone) + timedelta(hours=hours)

        hours = 0
        self.replace("datetime", mock.Mock(now=clock))
        self.replace("publish", mock.Mock(side_effect=GaveUp("gave up")))
        with self.assertRaises(GaveUp):
            self.update()
        self.assertEqual(json.loads(Path(catalog.SCAN).read_text())["checked"], "")
        hours = 0
        self.replace("publish", lambda *arguments: clock(UTC) and {})
        self.update()
        self.assertEqual(json.loads(Path(catalog.SCAN).read_text())["checked"], "2026-12-28")

    def test_an_unchanged_catalog_is_not_written_again(self):
        self.assertIn("- new on the page: ", self.update())
        with mock.patch.object(files, "write", side_effect=files.write) as write:
            self.assertNotIn("new on the page", self.update())
        self.assertNotIn(catalog.CATALOG, [call.args[0] for call in write.call_args_list])

    def test_each_place_is_reported_once(self):
        self.replace(
            "newest", lambda records: {("OLD-N01", "C431", v): (None, record("x")) for v in "12"}
        )
        self.assertIn("- phone without a name: OLD-N01 C431\n", self.update() + "\n")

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
            Path(catalog.SCAN).write_text('{"next": 12, "retry": []}')
            with (
                self.subTest(problem=problem),
                mock.patch("honorfw.catalog.match.refresh_all", lose_connection),
                self.assertRaises(type(problem)),
            ):
                self.update()
            self.assertIn('"next": 15', Path(catalog.SCAN).read_text())
            self.assertIn("NEW-N01 C431 def/eea R2", Path(catalog.LANES).read_text())
            self.assertEqual(Path(catalog.CATALOG).read_text(), page)

    def test_a_connection_lost_during_the_search_ends_the_run_too(self):
        def lose_connection(client, index, cursor):
            self.scan(client, index, cursor)
            raise GaveUp("gave up")

        self.replace("scan", lose_connection)
        with self.assertRaises(GaveUp):
            self.update()
        self.assertIn("12\tPTP-N49-PRELOAD 11.0.0.2(C430R2)", Path(catalog.PACKAGES).read_text())
        self.assertIn('"next": 15', Path(catalog.SCAN).read_text())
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

    def test_a_few_answers_do_not_make_a_check(self):
        def mostly_silent(server, index, records, wanted):
            return dict.fromkeys(wanted if wanted[0].model != "PTP-N49" else (), "no verdict")

        self.replace("match.refresh_all", mostly_silent)
        with self.assertRaisesRegex(Unanswered, "no verdict"):
            self.update()
        self.assertEqual(json.loads(Path(catalog.SCAN).read_text())["checked"], "")


if __name__ == "__main__":
    unittest.main()
