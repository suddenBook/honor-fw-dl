import io
import json
import os
import tempfile
import unittest
from collections import defaultdict
from contextlib import redirect_stdout
from dataclasses import astuple, replace
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from honorfw import catalog, files, match, update
from honorfw.api import KeysRefused, Offer, Refusal, State
from honorfw.catalog import Known
from honorfw.devices import Devices, FirmwareName
from honorfw.history import Gone, History
from honorfw.http import GaveUp, Reply, Unanswered
from honorfw.index import Index
from honorfw.match import Lane, Record
from tests.helpers import (
    DEVICES,
    CountingServer,
    FakePackages,
    FakeServer,
    offers,
    record,
    with_entry,
)
from tests.test_payload import RAW, Firmware, image, properties


class NamingTest(unittest.TestCase):
    def name(self, official: FirmwareName) -> tuple[Devices, tuple[list[str], dict], dict]:
        phones, problems = Devices([]), defaultdict(list)
        confirmed = {
            ("NEW-N01", region, "R2"): record(f"NEW-N01 11.0.0.1({region}E1R2P1)")
            for region in ("C431", "C900")
        }
        with (
            mock.patch.object(update, "fetch_package"),
            mock.patch.object(update, "read_names", return_value={"NEW-N01": official}),
        ):
            found = update._name_new_phones(mock.Mock(), offers(confirmed), phones, problems)
        return phones, found, dict(problems)

    def test_a_new_phone_gets_the_name_in_its_firmware(self):
        phones, found, problems = self.name(FirmwareName("NEW-NX1", "HONOR Magic9", {}))
        self.assertEqual(found, (["Magic9 (NEW-N01 C431)", "Magic9 (NEW-N01 C900)"], {}))
        self.assertEqual(phones.find("NEW-N01", "C900").label, "NEW-NX1")
        self.assertEqual(problems, {})

    def test_the_name_comes_from_the_build_on_offer_or_else_from_the_newest(self):
        known = {
            (model, "C431", variant): [
                Known(version, f"C431E1{variant}P1", [[number, 1], [2], [3]], is_offered)
            ]
            for model, variant, version, number, is_offered in (
                ("NEW-N01", "R2", "10.0.0.9", 10, True),
                ("NEW-N01", "R1", "11.0.0.1", 20, False),
                ("NEW-N02", "R2", "10.0.0.9", 30, False),
                ("NEW-N02", "R1", "10.0.0.10", 40, False),
                ("NEW-N02", "R3", "9.0.0.1", 50, False),
            )
        }
        with mock.patch.object(update, "fetch_package", return_value=None) as fetch_package:
            update._name_new_phones(mock.Mock(), known, Devices([]), defaultdict(list))
        self.assertEqual({call.args[1] for call in fetch_package.call_args_list}, {10, 40})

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
        with mock.patch.object(update, "fetch_package") as fetch_package:
            update._name_new_phones(
                mock.Mock(), offers(confirmed), Devices(DEVICES), defaultdict(list)
            )
        fetch_package.assert_not_called()

    def test_a_lost_connection_ends_the_run(self):
        confirmed = {("NEW-N01", "C431", "R2"): record("NEW-N01 11.0.0.1(C431E1R2P1)")}
        with (
            mock.patch.object(update, "fetch_package", side_effect=GaveUp("gave up")),
            self.assertRaises(GaveUp),
        ):
            update._name_new_phones(mock.Mock(), offers(confirmed), Devices([]), defaultdict(list))

    def test_all_editions_of_a_new_phone_share_the_name_from_the_shops(self):
        phones, problems = Devices([]), defaultdict(list)
        confirmed = {
            ("NEW-AN00", tag, "R2"): record(f"NEW-AN00 11.0.0.1({tag}E1R2P1)")
            for tag in ("C735", "ENTC217", "CHNC00")
        }
        for text, stand_ins in ("荣耀X90", {}), ("荣耀X90 新词", {("NEW-AN00", "C00")}):
            official = FirmwareName("NEW-AN00", text, {})
            with (
                self.subTest(text),
                mock.patch.object(update, "fetch_package"),
                mock.patch.object(
                    update, "read_names", return_value={"NEW-AN00": official}
                ) as read,
            ):
                _, found = update._name_new_phones(mock.Mock(), offers(confirmed), phones, problems)
                read.assert_called_once()
            self.assertEqual(set(found), set(stand_ins))
            self.assertEqual(phones.find("NEW-AN00", "C00") is None, bool(stand_ins))
            phones = Devices([])

    def test_a_phone_that_is_not_in_the_shops_yet_is_named_for_the_page_only(self):
        phones, problems = Devices([]), defaultdict(list)
        confirmed = {("NEW-AN00", "C735", "R2"): record("NEW-AN00 11.0.0.1(C735E1R2P1)")}
        official = FirmwareName("NEW-AN00", "荣耀X90", {})
        with (
            mock.patch.object(update, "fetch_package"),
            mock.patch.object(update, "read_names", return_value={"NEW-AN00": official}),
        ):
            found = update._name_new_phones(mock.Mock(), offers(confirmed), phones, problems)
        self.assertEqual(found, ([], {("NEW-AN00", "C00"): ("X90", "NEW-AN00")}))
        self.assertIsNone(phones.find("NEW-AN00", "C00"))
        self.assertEqual(problems, {})

    def test_a_codename_is_no_name(self):
        phones, found, problems = self.name(FirmwareName("NEW-NX1", "", {}))
        self.assertIsNone(phones.find("NEW-N01", "C431"))
        self.assertEqual((found, problems), (([], {}), {}))  # publishing reports the phone


class UploadsTest(unittest.TestCase):
    def test_variants_are_counted_for_every_tag_of_its_own(self):
        index = Index()
        for number, tag in enumerate(("C00", "C00", "CHNC00")):
            index.add(number, f"MTN-AN80-PRELOAD 11.0.0.{number}({tag}R2)", "all/cn")
        counted = update._uploads(index)
        self.assertEqual(counted["MTN-AN80", "C00", "R2"], 2)
        self.assertEqual(counted["MTN-AN80", "CHNC00", "R2"], 1)


class AbsentTest(unittest.TestCase):
    def absent(self, *shown: tuple[str, str]) -> list[str]:
        index = Index()
        for number, tag in enumerate(("C00", "CHNC00", "C01")):
            index.add(number, f"MTN-AN80-CUST 11.0.0.1({tag})", "all/cn")
        return update._absent(index, {}, Devices(DEVICES), dict.fromkeys(shown, ""))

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
            absent = update._absent(index, {}, Devices(DEVICES), dict.fromkeys(shown, ""))
            self.assertEqual(absent, [f"demo units and company editions ({count})"])


class InClone(unittest.TestCase):
    """A directory of its own with the data files of a clone."""

    look_ups = None  # another client for old packages

    def prepare(self, packages: str, next_id: int) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(folder.name)
        Path("data").mkdir()
        Path("docs/data").mkdir(parents=True)
        Path(update.PACKAGES).write_text(packages)
        Path(update.SCAN).write_text(json.dumps({"next": next_id, "retry": []}))
        Path(update.LANES).write_text("{}")
        Path(update.DEVICES).write_text(json.dumps(DEVICES))

    def replace(self, target: str, replacement: object) -> None:
        """Put something else in the place of a name in honorfw, until the test ends."""
        patch = mock.patch(f"honorfw.{target}", replacement)
        patch.start()
        self.addCleanup(patch.stop)

    def update(
        self, client: object, server: object, questions: int = 100, only_older: bool = False
    ) -> str:
        history = History(update.BUILDS, Gone(self.look_ups or client, update.GONE))
        # The clock goes on by one with every question about an older build
        clock = mock.patch("honorfw.history.monotonic", count().__next__)
        with clock, redirect_stdout(io.StringIO()):
            return update.update(client, server, history, catalog.load(), questions, only_older)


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
        self.cdn = FakeServer({})
        base, cust = (
            self.with_version(firmware, self.STATE.base),
            self.with_version(b"", self.STATE.cust),
        )
        self.cdn.add_package(1001, "base", base)
        self.cdn.add_package(1002, "cust", cust, "_FAA-AN00_all_cn")
        product = SimpleNamespace(read=self.PRODUCT.get)
        self.replace("devices.Erofs", lambda *arguments: product)

    def with_version(self, firmware: bytes, version: str) -> bytes:
        """The ZIP with the entry that names its release."""
        return with_entry(firmware, "VERSION.mbn", f"{version}\n")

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
                "- 0 questions about older builds",
                "- 1 builds in the catalog, 1 of them new",
                "- 1 builds in all lists, 1 of them new, 0 gone",
                "- new on the page: 700 (FAA-AN00 C00)",
                "- named from firmware: 700 (FAA-AN00 C00)",
                "- not on the page: without a name (OLD-AN00 C00)",
            ],
        )
        self.assertEqual(
            json.loads(Path(catalog.PHONES).read_text()),
            [
                {
                    "name": "Number",
                    "phones": [{"name": "700", "file": "700", "numbers": ["FAA-AN00"]}],
                }
            ],
        )
        build["date"] = "2026-11-27"
        self.assertEqual(json.loads(Path(catalog.LISTS, "700.json").read_text()), page)

    def test_test_builds_and_whole_packages_only_count_as_older_builds(self):
        test = replace(self.STATE, base="FAA-LGRP1-CHN 11.0.0.125(log)")
        parts = "FAA-LGRP1-CHN 11.0.0.125", "FAA-AN00-CUST 11.0.0.125(C00)", self.STATE.preload
        others = f"300001\t{test.base}\t\n300002\t{' + '.join(parts)}\t\n"
        with open(update.PACKAGES, "a") as packages:
            packages.write(others)
        whole, rest = State(*parts), ", the next run goes on"
        for questions, asked, end in (
            (0, {self.STATE}, rest),
            (1, {self.STATE, test}, rest),
            (9, {self.STATE, test, whole}, ""),
        ):
            with mock.patch.object(self, "recovery", side_effect=self.recovery) as recovery:
                summary = self.update(self.cdn, self, questions)
            self.assertEqual({call.args[2] for call in recovery.call_args_list}, asked)
            self.assertIn(f"- {len(asked) - 1} questions about older builds{end}\n", summary)
            self.assertEqual(json.loads(Path(update.SCAN).read_text())["behind"], bool(end))
            self.assertIn("- not on the page: without a name (OLD-AN00 C00)", summary)
        self.assertTrue(Path(update.PACKAGES).read_text().endswith(others))
        self.assertEqual(
            [build["version"] for _, _, build in catalog.builds(catalog.load())],
            ["11.0.0.120(SP8)"],
        )
        self.assertIn(
            '"FAA-AN00 C00 all/cn R101": {"asked": 285002, "known": '
            '[["FAA-LGRP1-CHN 11.0.0.120(SP8)", "11.0.0.115", "11.0.0.2"]]}',
            Path(update.BUILDS).read_text(),
        )

    def test_a_package_that_enters_the_index_late_is_asked_about(self):
        """The scan may not have been able to read it when its builds had their turn. This one is an
        older release, so the search for the newest build does not ask about it."""
        late = replace(self.STATE, base="FAA-LGRP1-CHN 11.0.0.118")
        self.cdn.add_package(300_001, "base", self.with_version(b"", late.base))
        with open(update.PACKAGES, "a") as packages:
            packages.write(
                f"1001\t{self.STATE.base}\t\n1002\t{self.STATE.cust}\tall/cn\n"
                "350000\tFAA-AN00-CUST 11.0.0.116(C00)\tall/cn\n400000\tXYZ-LGRP1-CHN 1.0.0.1\t\n"
            )
        for retry in [], [300_001], []:
            Path(update.SCAN).write_text(json.dumps({"next": 400_001, "retry": retry}))
            with mock.patch.object(self, "recovery", side_effect=self.recovery) as recovery:
                self.update(self.cdn, self)
            asked = {call.args[2] for call in recovery.call_args_list}
            self.assertEqual(late in asked, bool(retry))

    def test_nothing_but_the_search_ends_when_old_packages_cannot_be_looked_up(self):
        with open(update.PACKAGES, "a") as packages:
            packages.write("1003\tFAA-LGRP1-CHN 11.0.0.125(log)\t\n")
        Path(update.GONE).write_text("1\n2\n3\n4\n")  # one of them has its turn in any week
        self.look_ups = mock.Mock()
        self.look_ups.get.side_effect = GaveUp("gave up")
        summary = self.update(self.cdn, self)
        line = f"- {catalog.NO_ANSWER}: deleted packages, older builds of FAA-AN00 C00 R101"
        self.assertIn(line, summary)
        self.assertEqual(len(list(catalog.builds(catalog.load()))), 1)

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
            "update.scan": self.scan,
            "update.read_names": lambda client, base, models: names,
            "update.fetch_package": lambda client, number: number,
            "update.Packages": lambda *arguments, **options: FakePackages(),
            "match.refresh_all": self.refresh_all,
            "history.History.ask": lambda *arguments: {},
        }.items():
            self.replace(target, replacement)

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
                "- 0 questions about older builds",
                "- 2 builds in the catalog, 2 of them new",
                "- 2 builds in all lists, 2 of them new, 0 gone",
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
                *(update.PACKAGES, update.SCAN, update.LANES, update.BUILDS, update.GONE),
                *(update.DEVICES, f"{catalog.LISTS}/magic9.json"),
                *(f"{catalog.LISTS}/magic7-pro.json", catalog.PHONES, catalog.CATALOG),
                *(update.BUILDS, update.GONE, update.SCAN),
            ],
        )
        # The index has never seen package 100, so it may be yet to come
        self.assertEqual(Path(update.GONE).read_text(), "7\n")
        self.assertIn("12\tPTP-N49-PRELOAD 11.0.0.2(C430R2)", Path(update.PACKAGES).read_text())
        scan = json.loads(Path(update.SCAN).read_text())
        self.assertEqual((scan["next"], scan["retry"]), (15, [13]))
        for path in update.LANES, update.BUILDS:
            self.assertIn("PTP-N49 C431 def/eea R2", Path(path).read_text())
        self.assertIn("NEW-NX1", Path(update.DEVICES).read_text())

    def test_only_a_run_that_gets_to_the_end_is_the_check_of_the_day_it_began(self):
        def clock(zone):
            """Late on a Monday in UTC, and on Tuesday when the builds are published."""
            nonlocal hours
            hours += 2
            return datetime(2026, 12, 28, 21, tzinfo=UTC).astimezone(zone) + timedelta(hours=hours)

        hours = 0
        self.replace("update.datetime", mock.Mock(now=clock))
        self.replace("update.publish", mock.Mock(side_effect=GaveUp("gave up")))
        with self.assertRaises(GaveUp):
            self.update()
        self.assertEqual(json.loads(Path(update.SCAN).read_text())["checked"], "")
        hours = 0
        nothing = catalog.join([])
        self.replace("update.publish", lambda *arguments: clock(UTC) and (nothing, nothing))
        self.update()
        self.assertEqual(json.loads(Path(update.SCAN).read_text())["checked"], "2026-12-28")

    def test_an_unchanged_catalog_is_not_written_again(self):
        self.assertIn("- new on the page: ", self.update())
        with mock.patch.object(files, "write", side_effect=files.write) as write:
            self.assertNotIn("new on the page", self.update())
        written = [call.args[0] for call in write.call_args_list]
        self.assertEqual([path for path in written if path.startswith("docs")], [])

    def test_each_place_is_reported_once(self):
        found = {
            ("OLD-N01", "C431", variant): (None, record(f"OLD-N01 11.0.0.1(C431E1{variant}P1)"))
            for variant in ("R1", "R2")
        }
        self.replace("stock.newest", lambda records: found)
        self.assertIn("- phone without a name: OLD-N01 C431\n", self.update() + "\n")

    def test_the_run_ends_without_touching_the_page_when_going_on_is_hopeless(self):
        self.update()
        page = Path(catalog.CATALOG).read_text()
        Path(update.LANES).write_text("{}")

        def lose_connection(server, index, records, wanted):
            self.refresh_all(
                server, index, records, [lane for lane in wanted if "NEW" in lane.model]
            )
            if wanted[0].model == "PTP-N49":
                raise problem
            return {}

        for problem in GaveUp("gave up"), KeysRefused("no"):
            Path(update.SCAN).write_text('{"next": 12, "retry": []}')
            with (
                self.subTest(problem=problem),
                mock.patch("honorfw.match.refresh_all", lose_connection),
                self.assertRaises(type(problem)),
            ):
                self.update()
            self.assertIn('"next": 15', Path(update.SCAN).read_text())
            for path in update.LANES, update.BUILDS:
                self.assertIn("NEW-N01 C431 def/eea R2", Path(path).read_text())
            self.assertEqual(Path(catalog.CATALOG).read_text(), page)

    def test_trouble_with_older_builds_does_not_keep_the_newest_from_the_page(self):
        lane = Lane("PTP-N49", "C431", "def/eea", "R2")
        for trouble, line in {
            GaveUp("gave up"): f"{catalog.NO_ANSWER}: package 13, {{}}, package 7",
            KeysRefused("no valid keys"): "no valid keys: {}",
            ValueError("a surprise"): "a surprise: BAD-N01, {}",
        }.items():
            self.replace("history.History.ask", mock.Mock(return_value={lane: trouble}))
            Path(catalog.CATALOG).unlink(missing_ok=True)
            Path(update.SCAN).write_text('{"next": 12, "retry": []}')
            with self.subTest(trouble=trouble):
                lines = self.update().splitlines()
                self.assertIn("- " + line.format("older builds of PTP-N49 C431 R2"), lines)
                self.assertEqual(len(list(catalog.builds(catalog.load()))), 2)
                self.assertNotIn('"checked": ""', Path(update.SCAN).read_text())

    def test_older_builds_without_an_answer_are_counted(self):
        silent = [["PTP-LGRP2-OVS 11.0.0.1", f"11.0.0.{number}", "11.0.0.1"] for number in "12"]
        lanes = {"PTP-N49 C431 def/eea R2": {"silent": silent}}
        Path(update.BUILDS).write_text(json.dumps(lanes))
        line = f"- {catalog.NO_ANSWER}: package 13, 2 older builds, package 7\n"
        self.assertIn(line, self.update())

    def test_a_connection_lost_during_the_search_ends_the_run_too(self):
        def lose_connection(client, index, cursor):
            self.scan(client, index, cursor)
            raise GaveUp("gave up")

        self.replace("update.scan", lose_connection)
        with self.assertRaises(GaveUp):
            self.update()
        self.assertIn("12\tPTP-N49-PRELOAD 11.0.0.2(C430R2)", Path(update.PACKAGES).read_text())
        self.assertIn('"next": 15', Path(update.SCAN).read_text())
        self.assertEqual(Path(update.LANES).read_text(), "{}")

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
        self.assertEqual(json.loads(Path(update.SCAN).read_text())["checked"], "")


class OlderBuildsTest(InClone):
    """All builds of two phones on their way to the page, run after run. HONOR's two servers, the
    scan and the clock are replaced."""

    NEWEST = (
        Record(
            "BKQ-N49 10.0.0.160(C185E4R2P1)",
            (25, 22, 23),
            State(
                "BKQ-LGRP2-OVS 10.0.0.160",
                "BKQ-N49-CUST 10.0.0.4(C185)",
                "BKQ-N49-PRELOAD 10.0.0.1(C185R2)",
            ),
        ),
        Record(
            "MTN-AN80 10.0.0.135(C00E130R103P1)",
            (35, 36, 33),
            State(
                "MTN-LGRP7-CHN 10.0.0.135",
                "MTN-AN80-CUST 10.0.0.130(C00)",
                "MTN-AN80-PRELOAD 10.0.0.1(C00R103)",
            ),
        ),
    )
    LANES = (
        Lane("BKQ-N49", "C185", "def/meafnaf", "R2"),
        Lane("MTN-AN80", "C00", "all/cn", "R103"),
    )
    OLDER = {
        21: "BKQ-LGRP2-OVS 10.0.0.150",
        26: "BKQ-LGRP2-OVS 11.0.0.107BETA(SP6)",
        31: "MTN-LGRP7-CHN 10.0.0.112",
        32: "MTN-AN80-CUST 10.0.0.111(C00)",
    }
    MAGIC8, X70 = f"{catalog.LISTS}/magic8.json", f"{catalog.LISTS}/x70.json"

    def setUp(self):
        names = dict(self.OLDER)
        for each in self.NEWEST:
            names |= zip(each.ids, astuple(each.state))
        lines = (f"{number}\t{names[number]}\tdef/meafnaf\n" for number in sorted(names))
        self.prepare("".join(lines), next_id=100)
        match.save(update.LANES, dict(zip(self.LANES, self.NEWEST)))
        history = History(update.BUILDS, Gone(mock.Mock(), update.GONE))
        for lane, each, bases in zip(self.LANES, self.NEWEST, ((21, 26), (31,))):
            history.lanes[lane].known |= {
                replace(each.state, base=names[number]) for number in bases
            }
        history.lanes[self.LANES[1]].known = {
            replace(self.NEWEST[1].state, base=names[31], cust=names[32])
        }
        history.save()
        self.cdn, self.offer_all = CountingServer({}), True
        self.today = datetime(2026, 12, 28)  # in week 53
        release = properties(os_version="16", security_patch="2026-02-01")
        firmware = Firmware().add("vbmeta_system", release, (RAW, [(0, 1)])).zip()
        for number, name in names.items():
            role = next((role for role in ("cust", "preload") if role.upper() in name), "base")
            self.cdn.add_package(number, role, firmware)
        for target, replacement in {
            "update.scan": lambda *arguments: {},
            "update.datetime": mock.Mock(now=lambda zone: self.today.replace(tzinfo=zone)),
            "history.CLEARED": 0,
        }.items():
            self.replace(target, replacement)

    def recovery(self, model: str, vendor_country: str, state: State) -> Offer | Refusal:
        """The update server. It repeats the newest build of both phones, or knows only one."""
        for each in self.NEWEST if self.offer_all else self.NEWEST[:1]:
            if state == each.state:
                return Offer(each.state, each.ids, each.build)
        return Refusal.UNREGISTERED

    def run_again(self) -> str:
        """Returns the summary. The requests of this run are in self.cdn.asked."""
        self.cdn.asked.clear()
        return self.update(self.cdn, self, questions=0)

    def looked_up(self) -> set[int]:
        """The packages whose file list was read."""
        return {number for number, first, _ in self.cdn.asked if first is None}

    def listed(self, path: str = "") -> list[str]:
        """The versions in one list, or in all."""
        lists = json.loads(Path(path).read_text()) if path else catalog.load_lists()
        return [build["version"] for _, _, build in catalog.builds(lists)]

    def in_catalog(self) -> list[str]:
        """The versions that everybody gets who asks for none."""
        return [build["version"] for _, _, build in catalog.builds(catalog.load())]

    def test_all_known_builds_are_published(self):
        summary = self.run_again()
        self.assertEqual(
            self.listed(self.MAGIC8), ["11.0.0.107BETA(SP6)", "10.0.0.160", "10.0.0.150"]
        )
        self.assertEqual(self.listed(self.X70), ["10.0.0.135", "10.0.0.112"])
        self.assertEqual(self.in_catalog(), ["10.0.0.160", "10.0.0.135"])
        self.assertEqual(
            json.loads(Path(catalog.PHONES).read_text()),
            [
                {
                    "name": "Magic",
                    "phones": [
                        {"name": "Magic8", "file": "magic8", "numbers": ["BKQ-N49", "BKQ-NX9"]}
                    ],
                },
                {
                    "name": "X",
                    "phones": [{"name": "X70", "file": "x70", "numbers": ["MTN-AN80"]}],
                },
            ],
        )
        self.assertEqual(
            summary.splitlines(),
            [
                "- 0 new packages, up to id 99",
                "- 0 questions about older builds, the next run goes on",
                "- 2 builds in the catalog, 2 of them new",
                "- 5 builds in all lists, 5 of them new, 0 gone",
                "- new on the page: Magic8 (BKQ-N49 C185), X70 (MTN-AN80 C00)",
            ],
        )
        numbers = [number for number, _, _ in self.cdn.asked]
        self.assertEqual(set(numbers), {*self.OLDER, 22, 23, 25, 33, 35, 36})
        self.assertLessEqual(self.looked_up(), set(numbers))

    def test_the_next_run_only_checks_what_is_published(self):
        self.run_again()
        with mock.patch.object(files, "write", side_effect=files.write) as write:
            summary = self.run_again()
        self.assertIn("- 2 builds in the catalog, 0 of them new\n", summary)
        self.assertIn("- 5 builds in all lists, 0 of them new, 0 gone", summary)
        written = [call.args[0] for call in write.call_args_list]
        self.assertEqual([path for path in written if path.startswith("docs")], [])
        # All files of the newest builds, and of the others those that have their turn in week 53
        self.assertCountEqual(
            self.cdn.asked, [(number, 0, 0) for number in (22, 23, 25, 33, 35, 36, 21)]
        )

    def test_a_run_for_older_builds_only_goes_on_with_those(self):
        """It searches and publishes, but it is not the check of the week."""
        self.run_again()
        scan = {"next": 100, "retry": [7], "checked": "2026-12-21", "behind": True}
        Path(update.SCAN).write_text(json.dumps(scan))
        for questions, is_behind in (0, True), (100, False):
            with (
                mock.patch("honorfw.update.scan") as look_for_new,
                mock.patch("honorfw.match.refresh_all") as ask_for_newer,
            ):
                summary = self.update(self.cdn, self, questions, only_older=True)
            look_for_new.assert_not_called()
            ask_for_newer.assert_not_called()
            self.assertEqual(
                json.loads(Path(update.SCAN).read_text()), scan | {"behind": is_behind}
            )
            self.assertIn("- 5 builds in all lists, 0 of them new, 0 gone", summary)
        self.assertRegex(summary, r"- [1-9]\d* questions about older builds\n")

    def test_a_new_build_is_added_with_a_request_for_nothing_else(self):
        self.run_again()
        with open(update.PACKAGES, "a") as packages:
            packages.write("40\tMTN-LGRP7-CHN 10.0.0.120\t\n")
        history = History(update.BUILDS, Gone(mock.Mock(), update.GONE))
        state = replace(self.NEWEST[1].state, base="MTN-LGRP7-CHN 10.0.0.120")
        history.lanes[self.LANES[1]].known.add(state)
        history.save()
        self.cdn.files |= {
            url.replace("/v31/", "/v40/"): content for url, content in self.cdn.files.items()
        }
        summary = self.run_again()
        self.assertIn("- 6 builds in all lists, 1 of them new, 0 gone", summary)
        self.assertEqual(self.listed(self.X70), ["10.0.0.135", "10.0.0.120", "10.0.0.112"])
        self.assertEqual(self.looked_up(), {40})

    def test_a_build_with_a_deleted_file_goes_until_the_file_is_there_again(self):
        self.run_again()
        deleted = {url: file for url, file in self.cdn.files.items() if "/v21/" in url}
        for url in deleted:
            del self.cdn.files[url]
        summary = self.run_again()
        self.assertIn("- 4 builds in all lists, 0 of them new, 1 gone", summary)
        self.assertNotIn("21", summary)
        for day, is_due in (datetime(2027, 1, 12), False), (datetime(2027, 2, 2), True):
            self.today = day
            self.run_again()
            self.assertEqual(self.listed(self.MAGIC8), ["11.0.0.107BETA(SP6)", "10.0.0.160"])
            self.assertEqual(Path(update.GONE).read_text(), "21\n")
            self.assertEqual(21 in {number for number, _, _ in self.cdn.asked}, is_due)
        self.cdn.files |= deleted
        self.assertIn("- 5 builds in all lists, 1 of them new, 0 gone", self.run_again())
        self.assertEqual(Path(update.GONE).read_text(), "")

    def test_very_many_published_files_cannot_be_gone_at_once(self):
        self.run_again()
        before = {path: path.read_text() for path in Path("docs/data").rglob("*.json")}
        files_there, self.cdn.files = self.cdn.files, {}
        with mock.patch.object(catalog, "TOO_MANY", 6):
            summary = self.run_again()
        self.assertIn("so many published files cannot be gone at once, so they stay: 7", summary)
        after = {path: path.read_text() for path in Path("docs/data").rglob("*.json")}
        self.assertEqual((after, Path(update.GONE).read_text()), (before, ""))
        with mock.patch.object(catalog, "TOO_MANY", 7):  # so few may well be gone
            self.run_again()
        self.assertEqual(Path(update.GONE).read_text(), "21\n22\n23\n25\n33\n35\n36\n")
        self.cdn.files = files_there

    def test_the_next_older_build_goes_to_the_catalog_when_the_newest_has_lost_a_file(self):
        self.run_again()
        Path(update.GONE).write_text("36\n")
        for _ in range(2):
            summary = self.run_again()
            self.assertEqual(self.in_catalog(), ["10.0.0.160", "10.0.0.112"])
            self.assertIn("- the file of package 36 is gone: MTN-AN80 C00 R103", summary)
            asked = {number for number, _, _ in self.cdn.asked}
            self.assertNotIn(36, asked)
        self.assertLessEqual({31, 32, 33}, asked)  # since it is in the catalog

    def test_an_older_line_of_firmware_is_on_the_page_but_not_in_the_catalog(self):
        self.run_again()
        # Another phone has the number of the first one printed on it
        refresh = {"name": "X70 Refresh", "series": "X", "models": {"MTN-AN85": "MTN-AN80"}}
        Path(update.DEVICES).write_text(json.dumps([*DEVICES, refresh]))
        history = History(update.BUILDS, Gone(mock.Mock(), update.GONE))
        with open(update.PACKAGES, "a") as packages:
            for number, model, tag in (41, "MTN-AN80", "CHNC00"), (43, "MTN-AN85", "C00"):
                names = f"{model}-CUST 10.0.0.111({tag})", f"{model}-PRELOAD 10.0.0.1({tag}R1)"
                for part, role in enumerate(("cust", "preload")):
                    packages.write(f"{number + part}\t{names[part]}\tall/cn\n")
                    self.cdn.add_package(number + part, role, b"part")
                lane = Lane(model, tag, "all/cn", "R1")
                history.lanes[lane].known.add(State(self.OLDER[31], *names))
        history.save()
        summary = self.run_again()
        self.assertEqual(self.in_catalog(), ["10.0.0.160", "10.0.0.135"])
        phones = [phone for series in catalog.load()["series"] for phone in series["models"]]
        self.assertEqual([phone["name"] for phone in phones], ["Magic8", "X70"])
        self.assertEqual(self.listed(self.X70), ["10.0.0.135", "10.0.0.112", "10.0.0.112"])
        self.assertEqual(self.listed(f"{catalog.LISTS}/x70-refresh.json"), ["10.0.0.112"])
        self.assertIn(
            "- new on the page: X70 (MTN-AN80 CHNC00), X70 Refresh (MTN-AN85 C00)", summary
        )
        self.assertNotIn("not on the page", summary)

    def test_a_listed_build_is_checked_as_soon_as_honor_offers_it(self):
        newest = self.NEWEST[1]
        older = replace(newest.state, base=self.OLDER[31], cust=self.OLDER[32])
        self.NEWEST = (
            self.NEWEST[0],
            Record("MTN-AN80 10.0.0.112(C00E111R103P1)", (31, 32, 33), older),
        )
        match.save(update.LANES, dict(zip(self.LANES, self.NEWEST)))
        history = History(update.BUILDS, Gone(mock.Mock(), update.GONE))
        history.lanes[self.LANES[1]].known.add(newest.state)
        history.save()
        self.run_again()
        self.assertEqual(self.in_catalog(), ["10.0.0.160", "10.0.0.112"])
        self.assertEqual(self.listed(self.X70), ["10.0.0.135", "10.0.0.112"])
        self.NEWEST = self.NEWEST[0], newest
        match.save(update.LANES, dict(zip(self.LANES, self.NEWEST)))
        self.run_again()
        self.assertEqual(self.in_catalog(), ["10.0.0.160", "10.0.0.135"])
        self.assertLessEqual({35, 36, 33}, {number for number, _, _ in self.cdn.asked})
        self.assertEqual(self.looked_up(), set())

    def test_silence_deletes_nothing(self):
        self.run_again()
        before = {path: path.read_text() for path in Path("docs/data").rglob("*.json")}
        self.cdn.silent = range(100)
        summary = self.run_again()
        after = {path: path.read_text() for path in Path("docs/data").rglob("*.json")}
        self.assertEqual(after, before)
        packages = ", ".join(f"package {number}" for number in (22, 23, 25, 33, 35, 36))
        self.assertIn(f"- {catalog.NO_ANSWER}: {packages}, 1 packages of older builds", summary)

    def test_silence_deletes_nothing_from_a_catalog_without_dates_either(self):
        self.run_again()
        for path in [catalog.PHONES, self.MAGIC8, self.X70]:
            Path(path).unlink()
        before, get = Path(catalog.CATALOG).read_text(), self.cdn.get

        def silent_zip(url: str, first: int | None = None, last: int | None = None) -> Reply:
            """The newest base does not answer, only its file list does."""
            if "/v25/" in url and first is not None:
                get(url, first, last)
                raise Unanswered("timeout")
            return get(url, first, last)

        with mock.patch.object(self.cdn, "get", silent_zip):
            summary = self.run_again()
        self.assertEqual(Path(catalog.CATALOG).read_text(), before)
        self.assertEqual(len(self.listed()), 5)
        self.assertIn(f"- {catalog.NO_ANSWER}: package 25", summary)
        self.assertNotIn("new on the page", summary)
        # What is in the catalog is not looked up, but for the day that a file has not told
        self.assertEqual(self.looked_up(), {25, *self.OLDER})
        self.assertCountEqual(
            [question for question in self.cdn.asked if question[0] == 25],
            [(25, 0, 0), (25, None, None)],
        )

    def test_a_run_that_is_cut_off_keeps_its_work(self):
        orphan = Path(catalog.LISTS, "old-phone.json")
        orphan.parent.mkdir()
        orphan.write_text('{"files": {}, "series": []}')
        for url in [url for url in self.cdn.files if "/v21/" in url]:
            del self.cdn.files[url]
        self.cdn.silent, self.cdn.trouble = {31}, GaveUp("gave up")
        with self.assertRaises(GaveUp):
            self.run_again()
        self.assertEqual({path.stem for path in orphan.parent.iterdir()}, {"magic8", "old-phone"})
        self.assertEqual(Path(update.GONE).read_text(), "21\n")
        for path in catalog.PHONES, catalog.CATALOG:
            self.assertFalse(Path(path).exists())
        self.assertNotIn("2026-12-28", Path(update.SCAN).read_text())
        self.cdn.silent = ()
        self.today = datetime(2027, 1, 12)
        self.assertIn("- 4 builds in all lists, 2 of them new, 0 gone", self.run_again())
        self.assertEqual(self.looked_up(), {31, 32, 33, 35, 36})
        self.assertEqual({path.stem for path in orphan.parent.iterdir()}, {"magic8", "x70"})
        self.assertIn("2027-01-12", Path(update.SCAN).read_text())

    def test_a_phone_that_honor_offers_nothing_for_has_its_newest_known_build_in_the_catalog(self):
        self.offer_all = False
        match.save(update.LANES, {self.LANES[0]: self.NEWEST[0]})
        summary = self.run_again()
        self.assertEqual(self.in_catalog(), ["10.0.0.160", "10.0.0.112"])
        self.assertNotIn("MTN-AN80 C00 R103", summary)

    def test_trouble_with_older_builds_is_one_line(self):
        for number in 21, 26, 31:
            self.cdn.add_package(number, "cust", b"")
        self.assertIn(
            "- HONOR has no full base package: 3 older builds left out, "
            "such as BKQ-N49 C185 R2 10.0.0.150",
            self.run_again().splitlines(),
        )
        self.assertEqual(self.listed(), ["10.0.0.160", "10.0.0.135"])


if __name__ == "__main__":
    unittest.main()
