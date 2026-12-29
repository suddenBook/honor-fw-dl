import unittest
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest import mock

from honorfw import catalog
from honorfw.catalog import ROLES, Known
from honorfw.cdn import Package, file_url
from honorfw.devices import REGIONS, Devices
from honorfw.http import GaveUp, Reply, Unanswered
from tests.helpers import (
    DEVICES,
    SHA256,
    UPLOADED,
    CountingServer,
    FakePackages,
    day,
    make_lists,
    offers,
    record,
    with_entry,
)
from tests.test_payload import RAW, Firmware, properties


def publish(confirmed, packages=None, uploads=None, devices=DEVICES):
    """The catalog with nothing but what HONOR offers, and what is reported."""
    made, _, problems = make_lists(offers(confirmed), packages, uploads, devices)
    return made, problems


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
            [(region["code"], region["name"]) for region in regions],
            [
                ("C00", "China"),
                ("C01", "China, China Mobile"),
                ("C735", "China, demo unit"),
                ("ENTC185", "China, company edition"),
                ("ENTC217", "China, company edition"),
                ("ENTC227", "China, SF Express"),
                ("GDAC01", "China, China Mobile GoTone"),
            ],
        )
        self.assertEqual({key for region in regions for key in region}, {"code", "name", "builds"})
        self.assertEqual(problems, {})

    def test_all_editions_of_a_phone_go_by_its_name_in_the_shops(self):
        made, problems = publish(
            {
                ("FAA-AN00", tag, "R2"): record(f"FAA-AN00 11.0.0.1({tag}E1R2P1)")
                for tag in ("C00", "C735", "ENTC217")
            },
            devices=[{"name": "700", "series": "Number", "models": {"FAA-AN00@C00": "FAA"}}],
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
            "R20": "11.0.0.112(SP6C431E1R20P1)",
            "R2": "11.0.0.112(SP6C431E1R2P1)",
            "R103": "11.0.0.112(SP6C431E1R103P1)",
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
        made, problems = publish(
            {("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")},
            devices=[{"name": "GT", "series": "Gt", "models": {"PTP-N49": "PTP-N49"}}],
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

    def test_the_next_build_stands_in_when_the_one_on_offer_cannot_be_checked(self):
        place = ("PTP-N49", "C431", "R2")
        known = [
            Known(f"11.0.0.{number}", "C431E1R2P1", [[number]], offered=number == 3)
            for number in (3, 2, 1)
        ]
        dead = {3: Unanswered("timeout")}
        made, _, problems = make_lists({place: known}, FakePackages(dead))
        self.assertEqual([build["version"] for _, _, build in catalog.builds(made)], ["11.0.0.2"])
        self.assertEqual(problems, {catalog.NO_ANSWER: ["PTP-N49 C431 R2"]})

    def test_what_honor_offers_leads_even_if_another_variant_has_a_newer_build(self):
        known = {
            ("PTP-N49", "C431", variant): [
                Known(f"11.0.0.{number}", f"C431E1{variant}P1", [[number]], is_offered)
            ]
            for variant, number, is_offered in (("R1", 9, False), ("R2", 7, True), ("R3", 8, True))
        }
        made, lists, _ = make_lists(known)
        for each, order in (made, ["R3", "R2", "R1"]), (lists, ["R1", "R3", "R2"]):
            self.assertEqual([build["variant"] for _, _, build in catalog.builds(each)], order)

    def test_an_older_line_of_firmware_does_not_get_in_the_way_of_what_honor_offers(self):
        """The command line finds a build by a model number and the bare region."""
        offer, older = (
            Known("9.0.0.1", "C00E1R1P1", [[1], [2], [3]], is_offered)
            for is_offered in (True, False)
        )
        made, lists, _ = make_lists(
            {
                ("FAA-AN00", "CHNC01", "R1"): [offer],
                ("FAA-AN00", "C01", "R1"): [older],
                ("FAB-AN00", "C01", "R1"): [older],  # has the same number printed on it
                ("FAA-AN00", "CHNC01", "R2"): [older],
                ("FAA-AN00", "GDAC01", "R1"): [older],
                ("FAA-AN00", "C00", "R1"): [older],
                ("FAC-AN00", "C01", "R1"): [older],
            },
            devices=[
                {"name": "70", "series": "Number", "models": {"FAA-AN00": "FAA-NX1"}},
                {"name": "70 Pro", "series": "Number", "models": {"FAB-AN00": "FAA-AN00"}},
                {"name": "70 GT", "series": "Number", "models": {"FAC-AN00": "FAC-AN00"}},
            ],
        )
        shown, listed = (
            {
                (build["model"], region["code"], build["variant"])
                for _, region, build in catalog.builds(each)
            }
            for each in (made, lists)
        )
        self.assertEqual(listed - shown, {("FAA-AN00", "C01", "R1"), ("FAB-AN00", "C01", "R1")})
        self.assertEqual(len(listed), 7)

    def test_a_lost_connection_ends_the_run(self):
        with self.assertRaises(GaveUp):
            publish(
                {("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")},
                FakePackages({100: GaveUp("gave up")}),
            )


class ListTest(unittest.TestCase):
    """The list of a phone with all its builds."""

    PLACE = ("PTP-N49", "C431", "R2")

    def order(self, known, uploads=None) -> list[tuple[str, str]]:
        """Version and variant of the listed builds."""
        _, lists, problems = make_lists(known, uploads=uploads)
        self.assertEqual(problems, {})
        return [(build["version"], build["variant"]) for _, _, build in catalog.builds(lists)]

    def test_shape(self):
        known = [
            Known("11.0.0.112(SP6)", "C431E5R2P1", [[100], [101], [102]], True),
            Known("10.0.0.166", "C431E7R2P3", [[90, 80], [102, 91], [92]]),
        ]
        made, lists, problems = make_lists({("BKQ-N49", "C431", "R2"): known})
        newest, older = (
            {
                "model": "BKQ-N49",
                "label": "BKQ-NX9",
                "variant": "R2",
                "version": version,
                "build": code,
                "android": 17,
                "patch": "2026-11-01",
                "date": day(102),
                "files": ids,
            }
            for version, code, ids in (
                ("11.0.0.112(SP6)", "C431E5R2P1", [100, 101, 102]),
                ("10.0.0.166", "C431E7R2P3", [90, 102, 92]),
            )
        )
        region = {"code": "C431", "name": "Europe", "builds": [newest, older]}
        series = {"name": "Magic", "models": [{"name": "Magic8", "regions": [region]}]}
        self.assertEqual(lists["series"], [series])
        self.assertEqual(list(lists["files"]), ["90", "92", "100", "101", "102"])
        self.assertEqual(lists["files"]["90"], ["base.zip", 900, SHA256])
        # The catalog has the newest build in the same form, but without its date
        [(_, _, build)] = catalog.builds(made)
        self.assertEqual(build, {key: newest[key] for key in newest if key != "date"})
        self.assertEqual(list(made["files"]), ["100", "101", "102"])
        self.assertEqual(problems, {})

    def test_the_newest_version_comes_first_then_the_newest_upload_then_the_usual_preload(self):
        def build(version: str, variant: str, newest_id: int) -> Known:
            return Known(version, f"C431E1{variant}P1", [[1], [2], [newest_id]])

        known = {
            ("PTP-N49", "C431", "R103"): [
                build("11.0.0.9", "R103", 40),
                build("11.0.0.112(SP6)", "R103", 30),
                build("11.0.0.112", "R103", 21),
            ],
            ("PTP-N49", "C431", "R20"): [
                build("11.0.0.112(SP6)", "R20", 30),
                build("11.0.0.112", "R20", 20),
            ],
            ("PTP-N49", "C431", "R2"): [build("11.0.0.112(SP6)", "R2", 30)],
        }
        self.assertEqual(
            self.order(known, uploads={("PTP-N49", "C431", "R20"): 5}),
            [
                ("11.0.0.112(SP6)", "R20"),
                ("11.0.0.112(SP6)", "R2"),
                ("11.0.0.112(SP6)", "R103"),
                ("11.0.0.112", "R103"),
                ("11.0.0.112", "R20"),
                ("11.0.0.9", "R103"),
            ],
        )

    def test_of_two_builds_with_the_same_name_the_first_one_that_is_complete_is_listed(self):
        name = "11.0.0.1", "C431E1R2P3"
        both = [Known(*name, [[1], [2], [9]]), Known(*name, [[1], [2], [3]])]
        for trouble in None, catalog.Missing("gone"), Unanswered("timeout"):
            packages = FakePackages({9: trouble} if trouble else {})
            _, lists, _ = make_lists({self.PLACE: both}, packages)
            [(_, _, build)] = catalog.builds(lists)
            self.assertEqual(build["files"], [1, 2, 3] if trouble else [1, 2, 9])
            self.assertEqual(packages.prepared, both)

    def test_a_place_without_a_complete_release_is_not_in_the_catalog(self):
        release = Known("10.0.0.166", "C431E7R2P3", [[20], [21], [22]])
        test = Known("11.0.0.109(SP3log)", "C431E5R2P1", [[30], [31], [32]])
        for dead, newest in ({}, ["10.0.0.166"]), ({20: catalog.Missing("gone")}, []):
            made, lists, _ = make_lists({self.PLACE: [release, test]}, FakePackages(dead))
            self.assertEqual([build["version"] for _, _, build in catalog.builds(made)], newest)
            listed = [build["version"] for _, _, build in catalog.builds(lists)]
            self.assertEqual(listed, ["11.0.0.109(SP3log)", *newest])

    def test_a_whole_package_is_the_only_file_of_its_build(self):
        _, lists, _ = make_lists({self.PLACE: [Known("7.1.0.196", "C431E185R2P1", [[7]])]})
        [(_, _, build)] = catalog.builds(lists)
        self.assertEqual((build["files"], build["date"]), ([7], day(7)))
        self.assertEqual(list(lists["files"]), ["7"])

    def test_older_builds_that_cannot_be_shown_are_only_counted(self):
        known = [Known(f"11.0.0.{n}", "C431E1R2P1", [[n], [50], [60]]) for n in range(9, 0, -1)]
        dead = {
            9: catalog.Missing("the file of package 9 is gone"),
            **{n: ValueError(f"the file list of package {n} is incomplete") for n in (7, 6)},
            5: Unanswered("timeout"),
        }
        made, lists, problems = make_lists({self.PLACE: known}, FakePackages(dead))
        shown = [build["version"] for _, _, build in catalog.builds(lists)]
        self.assertEqual(shown, [f"11.0.0.{n}" for n in (8, 4, 3, 2, 1)])
        self.assertEqual([build["version"] for _, _, build in catalog.builds(made)], ["11.0.0.8"])
        self.assertEqual(
            problems,
            {
                "the file list of package is incomplete": [
                    "2 older builds left out, such as PTP-N49 C431 R2 11.0.0.7"
                ],
                catalog.NO_ANSWER: ["1 older builds left out, such as PTP-N49 C431 R2 11.0.0.5"],
            },
        )

    def test_a_phone_without_a_complete_build_is_not_listed(self):
        known = {self.PLACE: [Known("11.0.0.1", "C431E1R2P1", [[1], [2]])]}
        made, lists, problems = make_lists(known, FakePackages({1: catalog.Missing("gone")}))
        self.assertEqual((made["series"], lists["series"], problems), ([], [], {}))

    def test_the_file_name_of_a_phone(self):
        for name, expected in {
            "Magic7 Pro": "magic7-pro",
            "Magic3 Pro+": "magic3-pro-plus",
            "MagicPad3 Pro 12.3": "magicpad3-pro-12-3",
            "Pad Z5 (2nd gen, Refresh)": "pad-z5-2nd-gen-refresh",
            "X9e s": "x9e-s",
            "NEW-N01": "new-n01",
        }.items():
            with self.subTest(name):
                self.assertEqual(catalog.file_name(name), expected)

    def test_two_phones_with_the_same_file_name_are_an_error(self):
        names = {"70 Pro+": "FAA-AN00", "70 Pro Plus": "FAB-AN00"}
        devices = Devices(
            [
                {"name": name, "series": "Number", "models": {model: model}}
                for name, model in names.items()
            ]
        )
        packages = mock.Mock()
        known = {
            (model, "C00", "R1"): [Known("9.0.0.1", "C00E1R1P1", [[1]])] for model in names.values()
        }
        with self.assertRaisesRegex(ValueError, r"same file name: 70 Pro Plus, 70 Pro\+"):
            list(catalog.list_phones(known, devices, packages, Counter(), defaultdict(list)))
        self.assertEqual(packages.mock_calls, [])


class FullServer:
    """Has every file that the fake packages have, except deleted ones, and may stay silent."""

    def __init__(self, gone: tuple[int, ...] = (), silent: tuple[int, ...] = ()) -> None:
        self.gone, self.silent = gone, silent
        self.asked: list[int] = []

    def get(self, url: str, first: int | None = None, last: int | None = None) -> Reply:
        number = int(url.split("/v")[1].split("/")[0])
        self.asked.append(number)
        if number in self.silent:
            raise Unanswered("timeout")
        if number in self.gone:
            return Reply(404, {}, b"")
        size = f"bytes {first}-{last}/{number * 10}"
        return Reply(206, {"Content-Range": size, "Last-Modified": UPLOADED}, b"P")


class PublishedFilesTest(unittest.TestCase):
    """What is on the page already has to be on HONOR's server still."""

    PLACE = ("PTP-N49", "C431", "R2")
    OLD, NEW = (
        Known(f"11.0.0.{number}", "C431E1R2P1", [[number * 100 + part] for part in range(3)])
        for number in (1, 2)
    )

    def setUp(self):
        _, self.last, _ = make_lists({self.PLACE: [self.OLD]})

    def run_again(self, server: FullServer, *known: Known, **options) -> tuple[dict, dict]:
        """What the list says then, and what is reported."""
        roles = {uploads[0]: role for build in known for uploads, role in zip(build.uploads, ROLES)}
        options = {"often": range(1000)} | options
        self.packages = catalog.Packages(server, self.last, **options)
        with (
            mock.patch.object(catalog, "fetch_package") as fetch_package,
            mock.patch.object(catalog, "Payload"),
            mock.patch.object(catalog, "android_release", return_value=(17, "2026-11-01")),
        ):
            fetch_package.side_effect = lambda client, number: Package(
                number, roles[number], True, f"{roles[number]}.zip", number * 10, SHA256
            )
            _, lists, problems = make_lists({self.PLACE: known}, self.packages)
        self.looked_up = [call.args[1] for call in fetch_package.call_args_list]
        return lists, problems

    def versions(self, lists: dict) -> list[str]:
        return [build["version"] for _, _, build in catalog.builds(lists)]

    def test_known_files_are_asked_for_once_and_not_looked_up(self):
        server = FullServer()
        self.assertEqual(self.run_again(server, self.OLD), (self.last, {}))
        self.assertEqual((sorted(server.asked), self.looked_up), ([100, 101, 102], []))

    def test_files_of_older_builds_have_their_turn_every_fourth_week(self):
        for week, turn in (1, [101]), (2, [102]), (52, [100]), (53, [101]):
            server = FullServer()
            with self.subTest(week=week):
                found = self.run_again(server, self.OLD, often=(), week=week)
                self.assertEqual(found, (self.last, {}))
                self.assertEqual((server.asked, self.looked_up), (turn, []))

    def test_a_build_leaves_the_page_when_a_file_is_gone(self):
        offer = replace(self.OLD, offered=True)
        lists, problems = self.run_again(FullServer(gone=(101,)), offer)
        self.assertEqual((lists["files"], lists["series"]), ({}, []))
        self.assertEqual(
            problems,
            {
                "the file of package 101 is gone": ["PTP-N49 C431 R2"],
                "left off the page": ["PTP-N49 C431 R2"],
            },
        )
        self.assertEqual(self.packages.lost, {101})
        # Nobody has to hear of an older one
        self.assertEqual(self.run_again(FullServer(gone=(101,)), self.OLD)[1], {})

    def test_a_package_that_is_listed_as_deleted_is_not_asked_for(self):
        server = FullServer()
        lists, problems = self.run_again(server, self.OLD, gone={101}, often=())
        self.assertEqual((lists["series"], problems, server.asked), ([], {}, [100]))
        self.assertEqual(self.packages.lost, set())

    def test_the_last_build_stands_in_only_while_it_is_complete(self):
        new = replace(self.NEW, offered=True)
        lists, problems = self.run_again(FullServer(gone=(202,)), new, self.OLD)
        self.assertEqual(lists, self.last)
        self.assertEqual(problems, {"the file of package 202 is gone": ["PTP-N49 C431 R2"]})
        lists, problems = self.run_again(FullServer(gone=(202, 100)), new, self.OLD)
        self.assertEqual((lists["files"], lists["series"]), ({}, []))
        self.assertEqual(problems["left off the page"], ["PTP-N49 C431 R2"])

    def test_silence_removes_nothing(self):
        for known in [self.OLD], [self.NEW, self.OLD]:
            server = FullServer(silent=(101, 102, 201))
            lists, _ = self.run_again(server, *known)
            self.assertEqual(lists, self.last)
            self.assertEqual(self.packages.silent, ["package 101", "package 102"])
            self.assertEqual((server.asked.count(101), self.packages.lost), (1, set()))

    def test_silent_packages_of_older_builds_are_only_counted(self):
        server = FullServer(silent=(100, 101, 102))
        self.run_again(server, self.OLD, often={100}, week=2)
        self.assertEqual(self.packages.silent, ["package 100", "1 packages of older builds"])

    def test_a_new_build_only_has_its_new_files_looked_up(self):
        mixed = replace(self.NEW, uploads=[[200], [101], [102]])
        server = FullServer()
        lists, problems = self.run_again(server, mixed, self.OLD, often=())
        self.assertEqual((self.versions(lists), problems), (["11.0.0.2", "11.0.0.1"], {}))
        self.assertEqual((self.looked_up, sorted(server.asked)), ([200], [100, 200]))
        [new, old] = (build for _, _, build in catalog.builds(lists))
        self.assertEqual((new["date"], old["date"]), ("2026-11-27", day(102)))

    def test_a_known_file_is_asked_for_its_day_when_nothing_tells_it(self):
        # Only the day of its newest part is published with a build
        server, mixed = FullServer(), Known("11.0.0.1", "C431E1R2P1", [[100], [101]])
        lists, _ = self.run_again(server, mixed, often=(), week=2)
        [(_, _, build)] = catalog.builds(lists)
        self.assertEqual((build["date"], server.asked), ("2026-11-27", [101]))


class PackagesTest(unittest.TestCase):
    def setUp(self):
        self.package = Package(7, "base", True, "update_full_base.zip", 5, SHA256)
        self.client = mock.Mock()
        self.client.get.return_value = self.reply(size=5)
        patch = mock.patch.object(catalog, "fetch_package", return_value=self.package)
        self.fetch_package = patch.start()
        self.addCleanup(patch.stop)
        self.packages = catalog.Packages(self.client, {})

    def reply(self, size: int) -> Reply:
        headers = {"Content-Range": f"bytes 0-0/{size}", "Last-Modified": UPLOADED}
        return Reply(206, headers, b"P")

    def test_a_new_package_is_looked_up_once(self):
        for _ in range(2):
            self.assertEqual(self.packages.files([7]), {7: ["update_full_base.zip", 5, SHA256]})
        self.fetch_package.assert_called_once_with(self.client, 7)
        self.assertEqual(self.packages.day(7), "2026-11-27")
        self.client.get.assert_called_once()

    def test_only_full_packages_of_the_right_role_count(self):
        for package in replace(self.package, full=False), replace(self.package, role="cust"), None:
            self.fetch_package.return_value = package
            packages = catalog.Packages(self.client, {})
            with (
                self.subTest(package),
                self.assertRaisesRegex(ValueError, "no full base package 7"),
            ):
                packages.files([7])
            self.assertEqual(packages.lost, set() if package else {7})

    def test_a_whole_package_goes_by_one_of_two_roles(self):
        self.fetch_package.return_value = replace(self.package, role="combine")
        self.assertEqual(list(self.packages.files([7])), [7])
        with self.assertRaisesRegex(ValueError, "no full base package 7"):
            catalog.Packages(self.client, {}).files([7, 8, 9])

    def test_a_file_without_name_size_or_checksum_is_incomplete(self):
        for gap in {"name": ""}, {"size": 0}, {"sha256": ""}:
            self.fetch_package.return_value = replace(self.package, **gap)
            with self.subTest(gap), self.assertRaisesRegex(ValueError, "package 7 is incomplete"):
                catalog.Packages(self.client, {}).files([7])

    def test_a_new_file_has_to_be_there_in_full(self):
        self.client.get.return_value = self.reply(size=4)
        with self.assertRaisesRegex(ValueError, "package 7 is gone"):
            self.packages.files([7])
        self.assertEqual(self.packages.lost, set())  # another file is there instead

    def test_a_new_file_does_not_count_until_there_is_an_answer(self):
        self.client.get.side_effect = Unanswered("timeout")
        for _ in range(2):
            with self.assertRaises(Unanswered):
                self.packages.files([7])
        self.assertEqual(self.packages.silent, [])
        self.client.get.assert_called_once()  # the next run asks again

    def test_the_file_list_tells_the_day_if_the_file_does_not(self):
        reply = Reply(206, {"Content-Range": "bytes 0-0/5"}, b"P")
        for headers, trouble in ({"Last-Modified": UPLOADED}, None), ({}, KeyError):
            self.client.get.side_effect = [reply, Reply(200, headers, b"")]
            packages = catalog.Packages(self.client, {})
            self.assertEqual(list(packages.files([7])), [7])
            for _ in range(2):
                if trouble:
                    with self.assertRaises(trouble):
                        packages.day(7)
                else:
                    self.assertEqual(packages.day(7), "2026-11-27")
            self.client.get.assert_called_with(file_url(7, "filelist.xml"))

    def test_a_lost_connection_is_more_than_silence(self):
        last, _ = publish({("PTP-N49", "C431", "R2"): record("PTP-N49 11.0.0.1(C431E1R2P1)")})
        self.client.get.side_effect = GaveUp("gave up")
        with self.assertRaises(GaveUp):
            catalog.Packages(self.client, last).files([100])


class ChoiceTest(unittest.TestCase):
    """Which upload of a part is taken, with the whole of HONOR's server replaced."""

    def setUp(self):
        self.cdn = CountingServer({})
        self.add(3, "cust", b"cust")

    def add(self, number: int, role: str = "base", content: bytes = b"", tag: str = "") -> None:
        """Put a package on the server, a base with its Android version and maybe a tag."""
        if not content:
            release = properties(os_version="17", security_patch="2026-11-01")
            firmware = Firmware().add("vbmeta_system", release, (RAW, [(0, 1)])).zip()
            content = with_entry(firmware, tag or "VERSION.mbn", f"package {number}")
        self.cdn.add_package(number, role, content)

    def choose(self, *bases: int, offered: bool = False, **options) -> list[int]:
        self.packages = catalog.Packages(self.cdn, {}, **options)
        build = Known("11.0.0.1", "C431E1R2P1", [bases, [3]], offered)
        with ThreadPoolExecutor(2) as pool:
            self.packages.prepare(pool, [build, build])
        self.prepared = len(self.cdn.asked)
        return self.packages.choose(build)

    def test_nothing_is_left_to_ask_after_the_preparation(self):
        self.add(1)
        self.assertEqual(self.choose(1), [1, 3])
        self.assertEqual(self.packages.release(1), (17, "2026-11-01"))
        self.assertEqual(len(self.cdn.asked), self.prepared)

    def test_everything_is_asked_for_once_and_nothing_but_the_first_upload(self):
        self.add(1), self.add(2)
        self.assertEqual(self.choose(2, 1), [2, 3])
        self.assertEqual(self.packages.release(2), (17, "2026-11-01"))
        self.assertEqual({number for number, _, _ in self.cdn.asked}, {2, 3})
        for once in (2, None, None), (2, 0, 0), (3, None, None), (3, 0, 0):
            self.assertEqual(self.cdn.asked.count(once), 1)

    def test_an_upload_that_is_gone_is_passed_over_but_not_a_silent_one(self):
        self.add(1)
        self.assertEqual(self.choose(5, 2, 1, gone={5}), [1, 3])
        self.assertEqual(self.packages.lost, {2})
        self.assertNotIn(5, {number for number, _, _ in self.cdn.asked})
        self.cdn.silent = {4}  # it may be the right one, and what is published now stays
        with self.assertRaises(Unanswered):
            self.choose(4, 1)

    def test_silence_is_the_trouble_if_no_upload_is_left(self):
        self.cdn.silent = {4}
        for bases, trouble in ((5, 4, 2), Unanswered), ((5, 2), catalog.Missing):
            with self.subTest(bases), self.assertRaises(trouble):
                self.choose(*bases)

    def test_a_base_for_turning_demo_units_into_retail_phones_is_passed_over(self):
        self.add(1), self.add(2, tag="demochange.tag")
        self.assertEqual(self.choose(2, 1), [1, 3])
        # The other upload counts even when it has been deleted
        with self.assertRaisesRegex(catalog.Missing, "package 2 is only for demo units"):
            self.choose(2, 1, gone={1})

    def test_only_names_with_several_uploads_need_that_look(self):
        self.add(2, tag="demochange.tag")
        self.assertEqual(self.choose(2), [2, 3])
        # What HONOR offers itself is right
        self.assertEqual(self.choose(2, 1, offered=True), [2, 3])
        with self.assertRaises(catalog.Missing):
            self.choose(1, 2, offered=True)

    def test_what_is_published_has_been_looked_at(self):
        self.add(2, tag="demochange.tag")
        known = Known("11.0.0.1", "C431E1R2P1", [[2, 1], [3]])
        published = {"files": {str(n): self.cdn.add_package(n, "cust", b"cust") for n in (2, 3)}}
        packages = catalog.Packages(self.cdn, published)
        packages._answers["release", 2] = 17, "2026-11-01"
        self.assertEqual(packages.choose(known), [2, 3])

    def test_a_base_that_cannot_be_read_is_passed_over(self):
        self.add(1), self.add(2, content=b"no firmware")
        self.assertEqual(self.choose(2, 1), [1, 3])
        with self.assertRaisesRegex(ValueError, "payload.bin"):
            self.choose(2)
        with self.assertRaises(zipfile.BadZipFile):  # and not that package 5 does not exist
            self.choose(2, 5)

    def test_a_whole_package_needs_no_look(self):
        self.add(1, role="combine"), self.add(2, role="combine")
        packages = catalog.Packages(self.cdn, {})
        known = Known("11.0.0.1", "C431E1R2P1", [[2, 1]])
        with (
            ThreadPoolExecutor(2) as pool,
            mock.patch.object(catalog, "is_converter") as is_converter,
        ):
            packages.prepare(pool, [known])
            self.assertEqual(packages.choose(known), [2])
        is_converter.assert_not_called()

    def test_trouble_in_the_preparation_comes_up_with_the_build_that_has_it(self):
        self.add(1)
        self.cdn.silent, self.cdn.trouble = {4}, GaveUp("gave up")
        lost, fine = (Known("11.0.0.1", "C431E1R2P1", [[base], [3]]) for base in (4, 1))
        packages = catalog.Packages(self.cdn, {})
        with ThreadPoolExecutor(2) as pool:
            packages.prepare(pool, [lost, fine])
        prepared = len(self.cdn.asked)
        self.assertEqual(packages.choose(fine), [1, 3])
        with self.assertRaises(GaveUp):
            packages.choose(lost)
        self.assertEqual(len(self.cdn.asked), prepared)


if __name__ == "__main__":
    unittest.main()
