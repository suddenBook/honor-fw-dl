import json
import tempfile
import unittest
from dataclasses import astuple, replace
from pathlib import Path
from unittest import mock

from honorfw import match
from honorfw.api import KeysRefused, Offer, Refusal, State
from honorfw.http import GaveUp, Unanswered
from honorfw.index import Index
from honorfw.match import (
    FACTORY,
    AskedOnce,
    Lane,
    Record,
    candidates,
    combinations,
    lanes,
    refresh,
    refresh_all,
    serves,
)
from honorfw.versions import parse

LANE = Lane("MTN-AN80", "C00", "all/cn", "R103")
OTHER_VARIANT = Lane("MTN-AN80", "C00", "all/cn", "R201")


def index_of(*uploads: str) -> Index:
    """An index of uploads written as "id version name"; the vendor follows from the region."""
    vendors = {"C00": "all/cn", "C01": "cmcc/cn", "C735": "demo/cn", "C431": "def/eea"}
    vendors |= {"C636": "def/spcseas", "C94": "def/tr", "C25": "claro/la", "C819": "demo/normal"}
    vendors |= {"C217": "all/cn"}
    index = Index()
    for upload in uploads:
        id, version = upload.split(" ", 1)
        region = version.partition("(")[2].rstrip(")").partition("R")[0]
        index.add(int(id), version, vendors.get(region[region.rfind("C") :], ""))
    return index


def mtn(base: str, cust: str, preload: str) -> State:
    """The state of an MTN-AN80 in China."""
    return State(
        f"MTN-LGRP7-CHN {base}", f"MTN-AN80-CUST {cust}(C00)", f"MTN-AN80-PRELOAD {preload}"
    )


FIRST = mtn("10.0.0.112", "10.0.0.111", "10.0.0.1(C00R103)")
SECOND = mtn("10.0.0.135", "10.0.0.130", "10.0.0.1(C00R103)")
THIRD = mtn("11.0.0.112", "11.0.0.112", "11.0.0.1(C00R103)")
HISTORY = (
    "100 MTN-LGRP7-CHN 10.0.0.112",
    "101 MTN-AN80-CUST 10.0.0.111(C00)",
    "102 MTN-AN80-PRELOAD 10.0.0.1(C00R103)",
    "103 MTN-AN80-PRELOAD 10.0.0.1(C00R201)",
    "500 MTN-LGRP7-CHN 10.0.0.135",
    "501 MTN-AN80-CUST 10.0.0.130(C00)",
)


class FakeServer:
    """Knows a series of releases of the MTN-AN80 and offers the next one, or the last one again."""

    step = 1

    def __init__(self, *releases: State) -> None:
        self.releases = list(releases)
        self.answers: dict[State, Refusal | Exception] = {}
        self.asked: list[State] = []

    def recovery(self, model: str, vendor_country: str, state: State) -> Offer | Refusal:
        self.asked.append(state)
        answer = self.answers.get(state)
        if isinstance(answer, Exception):
            raise answer
        known = (model, vendor_country) == ("MTN-AN80", "all/cn") and state in self.releases
        if answer or not known:
            return answer or Refusal.UNREGISTERED
        return self.offer(min(self.releases.index(state) + self.step, len(self.releases) - 1))

    def offer(self, number: int) -> Offer:
        return Offer(self.releases[number], (number, number, number), f"build {number}")


class LanesTest(unittest.TestCase):
    index = index_of(
        "1 MTN-AN80-PRELOAD 10.0.0.1(C00R103)",
        "2 MTN-AN80-PRELOAD 10.0.0.2(C00R103)",
        "3 LGE-AN00-PRELOAD 9.0.0.9(CHNC00R7)",
        "4 BKQ-N19-PRELOAD 10.0.0.1(LAMC25R1)",
        "5 MTN-AN80-PRELOAD 10.0.0.1(C735R103)",
        "6 BSN-N51-PRELOAD 10.0.0.1(DEMC819R1)",
        "7 MTN-AN80-PRELOAD 9.0.0.1(ENTC217R10)",
        "8 BKQ-ANXX-PRELOAD 11.0.0.1(C00R101)",
        "9 TAG-560-PRELOAD 7.1.0.7(C00R1)",
        "10 MTN-AN80-CUST 10.0.0.130(C00)",
        "11 MTN-LGRP7-CHN 10.0.0.135",
    )

    def test_every_device_with_a_model_number_of_its_own_has_lanes(self):
        self.assertEqual(
            lanes(self.index, {}),
            [
                Lane("BKQ-N19", "LAMC25", "claro/la", "R1"),
                Lane("BSN-N51", "DEMC819", "demo/normal", "R1"),
                Lane("LGE-AN00", "CHNC00", "all/cn", "R7"),
                LANE,
                Lane("MTN-AN80", "C735", "demo/cn", "R103"),
                Lane("MTN-AN80", "ENTC217", "all/cn", "R10"),
                Lane("TAG-560", "C00", "all/cn", "R1"),
            ],
        )

    def test_a_phone_known_only_by_its_cust_has_one_lane(self):
        index = index_of("1 MTN-LGRP7-CHN 10.0.0.112", "2 MTN-AN80-CUST 10.0.0.111(C00)")
        self.assertEqual(lanes(index, {}), [replace(LANE, variant=FACTORY)])

    def test_a_shared_cust_names_no_phone(self):
        index = index_of("1 MTN-ANXX-CUST 10.0.0.111(C00)", "2 MTN-N21-CUST 11.0.0.5(C901)")
        self.assertEqual(lanes(index, {}), [])

    def test_a_whole_package_names_no_phone(self):
        index = index_of("1 MTN-LGRP7-CHN 10.0.0.112 + MTN-AN80-CUST 10.0.0.111(C00)")
        self.assertEqual(lanes(index, {}), [])

    def test_a_variant_that_the_server_has_confirmed_is_a_lane_like_any_other(self):
        index = index_of("1 MTN-AN80-CUST 10.0.0.111(C00)")
        records = {LANE: Record("build 0", (0, 0, None), FIRST)}
        self.assertEqual(lanes(index, records), [LANE])
        self.assertEqual(lanes(index, {LANE: Record()}), [replace(LANE, variant=FACTORY)])

    def test_a_cust_tells_which_phones_it_serves(self):
        self.assertTrue(serves(parse("MTN-ANXX-CUST 10.0.0.111(C00)"), LANE))
        self.assertFalse(serves(parse("MTN-NXX-CUST 10.0.0.111(C901)"), LANE))

    def test_a_cust_for_several_regions_serves_no_company_with_the_same_number(self):
        shared = parse("MTN-N21-CUST 10.0.0.5(C901)")
        self.assertTrue(serves(shared, Lane("MTN-N21", "C185", "def/meafnaf", "R1")))
        self.assertFalse(serves(shared, Lane("MTN-N21", "ENTC185", "all/cn", "R1")))


class CandidatesTest(unittest.TestCase):
    def first(self, lane: Lane, *uploads: str) -> list[str]:
        """The numbers of the best guess."""
        state = next(candidates(lane, index_of(*uploads)))
        return [text.split(" ")[1] for text in (state.base, state.cust, state.preload)]

    def test_a_release_with_a_preload_of_the_lane_comes_first_then_the_newest(self):
        self.assertEqual(list(candidates(LANE, index_of(*HISTORY))), [FIRST, SECOND])

    def test_a_base_without_new_parts_goes_with_the_parts_from_before(self):
        states = list(candidates(LANE, index_of(*HISTORY, "900 MTN-LGRP7-CHN 10.0.0.150(SP1)")))
        self.assertEqual(states[2], mtn("10.0.0.150(SP1)", "10.0.0.130", "10.0.0.1(C00R103)"))

    def test_a_test_base_counts_like_any_other_but_is_no_release(self):
        index = index_of(*HISTORY, "900 MTN-LGRP7-CHN 10.0.0.150(log)")
        test = mtn("10.0.0.150(log)", "10.0.0.130", "10.0.0.1(C00R103)")
        self.assertEqual(list(candidates(LANE, index)), [FIRST, SECOND, test])
        self.assertEqual(list(candidates(LANE, index.releases())), [FIRST, SECOND])

    def test_a_whole_package_is_no_part_of_a_release(self):
        whole = "502 MTN-LGRP7-CHN 10.0.0.140 + MTN-AN80-CUST 10.0.0.140(C00)"
        self.assertEqual(list(candidates(LANE, index_of(*HISTORY, whole))), [FIRST, SECOND])

    def test_other_releases_come_newest_first_with_the_highest_versions(self):
        states = candidates(
            LANE,
            index_of(
                *HISTORY,
                "700 MTN-AN80-CUST 10.0.0.111(C00)",
                "900 MTN-LGRP7-CHN 10.0.0.150",
                "1200 MTN-LGRP7-CHN 10.0.0.160",
            ),
        )
        bases = [state.base.split(" ")[1] for state in states if state.cust.endswith(".130(C00)")]
        self.assertEqual(bases, ["10.0.0.135", "10.0.0.160", "10.0.0.150"])

    def test_a_part_belongs_to_the_base_before_it(self):
        lane = Lane("YAG-W09", "C94", "def/tr", "R102")
        uploads = (
            "843201 YAG-LGRP22-OVS 10.0.0.112",
            "843204 YAG-W09-CUST 10.0.0.1(C94)",
            "843205 YAG-W09-PRELOAD 10.0.0.2(C94R102)",
            "843207 YAG-LGRP22-OVS 10.0.0.109",
        )
        self.assertEqual(self.first(lane, *uploads)[0], "10.0.0.112")

    def test_older_releases_end_with_the_base(self):
        lane = Lane("LGE-AN00", "CHNC00", "all/cn", "R7")
        uploads = (
            "586636 LGE-LGRPG1-CHN 9.0.0.175",
            "637644 LGE-AN00-CUST 9.0.0.187(CHNC00)",
            "637646 LGE-AN00-PRELOAD 9.0.0.9(CHNC00R7)",
            "637660 LGE-LGRPG1-CHN 9.0.0.187",
        )
        self.assertEqual(self.first(lane, *uploads)[0], "9.0.0.187")

    def test_a_cust_has_the_system_version_of_its_base_and_no_higher_number(self):
        others = "MTN-AN80-CUST 10.0.0.120(C00)", "MTN-AN80-CUST 9.0.0.100(C00)"
        for cust in others:
            with self.subTest(cust=cust):
                index = index_of(
                    "100 MTN-LGRP7-CHN 10.0.0.112",
                    f"101 {cust}",
                    "102 MTN-AN80-PRELOAD 10.0.0.1(C00R103)",
                )
                self.assertEqual(list(candidates(LANE, index)), [])

    def test_the_cust_of_a_demo_unit_may_have_a_higher_number_than_its_base(self):
        uploads = (
            "100 HLN-LGRP7-CHN 11.0.0.111(SP20)",
            "101 HLN-AN00-CUST 11.0.0.113({tag})",
            "102 HLN-AN00-PRELOAD 11.0.0.2({tag}R101)",
        )
        for tag, vendor_country, count in ("C735", "demo/cn", 1), ("C00", "all/cn", 0):
            with self.subTest(tag=tag):
                lane = Lane("HLN-AN00", tag, vendor_country, "R101")
                index = index_of(*(upload.format(tag=tag) for upload in uploads))
                self.assertEqual(len(list(candidates(lane, index))), count)

    def test_company_editions_in_china_run_on_bases_of_their_own(self):
        lane = Lane("BVL-AN00", "ENTC217", "all/cn", "R201")
        uploads = (
            "100 BVL-LGRP1-CHN 9.0.0.230",
            "101 BVL-LGRP1-ENT 9.0.0.223",
            "110 BVL-AN00-CUST 9.0.0.1(ENTC217)",
            "111 BVL-AN00-PRELOAD 9.0.0.1(ENTC217R201)",
            "112 BVL-LGRP1-CHN 9.0.0.230",
        )
        self.assertEqual(self.first(lane, *uploads)[0], "9.0.0.223")
        special = Lane("BVL-AN00", "GDAC01", "all/cn", "R201")
        uploads = [upload.replace("ENTC217", "GDAC01") for upload in uploads]
        index = Index()
        for upload in uploads:
            id, version = upload.split(" ", 1)
            index.add(int(id), version, "all/cn" if "GDAC01" in version else "")
        self.assertEqual(next(candidates(special, index)).base, "BVL-LGRP1-CHN 9.0.0.230")

    def test_a_company_edition_abroad_runs_on_the_bases_of_its_market(self):
        lane = Lane("ELN-L09", "ENTC215", "egovcensus/iq", "R1")
        uploads = (
            "100 ELN-LGRP11-ENT 7.1.0.167",
            "101 ELN-LGRP2-OVS 7.1.0.167",
            "102 ELN-L09-CUST 7.1.0.7(ENTC215)",
            "103 ELN-L09-PRELOAD 7.1.0.1(ENTC215R1)",
        )
        guess = next(candidates(lane, index_of(*uploads)))
        self.assertEqual(guess.base, "ELN-LGRP2-OVS 7.1.0.167")

    def test_a_part_goes_with_the_last_base_that_it_fits(self):
        lane = Lane("MRK-AN00", "C735", "demo/cn", "R101")
        uploads = (
            "100 MRK-LGRP1-CHN 10.0.0.145",
            "400 MRK-LGRP1-CHN 11.0.0.112",
            "500 MRK-AN00-CUST 10.0.0.146(C735)",
            "501 MRK-AN00-PRELOAD 10.0.0.2(C735R101)",
        )
        self.assertEqual(self.first(lane, *uploads)[0], "10.0.0.145")

    def test_a_preload_may_be_one_system_version_behind(self):
        for number, count in {"11.0.0.1": 0, "10.0.0.1": 1, "9.0.0.2": 1, "8.0.0.4": 0}.items():
            with self.subTest(number=number):
                index = index_of(*HISTORY[:2], f"102 MTN-AN80-PRELOAD {number}(C00R103)")
                self.assertEqual(len(list(candidates(LANE, index))), count)

    def test_the_base_line_is_the_one_uploaded_along_with_the_model(self):
        uploads = (
            "100 ABR-LGRP10-OVS 9.0.0.280",
            "101 ABR-L31-CUST 9.0.0.5(C431)",
            "102 ABR-L31-PRELOAD 9.0.0.1(C431R3)",
            "120 ABR-LGRP8-OVS 9.0.0.243",
            "121 ABR-N31-CUST 9.0.0.6(C431)",
            "122 ABR-N31-PRELOAD 9.0.0.1(C431R2)",
        )
        expected = ("ABR-L31", "R3", "9.0.0.280"), ("ABR-N31", "R2", "9.0.0.243")
        for model, variant, number in expected:
            with self.subTest(model=model):
                lane = Lane(model, "C431", "def/eea", variant)
                self.assertEqual(self.first(lane, *uploads)[0], number)

    def test_all_regions_of_a_model_tell_its_base_line(self):
        lane = Lane("ABR-L31", "C605", "def/la", "R3")
        uploads = (
            "100 ABR-LGRP10-OVS 9.0.0.280",
            "101 ABR-L31-CUST 9.0.0.5(C431)",
            "450 ABR-LGRP8-OVS 9.0.0.243",
            "500 ABR-L31-CUST 9.0.0.5(C605)",
            "501 ABR-L31-PRELOAD 9.0.0.1(C605R3)",
        )
        self.assertEqual(self.first(lane, *uploads)[0], "9.0.0.280")

    def test_a_model_without_a_base_line_of_its_name_runs_on_that_of_another(self):
        lane = Lane("NAA-L32", "C636", "def/spcseas", "R201")
        uploads = (
            "100 NLA-LGRP20-OVS 9.0.0.273",
            "101 NAA-L32-CUST 9.0.0.4(C636)",
            "102 NAA-L32-PRELOAD 9.0.0.1(C636R201)",
            "300 NLA-L32-CUST 9.0.0.4(C636)",
            "400 GFY-LGRP10-OVS 9.0.0.280",
        )
        guess = next(candidates(lane, index_of(*uploads)))
        self.assertEqual(guess.base, "NLA-LGRP20-OVS 9.0.0.273")

    def test_a_base_line_named_after_no_model_serves_similar_ones(self):
        lane = Lane("LGE-AN00", "CHNC00", "all/cn", "R7")
        uploads = (
            "100 VER-LGRPG1-CHN 9.0.0.187",
            "110 LGE-LGRPG1-CHN 9.0.0.187",
            "118 LGS-LGRPG1-CHN 9.0.0.187",
            "119 LGE-AN00-CUST 9.0.0.187(CHNC00)",
            "120 LGE-AN00-PRELOAD 9.0.0.9(CHNC00R7)",
        )
        guess = next(candidates(lane, index_of(*uploads)))
        self.assertEqual(guess.base, "LGS-LGRPG1-CHN 9.0.0.187")
        lgs_is_a_model = "90 LGS-AN00-CUST 9.0.0.187(CHNC00)"
        guess = next(candidates(lane, index_of(lgs_is_a_model, *uploads)))
        self.assertEqual(guess.base, "LGE-LGRPG1-CHN 9.0.0.187")

    def test_tags_must_match(self):
        uploads = (
            "100 WDY-LGRP7-CHN 7.1.0.226",
            "101 WDY-AN00-CUST 7.1.0.176(C00)",
            "102 WDY-AN00-PRELOAD 7.1.0.2(C00R1)",
            "110 WDYN-LGRP7-CHN 7.1.0.226",
            "111 WDY-AN00-CUST 7.1.0.176(CNC00)",
            "112 WDY-AN00-PRELOAD 7.1.0.2(CNC00R1)",
        )
        states = candidates(Lane("WDY-AN00", "CNC00", "all/cn", "R1"), index_of(*uploads))
        self.assertEqual(
            list(states),
            [
                State(
                    "WDYN-LGRP7-CHN 7.1.0.226",
                    "WDY-AN00-CUST 7.1.0.176(CNC00)",
                    "WDY-AN00-PRELOAD 7.1.0.2(CNC00R1)",
                )
            ],
        )

    def test_shared_custs_are_registered_under_the_name_of_the_lane(self):
        china = Lane("BKQ-AN20", "C00", "all/cn", "R204")
        asia = Lane("BKQ-N49", "C636", "def/spcseas", "R106")
        uploads = (
            "100 BKQ-LGRP1-CHN 11.0.0.125",
            "101 BKQ-ANXX-CUST 11.0.0.120(C00)",
            "102 BKQ-AN20-PRELOAD 11.0.0.1(C00R204)",
            "200 BKQ-LGRP2-OVS 11.0.0.135",
            "201 BKQ-NXX-CUST 11.0.0.8(C901)",
            "202 BKQ-N49-PRELOAD 11.0.0.2(C636R106)",
        )
        index = index_of(*uploads)
        self.assertEqual(next(candidates(china, index)).cust, "BKQ-AN20-CUST 11.0.0.120(C00)")
        self.assertEqual(next(candidates(asia, index)).cust, "BKQ-N49-CUST 11.0.0.8(C636)")

    def test_a_cust_of_another_model_is_never_used(self):
        for model in ("MTN-AN00", "MTN-NXX", "MTN-AN80X", "BKQ-ANXX"):
            with self.subTest(model=model):
                cust = f"101 {model}-CUST 10.0.0.111(C00)"
                self.assertEqual(list(candidates(LANE, index_of(HISTORY[0], cust, HISTORY[2]))), [])

    def test_a_cust_for_several_regions_is_not_for_all(self):
        lane = Lane("BKQ-N49", "C431", "def/eea", "R1")
        uploads = (
            "100 BKQ-LGRP2-OVS 11.0.0.125",
            "101 BKQ-N49-CUST 11.0.0.3(C431)",
            "102 BKQ-N49-PRELOAD 11.0.0.2(C431R1)",
            "103 BKQ-NXX-CUST 11.0.0.8(C901)",
        )
        self.assertEqual(self.first(lane, *uploads)[1], "11.0.0.3(C431)")

    def test_the_factory_preload_is_named_like_those_of_similar_phones(self):
        new = Lane("FAA-AN00", "C00", "all/cn", FACTORY)
        uploads = (
            "10 AAA-AN00-PRELOAD 9.0.0.8(C00R9)",  # too old to tell
            "20 BBB-AN00-PRELOAD 11.0.0.2(C00R102)",
            "21 BBB-AN00-PRELOAD 11.0.0.7(C00R102)",  # not the first one of its phone
            "22 CCC-AN00-PRELOAD 10.0.0.1(C00R101)",
            "23 DDD-AN00-PRELOAD 11.0.0.1(C00R101)",
            "24 EEE-N31-PRELOAD 11.0.0.1(C431R201)",  # another market
            "25 EEE-AN00-PRELOAD 11.0.0.1(C735R101)",  # another edition
            "26 FFF-AN00-PRELOAD 11.0.0.4(C735R104)",
            "30 FAA-LGRP1-CHN 11.0.1.112(SP6)",
            "31 FAA-AN00-CUST 11.0.1.110(C00)",
            "60 FAA-LGRP1-CHN 11.0.1.120",
            "61 FAA-AN00-CUST 11.0.1.115(C00)",
        )
        states = list(candidates(new, index_of(*uploads)))
        self.assertEqual(
            [(state.base.split(" ")[1], state.preload.split(" ")[1]) for state in states],
            [
                ("11.0.1.120", "11.0.1.1(C00R101)"),
                ("11.0.1.112(SP6)", "11.0.1.1(C00R101)"),
                ("11.0.1.120", "11.0.1.2(C00R102)"),
                ("11.0.1.112(SP6)", "11.0.1.2(C00R102)"),
            ],
        )
        confirmed = replace(new, variant="R102")
        names = {state.preload for state in candidates(confirmed, index_of(*uploads))}
        self.assertEqual(names, {"FAA-AN00-PRELOAD 11.0.1.2(C00R102)"})

    def test_factory_names_go_with_the_three_newest_releases(self):
        releases = [f"{n * 100} MTN-LGRP7-CHN 10.0.0.{n}" for n in range(111, 116)]
        custs = [f"{n * 100 + 1} MTN-AN80-CUST 10.0.0.{n}(C00)" for n in range(111, 116)]
        other = "1 BBB-AN00-PRELOAD 10.0.0.1(C00R101)"
        states = candidates(replace(LANE, variant=FACTORY), index_of(other, *releases, *custs))
        self.assertEqual([state.base.split(".")[-1] for state in states], ["115", "114", "113"])

    def test_without_a_base_there_is_nothing_to_guess(self):
        self.assertEqual(list(candidates(LANE, index_of(*HISTORY[1:4]))), [])


class CombinationsTest(unittest.TestCase):
    """What a phone may have had installed so far. The server tells what was real."""

    region = Lane("MTN-N21", "C431", "def/eea", "R2")
    shared = (
        "500 MTN-N21-PRELOAD 9.0.0.1(C431R2)",
        "1000 MTN-LGRP2-OVS 10.0.0.112",
        "1100 MTN-LGRP2-OVS 10.0.0.120",
    )

    def combine(self, lane: Lane, *uploads: str, confirmed: str = "") -> dict[str, int]:
        """The numbers of base, cust and preload of every state, with its id. What the search for
        the newest build would try has to be among them, and a state has to be there as soon as
        its id is."""
        states = combinations(lane, index_of(*uploads), confirmed)
        self.assertLessEqual(set(candidates(lane, index_of(*uploads))), states.keys())
        for state, id in states.items():
            so_far = (upload for upload in uploads if int(upload.split(" ")[0]) <= id)
            self.assertIn(state, combinations(lane, index_of(*so_far), confirmed))
        return {
            " ".join(name.split(" ")[1].partition("(")[0] for name in astuple(state)): id
            for state, id in states.items()
        }

    def test_a_region_may_get_its_cust_six_weeks_after_a_base(self):
        for wait, bases in (30_000, ["10.0.0.112", "10.0.0.120"]), (30_001, ["10.0.0.120"]):
            uploads = *self.shared, f"{1000 + wait} MTN-N21-CUST 10.0.0.5(C431)"
            with self.subTest(wait=wait):
                found = self.combine(self.region, *uploads)
                self.assertEqual(found, {f"{base} 10.0.0.5 9.0.0.1": 1000 + wait for base in bases})
                guesses = list(candidates(self.region, index_of(*uploads)))
                self.assertEqual([state.base for state in guesses], ["MTN-LGRP2-OVS 10.0.0.120"])

    def test_only_a_company_may_get_its_cust_at_any_time(self):
        for tag, vendor_country, market, bases in (
            ("ENTC217", "all/cn", "ENT", ["10.0.0.112", "10.0.0.120"]),
            ("C735", "demo/cn", "CHN", ["10.0.0.120"]),
        ):
            with self.subTest(tag=tag):
                found = self.combine(
                    Lane("MTN-AN80", tag, vendor_country, "R2"),
                    f"500 MTN-AN80-PRELOAD 9.0.0.1({tag}R2)",
                    f"1000 MTN-LGRP7-{market} 10.0.0.112",
                    f"1100 MTN-LGRP7-{market} 10.0.0.120",
                    f"900000 MTN-AN80-CUST 10.0.0.5({tag})",
                )
                self.assertEqual(found, {f"{base} 10.0.0.5 9.0.0.1": 900_000 for base in bases})

    def test_a_preload_may_come_weeks_after_the_other_parts(self):
        found = self.combine(
            self.region,
            *self.shared,
            "1001 MTN-N21-CUST 10.0.0.5(C431)",
            "9000 MTN-N21-PRELOAD 10.0.0.1(C431R2)",
        )
        self.assertEqual(
            found,
            {
                "10.0.0.112 10.0.0.5 9.0.0.1": 1001,
                "10.0.0.112 10.0.0.5 10.0.0.1": 9000,
                "10.0.0.120 10.0.0.5 9.0.0.1": 1100,
                "10.0.0.120 10.0.0.5 10.0.0.1": 9000,
            },
        )

    def test_the_last_cust_counts_even_if_its_number_is_lower(self):
        found = self.combine(
            self.region,
            *self.shared[:2],
            "1001 MTN-N21-CUST 10.0.0.91(C431)",
            "50000 MTN-LGRP2-OVS 10.0.0.120",
            "50001 MTN-N21-CUST 10.0.0.8(C431)",
        )
        self.assertEqual(
            found,
            {
                "10.0.0.112 10.0.0.91 9.0.0.1": 1001,
                "10.0.0.120 10.0.0.91 9.0.0.1": 50_000,
                "10.0.0.120 10.0.0.8 9.0.0.1": 50_001,
            },
        )

    def test_a_release_counts_even_if_the_next_one_follows_at_once(self):
        found = self.combine(
            self.region,
            *self.shared[:2],
            "1001 MTN-N21-CUST 10.0.0.5(C431)",
            "1010 MTN-LGRP2-OVS 10.0.0.120",
            "1011 MTN-N21-CUST 10.0.0.6(C431)",
        )
        self.assertEqual(
            found,
            {
                "10.0.0.112 10.0.0.5 9.0.0.1": 1001,
                "10.0.0.112 10.0.0.6 9.0.0.1": 1011,
                "10.0.0.120 10.0.0.6 9.0.0.1": 1011,
            },
        )

    def test_the_confirmed_preload_counts_even_if_there_is_a_later_one(self):
        confirmed, later = (f"MTN-AN80-PRELOAD 10.0.0.{number}(C00R103)" for number in (1, 2))
        uploads = (
            *HISTORY[:2],
            f"102 {confirmed}",
            f"103 {confirmed}",
            f"200 {later}",
            *HISTORY[4:],
        )
        expected = {
            "10.0.0.112 10.0.0.111 10.0.0.1": 103,
            "10.0.0.112 10.0.0.111 10.0.0.2": 200,
            "10.0.0.135 10.0.0.130 10.0.0.2": 501,
        }
        self.assertEqual(self.combine(LANE, *uploads), expected)
        expected["10.0.0.135 10.0.0.130 10.0.0.1"] = 501
        self.assertEqual(self.combine(LANE, *uploads, confirmed=confirmed), expected)

    def test_a_release_before_all_preloads_goes_with_the_first_and_the_confirmed_one(self):
        first, confirmed = (f"MTN-AN80-PRELOAD 10.0.0.{number}(C00R103)" for number in (1, 2))
        uploads = *HISTORY[:2], *HISTORY[4:], f"40000 {first}", f"50000 {confirmed}"
        expected = {
            "10.0.0.112 10.0.0.111 10.0.0.1": 40_000,
            "10.0.0.135 10.0.0.130 10.0.0.1": 40_000,
            "10.0.0.135 10.0.0.130 10.0.0.2": 50_000,
        }
        self.assertEqual(self.combine(LANE, *uploads), expected)
        expected["10.0.0.112 10.0.0.111 10.0.0.2"] = 50_000
        self.assertEqual(self.combine(LANE, *uploads, confirmed=confirmed), expected)

    def test_a_cust_may_have_a_higher_number_if_it_came_first_or_follows_its_base_at_once(self):
        for id, count in (99, 1), (160, 1), (161, 0):
            cust = f"{id} MTN-AN80-CUST 10.0.0.115(C00)"
            with self.subTest(id=id):
                self.assertEqual(len(self.combine(LANE, HISTORY[0], HISTORY[2], cust)), count)

    def test_only_the_last_cust_before_a_base_can_be_ahead_of_it(self):
        uploads = (
            "10 MTN-AN80-PRELOAD 10.0.0.1(C00R103)",
            "1000 MTN-LGRP7-CHN 10.0.0.139",
            "1001 MTN-AN80-CUST 10.0.0.142(C00)",
            "7000 MTN-LGRP7-CHN 10.0.0.140",
        )
        found = self.combine(LANE, *uploads)
        self.assertEqual(found["10.0.0.140 10.0.0.142 10.0.0.1"], 7000)
        found = self.combine(LANE, *uploads, "5000 MTN-AN80-CUST 10.0.0.138(C00)")
        self.assertNotIn("10.0.0.140 10.0.0.142 10.0.0.1", found)
        self.assertIn("10.0.0.140 10.0.0.138 10.0.0.1", found)


class RefreshTest(unittest.TestCase):
    def test_a_new_lane_is_followed_to_its_newest_build(self):
        server = FakeServer(FIRST, SECOND, THIRD)
        record = refresh(server, LANE, Record(), index_of(*HISTORY))
        self.assertEqual(record, Record("build 2", (2, 2, 2), THIRD, SECOND))
        self.assertEqual(server.asked, [FIRST, SECOND, THIRD])

    def test_a_lane_that_is_up_to_date_takes_one_question(self):
        server = FakeServer(FIRST, SECOND, THIRD)
        record = Record("build 2", (2, 2, 2), THIRD, SECOND)
        self.assertEqual(refresh(server, LANE, record, Index()), record)
        self.assertEqual(server.asked, [THIRD])

    def test_a_new_build_is_found_from_the_last_one(self):
        record = Record("build 0", (0, 0, 0), FIRST, None)
        record = refresh(FakeServer(FIRST, SECOND), LANE, record, Index())
        self.assertEqual(record, Record("build 1", (1, 1, 1), SECOND, FIRST))

    def test_the_state_before_leads_on_while_the_newest_is_not_accepted(self):
        server = FakeServer(FIRST, SECOND, THIRD)
        server.answers[THIRD] = Refusal.NO_PATH
        record = refresh(server, LANE, Record(), index_of(*HISTORY))
        self.assertEqual(record, Record("build 2", (2, 2, 2), THIRD, SECOND))
        self.assertEqual(refresh(server, LANE, record, Index()), record)
        newer = mtn("11.0.0.125", "11.0.0.125", "11.0.0.1(C00R103)")
        server.releases[2:] = [newer]
        self.assertEqual(refresh(server, LANE, record, Index()).state, newer)

    def test_a_known_build_is_never_replaced_by_an_older_one(self):
        record = Record("build 9", (9, 9, 9), THIRD, SECOND)
        # The server has forgotten the build. It then offers nothing, something older for the
        # state before, or something older for a guess.
        for releases in (), (SECOND, FIRST), (FIRST,):
            with self.subTest(releases=len(releases)):
                after = refresh(FakeServer(*releases), LANE, record, index_of(*HISTORY))
                self.assertEqual((after.build, after.state), ("build 9", THIRD))

    def test_of_two_builds_with_the_same_base_the_later_upload_is_newer(self):
        newest = mtn("11.0.0.112", "11.0.0.112", "11.0.0.2(C00R103)")
        record = Record("build 9", (9, 9, 9), newest, THIRD)
        self.assertEqual(refresh(FakeServer(THIRD), LANE, record, Index()), record)

    def test_a_newer_version_counts_even_if_it_was_uploaded_earlier(self):
        record = Record("build 9", (9, 9, 9), SECOND)
        after = refresh(FakeServer(SECOND, THIRD), LANE, record, Index())
        self.assertEqual((after.state, after.ids), (THIRD, (1, 1, 1)))

    def test_a_connected_phone_is_known_by_its_state_alone(self):
        after = refresh(FakeServer(FIRST), LANE, Record(state=FIRST), Index())
        self.assertEqual(after, Record("build 0", (0, 0, 0), FIRST))

    def test_a_package_that_the_server_leaves_out_is_found_by_its_name(self):
        for missing, ids in ((1, 1, None), (1, 1, 104)), ((1, None, 1), (1, 501, 1)):
            server = FakeServer(FIRST, SECOND)
            server.offer = lambda number: Offer(server.releases[number], missing, "build")
            again = "104 MTN-AN80-PRELOAD 10.0.0.1(C00R103)"  # the latest upload counts
            with self.subTest(missing=missing):
                record = refresh(server, LANE, Record(), index_of(*HISTORY, again))
                self.assertEqual((record.state, record.ids), (SECOND, ids))

    def test_a_shared_cust_that_is_left_out_is_found_too(self):
        server = FakeServer(SECOND)
        server.offer = lambda number: Offer(SECOND, (1, None, 1), "build")
        shared = "501 MTN-ANXX-CUST 10.0.0.130(C00)"
        record = refresh(server, LANE, Record(), index_of(*HISTORY[:5], shared))
        self.assertEqual(record.ids, (1, 501, 1))

    def test_an_offer_is_complete_without_a_preload_that_was_never_uploaded(self):
        server = FakeServer(FIRST, THIRD)
        server.offer = lambda number: Offer(server.releases[number], (1, 1, None), "build")
        record = refresh(server, LANE, Record(), index_of(*HISTORY))
        self.assertEqual(record, Record("build", (1, 1, None), THIRD, FIRST))

    def test_a_base_or_cust_that_nobody_knows_makes_an_offer_useless(self):
        for missing in (1, None, 1), (None, 1, 1), (1, None, None):
            server = FakeServer(FIRST, THIRD)
            server.offer = lambda number: Offer(server.releases[number], missing, "build")
            with self.subTest(missing=missing):
                record = refresh(server, LANE, Record(), index_of(*HISTORY))
                self.assertEqual((record.build, len(record.refused)), ("", 2))

    def test_a_build_with_its_preload_is_newer_than_the_same_without(self):
        record = Record("build 0", (0, 0, None), FIRST)
        self.assertEqual(refresh(FakeServer(FIRST), LANE, record, Index()).ids, (0, 0, 0))

    def test_offers_that_go_round_in_circles_come_to_an_end(self):
        server = FakeServer(FIRST, SECOND)
        server.offer = lambda number: Offer(server.releases[number - 1], (1, 1, 1), "build")
        server.recovery = lambda model, vendor_country, state: server.offer(
            server.releases.index(state)
        )
        self.assertEqual(refresh(server, LANE, Record(), index_of(*HISTORY)).build, "build")

    def test_a_test_build_is_not_the_newest_one(self):
        for number in "11.0.0.112(log)", "11.0.0.112BETA(SP1)":
            test = replace(THIRD, base=f"MTN-LGRP7-CHN {number}")
            with self.subTest(number=number):
                server = FakeServer(FIRST, SECOND, test)
                record = refresh(server, LANE, Record(), index_of(*HISTORY))
                self.assertEqual(record, Record("build 1", (1, 1, 1), SECOND, FIRST))

    def test_an_offer_stands_when_the_next_question_gets_no_answer(self):
        server = FakeServer(FIRST, SECOND, THIRD)
        server.answers[SECOND] = Unanswered("timeout")
        record = refresh(server, LANE, Record(), index_of(*HISTORY))
        self.assertEqual(record, Record("build 1", (1, 1, 1), SECOND, FIRST))

    def test_a_guess_that_was_turned_down_waits_for_all_others(self):
        for reason in Refusal:
            with self.subTest(reason=reason), mock.patch.object(match, "GUESSES", 1):
                server, record, index = FakeServer(), Record(), index_of(*HISTORY)
                server.answers = {FIRST: reason, SECOND: reason}
                for _ in range(3):
                    record = refresh(server, LANE, record, index)
                self.assertEqual(server.asked, [FIRST, SECOND, FIRST])
                self.assertEqual(len(record.refused), 1)
                server.releases, server.answers = [SECOND], {}
                self.assertEqual(refresh(server, LANE, record, index).state, SECOND)

    def test_a_guess_without_an_answer_does_not_end_the_search(self):
        server = FakeServer(SECOND)
        server.answers[FIRST] = Unanswered("odd answer")
        self.assertEqual(refresh(server, LANE, Record(), index_of(*HISTORY)).state, SECOND)

    def test_silence_is_raised_if_nothing_was_found(self):
        for known in Record(), Record("build 2", (2, 2, 2), FIRST):
            server = FakeServer()
            server.answers[FIRST] = Unanswered("odd answer")
            with self.subTest(known=known), self.assertRaisesRegex(Unanswered, "odd answer"):
                refresh(server, LANE, known, index_of(*HISTORY))

    def test_the_number_of_guesses_is_limited(self):
        bases = [f"{500 + n} MTN-LGRP7-CHN 10.0.0.{200 + n}" for n in range(20)]
        server = FakeServer()
        record = refresh(server, LANE, Record(), index_of(*HISTORY, *bases))
        self.assertEqual((len(server.asked), len(record.refused)), (12, 12))


class RepeatingServer(FakeServer):
    """Offers every phone the build that it has already, whatever else has been released."""

    step = 0


class LaterReleasesTest(unittest.TestCase):
    """The server does not always lead from an old build to a newer one that it knows as well."""

    known = Record("build 1", (500, 501, 102), SECOND)
    newer = (
        "900 MTN-LGRP7-CHN 11.0.0.112",
        "901 MTN-AN80-CUST 11.0.0.112(C00)",
        "902 MTN-AN80-PRELOAD 11.0.0.1(C00R103)",
    )

    def test_a_newer_release_is_found_all_the_same(self):
        server = RepeatingServer(FIRST, SECOND, THIRD)
        record = refresh(server, LANE, self.known, index_of(*HISTORY, *self.newer))
        self.assertEqual(record, Record("build 2", (2, 2, 2), THIRD, SECOND))
        self.assertEqual(server.asked, [SECOND, THIRD])

    def test_a_phone_that_is_new_to_the_index_gets_there_in_one_run(self):
        server = RepeatingServer(FIRST, SECOND)
        record = refresh(server, LANE, Record(), index_of(*HISTORY))
        self.assertEqual((record.state, server.asked), (SECOND, [FIRST, SECOND]))

    def test_the_known_build_stays_while_nothing_newer_is_released(self):
        server = RepeatingServer(SECOND)
        record = refresh(server, LANE, self.known, index_of(*HISTORY, *self.newer))
        self.assertEqual((record.state, server.asked), (SECOND, [SECOND, THIRD]))

    def test_the_newest_come_first_and_not_all_are_tried(self):
        later = [
            upload
            for n in range(5)
            for upload in (
                f"{900 + n * 10} MTN-LGRP7-CHN 11.0.0.{112 + n}",
                f"{901 + n * 10} MTN-AN80-CUST 11.0.0.{112 + n}(C00)",
            )
        ]
        server = RepeatingServer(SECOND)
        with mock.patch.object(match, "GUESSES", 3):
            refresh(server, LANE, self.known, index_of(*HISTORY, *later))
        numbers = [state.base.rpartition(".")[2] for state in server.asked[1:]]
        self.assertEqual(numbers, ["116", "115", "114"])

    def test_the_release_of_its_own_cust_is_tried_among_newer_bases_of_other_regions(self):
        lane = Lane("VKP-N39", "C819", "demo/normal", "R101")
        uploads = (
            "100 VKP-LGRP2-OVS 10.0.0.105",
            "101 VKP-N39-CUST 10.0.0.3(C819)",
            "102 VKP-N39-PRELOAD 10.0.0.1(C819R101)",
            "300 VKP-LGRP2-OVS 10.0.0.117",
            "301 VKP-N39-CUST 10.0.0.4(C819)",
            *(f"{number} VKP-LGRP2-OVS 10.0.0.{number}" for number in range(400, 410)),
        )
        names = [upload.partition(" ")[2] for upload in uploads]
        known, newer = State(*names[:3]), State(*names[3:5], names[2])
        asked = []

        def recovery(model: str, vendor_country: str, state: State) -> Offer | Refusal:
            asked.append(state.base.rpartition(".")[2])
            return Offer(state, (1, 2, 3), "b") if state in (known, newer) else Refusal.UNREGISTERED

        server = mock.Mock(recovery=recovery)
        with mock.patch.object(match, "GUESSES", 3):
            found = refresh(server, lane, Record("b", (1, 2, 3), known), index_of(*uploads))
        self.assertEqual((found.state, asked), (newer, ["105", "409", "408", "407", "117"]))

    def test_a_phone_keeps_its_preload_however_old_that_is(self):
        old = "MTN-AN80-PRELOAD 9.0.0.1(C00R103)"
        known, newer = replace(SECOND, preload=old), replace(THIRD, preload=old)
        server = RepeatingServer(known, newer)
        record = replace(self.known, state=known)
        found = refresh(server, LANE, record, index_of(*HISTORY[:2], *self.newer[:2], f"1 {old}"))
        self.assertEqual(found.state, newer)

    def test_the_preload_is_that_of_the_variant_the_phone_has_moved_to(self):
        moved = replace(SECOND, preload="MTN-AN80-PRELOAD 10.0.0.1(C00R201)")
        newer = replace(THIRD, preload="MTN-AN80-PRELOAD 11.0.0.2(C00R201)")
        server = RepeatingServer(moved, newer)
        index = index_of(*HISTORY, *self.newer, "903 MTN-AN80-PRELOAD 11.0.0.2(C00R201)")
        found = refresh(server, LANE, replace(self.known, state=moved), index)
        self.assertEqual(found.state, newer)

    def test_a_base_alone_counts_where_no_other_region_shares_it(self):
        patched = mtn("10.0.0.135(SP1)", "10.0.0.130", "10.0.0.1(C00R103)")
        server = RepeatingServer(SECOND, patched)
        index = index_of(*HISTORY, "900 MTN-LGRP7-CHN 10.0.0.135(SP1)")
        self.assertEqual(refresh(server, LANE, self.known, index).state, patched)
        lane = Lane("MTN-N21", "C431", "def/eea", "R2")
        uploads = (
            "100 MTN-LGRP2-OVS 10.0.0.112",
            "101 MTN-N21-CUST 10.0.0.5(C431)",
            "102 MTN-N21-PRELOAD 10.0.0.1(C431R2)",
        )
        names = (upload.partition(" ")[2] for upload in uploads)
        known = Record("build", (100, 101, 102), State(*names))
        server = mock.Mock()
        server.recovery.return_value = Offer(known.state, known.ids, known.build)
        refresh(server, lane, known, index_of(*uploads, "900 MTN-LGRP2-OVS 10.0.0.120"))
        server.recovery.assert_called_once()

    def later(self, tag: str, *uploads: str) -> list[str]:
        """The numbers of base and cust in the states that are tried after the known one."""
        lane = Lane("MTN-AN80", tag, "demo/cn" if tag == "C735" else "all/cn", "R103")
        line = "MTN-LGRP7-ENT" if tag == "ENTC217" else "MTN-LGRP7-CHN"
        both = [
            upload.replace("(C00", f"({tag}").replace("MTN-LGRP7-CHN", line)
            for upload in (*HISTORY, *uploads)
        ]
        names = (upload.partition(" ")[2] for upload in (both[4], both[5], both[2]))
        states = match._later(lane, State(*names), index_of(*both), ())
        return [f"{s.base.split(' ')[1]} {s.cust.split(' ')[1].split('(')[0]}" for s in states]

    def test_a_newer_cust_counts_even_on_the_same_base(self):
        for tag in "C00", "C735", "ENTC217":
            with self.subTest(tag=tag):
                states = self.later(tag, "900 MTN-AN80-CUST 10.0.0.133(C00)")
                self.assertEqual(states, ["10.0.0.135 10.0.0.133"])

    def test_a_base_alone_says_nothing_to_demo_units_and_companies(self):
        for tag, count in {"C00": 1, "C735": 0, "ENTC217": 0}.items():
            with self.subTest(tag=tag):
                states = self.later(tag, "900 MTN-LGRP7-CHN 10.0.0.135(SP1)")
                self.assertEqual(len(states), count)

    def test_nothing_older_is_tried(self):
        older = "900 MTN-LGRP7-CHN 9.0.0.175", "901 MTN-AN80-CUST 9.0.0.170(C00)"
        self.assertEqual(self.later("C00", *older), [])
        mixed = "900 MTN-LGRP7-CHN 11.0.0.112", "901 MTN-AN80-CUST 10.0.0.131(C00)"
        self.assertEqual(self.later("C00", *mixed), ["10.0.0.135 10.0.0.131"])
        only_the_cust = "900 MTN-LGRP7-CHN 10.0.0.133", "901 MTN-AN80-CUST 10.0.0.132(C00)"
        self.assertEqual(self.later("C00", *only_the_cust), [])
        only_the_base = "300 MTN-LGRP7-CHN 10.0.0.140"
        self.assertEqual(self.later("C00", only_the_base), [])

    def test_an_older_preload_does_not_replace_the_one_of_the_phone(self):
        known = replace(SECOND, preload="MTN-AN80-PRELOAD 10.0.0.9(C00R103)")
        states = match._later(LANE, known, index_of(*HISTORY, *self.newer[:2]), ())
        self.assertEqual({state.preload for state in states}, {known.preload})

    def test_an_answer_with_the_known_build_does_not_end_the_search(self):
        newest = "950 MTN-LGRP7-CHN 11.0.0.125", "951 MTN-AN80-CUST 11.0.0.125(C00)"
        known = Record("build 0", (0, 0, 0), SECOND)
        server = RepeatingServer(SECOND, THIRD)
        ask = server.recovery
        server.recovery = lambda model, vendor_country, state: (
            server.offer(0) if ".125" in state.base else ask(model, vendor_country, state)
        )
        found = refresh(server, LANE, known, index_of(*HISTORY, *self.newer, *newest))
        self.assertEqual(found.state, THIRD)

    def test_variants_that_have_become_one_ask_only_once(self):
        server = RepeatingServer(SECOND)
        once, records = AskedOnce(server), {LANE: self.known, OTHER_VARIANT: self.known}
        refresh_all(once, index_of(*HISTORY, *self.newer), records, [LANE, OTHER_VARIANT])
        self.assertEqual((server.asked, once.count), ([SECOND, THIRD], 2))

    def test_variants_try_what_another_one_has_found_first(self):
        both = [THIRD, replace(THIRD, preload="MTN-AN80-PRELOAD 11.0.0.1(C00R201)")]
        old = [SECOND, replace(SECOND, preload="MTN-AN80-PRELOAD 10.0.0.1(C00R201)")]
        server = RepeatingServer(*old, *both)
        records = {
            lane: replace(self.known, state=state)
            for lane, state in zip((LANE, OTHER_VARIANT), old)
        }
        index = index_of(
            *HISTORY,
            *self.newer,
            "903 MTN-AN80-PRELOAD 11.0.0.1(C00R201)",
            "950 MTN-LGRP7-CHN 11.0.0.125",
        )
        self.assertEqual(refresh_all(server, index, records, [LANE, OTHER_VARIANT]), {})
        self.assertEqual([record.state for record in records.values()], both)
        # The first variant also tried the base that is not released yet
        self.assertEqual((server.asked.index(both[0]), len(server.asked)), (2, 5))

    def test_silence_about_a_newer_release_is_reported_but_costs_nothing(self):
        server, index = RepeatingServer(SECOND), index_of(*HISTORY, *self.newer)
        server.answers[THIRD] = Unanswered("timeout")
        records = {LANE: self.known}
        self.assertEqual(refresh_all(server, index, records, [LANE]), {LANE: "timeout"})
        self.assertEqual(records[LANE].state, SECOND)
        without_ids = replace(self.known, ids=None)
        self.assertEqual(refresh(server, LANE, without_ids, index).state, SECOND)


class OtherEditionTest(unittest.TestCase):
    """A demo unit may be offered the firmware of the phones in the shops."""

    lane = Lane("MTN-AN80", "C735", "demo/cn", "R103")
    index = index_of(*(upload.replace("(C00", "(C735") for upload in HISTORY))
    demo = [
        State(*(text.replace("(C00", "(C735") for text in astuple(state)))
        for state in (FIRST, SECOND)
    ]

    def refresh(self, answers: dict[State, State]) -> Record:
        server = mock.Mock()
        server.recovery.side_effect = lambda model, vendor_country, state: (
            Offer(answers[state], (1, 2, 3), "build") if state in answers else Refusal.UNREGISTERED
        )
        return refresh(server, self.lane, Record(), self.index)

    def test_that_is_no_build_for_it(self):
        self.assertIsNone(self.refresh(dict.fromkeys(self.demo, THIRD)).state)

    def test_its_own_last_build_stands(self):
        first, second = self.demo
        self.assertEqual(self.refresh({first: second, second: THIRD}).state, second)


class FactoryTest(unittest.TestCase):
    """A phone of which HONOR has uploaded a base and a cust, but no preload."""

    unconfirmed = replace(LANE, variant=FACTORY)
    others = "1 BBB-AN00-PRELOAD 10.0.0.1(C00R101)", "2 CCC-AN00-PRELOAD 10.0.0.1(C00R103)"
    uploads = *others, *HISTORY[:2]

    def run_all(self, server: FakeServer, records: dict[Lane, Record], *uploads: str) -> None:
        index = index_of(*uploads)
        phone = [lane for lane in lanes(index, records) if lane.model == LANE.model]
        self.assertEqual(refresh_all(server, index, records, phone), {})

    def test_it_is_found_and_kept_under_the_variant_that_the_server_confirms(self):
        server, records = FakeServer(FIRST), {}
        server.offer = lambda number: Offer(FIRST, (100, 101, None), "build")
        self.run_all(server, records, *self.uploads)
        self.assertEqual(records, {LANE: Record("build", (100, 101, None), FIRST)})
        server.asked.clear()
        self.run_all(server, records, *self.uploads)
        self.assertEqual((server.asked, list(records)), ([FIRST], [LANE]))

    def test_it_stays_a_factory_lane_while_nothing_is_confirmed(self):
        records = {}
        self.run_all(FakeServer(), records, *self.uploads)
        self.assertEqual(list(records), [self.unconfirmed])
        self.assertEqual(len(records[self.unconfirmed].refused), 2)

    def test_it_gets_more_guesses_than_other_lanes(self):
        names = [f"{n} A{n:02}-AN00-PRELOAD 10.0.0.{n}(C00R101)" for n in range(1, 41)]
        server = FakeServer()
        self.run_all(server, {}, *names, *HISTORY[:2])
        self.assertEqual(len(server.asked), 36)

    def test_an_unconfirmed_lane_gives_way_to_a_real_preload(self):
        records = {self.unconfirmed: Record(refused=frozenset({"beef"}))}
        self.run_all(FakeServer(FIRST), records, *self.others, *HISTORY[:3])
        self.assertEqual((list(records), records[LANE].state), ([LANE], FIRST))

    def test_a_confirmed_variant_goes_on_when_its_preload_is_uploaded(self):
        records = {LANE: Record("build", (100, 101, None), FIRST)}
        server = FakeServer(FIRST, THIRD)
        self.run_all(server, records, *self.uploads, "900 MTN-AN80-PRELOAD 11.0.0.1(C00R103)")
        self.assertEqual(records, {LANE: Record("build 1", (1, 1, 1), THIRD, FIRST)})


class AskedOnceTest(unittest.TestCase):
    def test_answers_are_remembered_and_every_question_counts(self):
        server, question = FakeServer(), (LANE.model, LANE.vendor_country, FIRST)
        server.answers[FIRST] = Unanswered("timeout")
        once = AskedOnce(server)
        with self.assertRaises(Unanswered):
            once.recovery(*question)
        server.answers.clear()
        for _ in range(2):
            self.assertIs(once.recovery(*question), Refusal.UNREGISTERED)
        self.assertEqual((once.count, once.answers), (2, {question: Refusal.UNREGISTERED}))


class RefreshAllTest(unittest.TestCase):
    def test_variants_start_from_what_another_one_has_solved(self):
        server = FakeServer(FIRST, SECOND, THIRD)
        unsolved = Lane("MTN-AN80", "C00", "all/cn", "R101")
        index = index_of(*HISTORY, "104 MTN-AN80-PRELOAD 10.0.0.1(C00R101)")
        records = {LANE: Record("build 2", (2, 2, 2), THIRD, SECOND)}
        refresh_all(server, index, records, [unsolved, LANE])
        # The solved variant goes first. Its newest base is not in the index, the one before is.
        self.assertEqual(server.asked[0], THIRD)
        self.assertEqual(server.asked[1], mtn("10.0.0.135", "10.0.0.130", "10.0.0.1(C00R101)"))

    def test_a_lane_without_an_answer_is_reported_and_kept(self):
        server, before = FakeServer(FIRST), Record("build 0", (0, 0, 0), THIRD)
        server.answers[THIRD] = Unanswered("timeout")
        records = {OTHER_VARIANT: before}
        silent = refresh_all(server, index_of(*HISTORY), records, [LANE, OTHER_VARIANT])
        self.assertEqual(silent, {OTHER_VARIANT: "timeout"})
        self.assertEqual((records[OTHER_VARIANT], records[LANE].state), (before, FIRST))

    def test_a_guess_that_never_gets_an_answer_does_not_block_its_lane(self):
        server, index, records = FakeServer(), index_of(*HISTORY), {}
        server.answers[FIRST] = Unanswered("odd answer")
        self.assertEqual(refresh_all(server, index, records, [LANE]), {LANE: "odd answer"})
        self.assertEqual(len(records[LANE].refused), 2)

    def test_total_silence_teaches_nothing_about_the_guesses(self):
        server, index, records = FakeServer(), index_of(*HISTORY), {}
        server.answers = dict.fromkeys((FIRST, SECOND), Unanswered("timeout"))
        refresh_all(server, index, records, [LANE])
        self.assertEqual(records[LANE], Record())

    def test_trouble_that_concerns_all_lanes_ends_the_run_and_keeps_what_was_found(self):
        for trouble in KeysRefused("expired"), GaveUp("no answer for a long time"):
            server, index, records = FakeServer(FIRST), index_of(*HISTORY), {}
            server.answers[mtn("10.0.0.112", "10.0.0.111", "10.0.0.1(C00R201)")] = trouble
            with self.subTest(trouble=trouble), self.assertRaises(type(trouble)):
                refresh_all(server, index, records, lanes(index, {}))
            self.assertEqual([lane for lane in records if records[lane].build], [LANE])


class FileTest(unittest.TestCase):
    def test_records_survive_saving_with_one_lane_per_line(self):
        records = {
            OTHER_VARIANT: Record(refused=frozenset({"beef", "0123"})),
            LANE: Record("build 2", (1, 2, 3), THIRD, SECOND),
        }
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory, "lanes.json"))
            match.save(path, records)
            text = Path(path).read_text()
            self.assertEqual(match.load(path), records)
        self.assertEqual(
            list(json.loads(text)), ["MTN-AN80 C00 all/cn R103", "MTN-AN80 C00 all/cn R201"]
        )
        self.assertEqual(
            text.splitlines()[2], '"MTN-AN80 C00 all/cn R201": {"refused": ["0123", "beef"]}'
        )


if __name__ == "__main__":
    unittest.main()
