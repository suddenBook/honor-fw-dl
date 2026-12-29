import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import astuple, replace
from math import inf
from pathlib import Path
from unittest import mock

from honorfw import catalog, history, match, update
from honorfw.api import KeysRefused, Offer, Refusal, State
from honorfw.history import Builds, Gone, History, Parts
from honorfw.http import GaveUp, Unanswered
from honorfw.match import FACTORY, AskedOnce, Lane, Record, candidates, lanes
from honorfw.versions import compose, parse
from tests.test_match import (
    FIRST,
    HISTORY,
    LANE,
    OTHER_VARIANT,
    SECOND,
    THIRD,
    FakeServer,
    index_of,
    mtn,
)

NEWER = (
    "900 MTN-LGRP7-CHN 11.0.0.112",
    "901 MTN-AN80-CUST 11.0.0.112(C00)",
    "902 MTN-AN80-PRELOAD 11.0.0.1(C00R103)",
)
END = "90000 XYZ-LGRP1-CHN 1.0.0.1"  # so much newer that all other packages are old enough
CLONE = Path(__file__).parents[1]


def variant(state: State, name: str) -> State:
    """The same build for another variant."""
    return replace(state, preload=state.preload.replace("R103", name))


class PartsTest(unittest.TestCase):
    """What a phone may have had installed."""

    def combine(self, *uploads: str, lane: Lane = LANE, record: Record = Record()):
        return Parts(index_of(*uploads)).combine(lane, record)

    def test_every_build_has_the_id_of_its_newest_part(self):
        self.assertEqual(self.combine(*HISTORY, *NEWER), {FIRST: 102, SECOND: 501, THIRD: 902})

    def test_a_new_cust_makes_a_new_build_of_an_old_base(self):
        found = self.combine(*HISTORY, "2000 MTN-AN80-CUST 10.0.0.133(C00)")
        self.assertEqual(found[mtn("10.0.0.135", "10.0.0.133", "10.0.0.1(C00R103)")], 2000)

    def test_a_package_that_is_uploaded_again_counts_as_new(self):
        self.assertEqual(self.combine(*HISTORY, "900 MTN-LGRP7-CHN 10.0.0.135")[SECOND], 900)

    def test_test_bases_add_builds_and_push_out_none(self):
        uploads = (
            *HISTORY[:4],
            "500 MTN-LGRP7-CHN 10.0.0.135",
            "600 MTN-LGRP7-CHN 10.0.0.135(log)",
            "601 MTN-LGRP7-CHN 10.0.0.135BETA(SP1)",
            "700 MTN-AN80-CUST 10.0.0.130(C00)",
        )
        index = index_of(*uploads)
        self.assertNotIn(SECOND, candidates(LANE, index))  # as the cust seems to be for the beta
        found = self.combine(*uploads)
        releases = set(candidates(LANE, index.releases()))
        self.assertEqual(
            releases, {FIRST, SECOND, mtn("10.0.0.135", "10.0.0.111", "10.0.0.1(C00R103)")}
        )
        self.assertLess(releases, set(found))
        tests = {state.base.partition(" ")[2] for state in found.keys() - releases}
        self.assertEqual(tests, {"10.0.0.135(log)", "10.0.0.135BETA(SP1)"})
        again = "700 MTN-AN80-CUST 10.0.0.130(C00)"
        self.assertEqual(self.combine(*HISTORY, uploads[5], again)[SECOND], 700)

    def test_a_whole_package_is_a_build_of_the_variant_whose_preload_is_in_it(self):
        parts = "MTN-LGRP7-CHN 10.0.0.140", "MTN-AN80-CUST 10.0.0.139(C00)"
        preload = "MTN-AN80-PRELOAD 10.0.0.2(C00R201)"
        uploads = *HISTORY, f"800 {' + '.join((*parts, preload))}", f"801 {' + '.join(parts)}"
        self.assertEqual(self.combine(*uploads), {FIRST: 102, SECOND: 501})
        found = self.combine(*uploads, lane=OTHER_VARIANT)
        self.assertEqual(
            found,
            {
                variant(FIRST, "R201"): 103,
                variant(SECOND, "R201"): 501,
                State(*parts, preload): 800,
            },
        )
        self.assertEqual(self.combine(*uploads, lane=replace(OTHER_VARIANT, tag="C01")), {})

    def test_a_phone_with_the_preload_from_the_factory_is_asked_about_all_releases(self):
        releases = [f"{n * 100} MTN-LGRP7-CHN 10.0.0.{n}" for n in range(111, 119)]
        custs = [f"{n * 100 + 1} MTN-AN80-CUST 10.0.0.{n}(C00)" for n in range(111, 119)]
        record = Record(
            "build", (11800, 11801, None), mtn("10.0.0.118", "10.0.0.118", "10.0.0.4(C00R103)")
        )
        found = self.combine(*releases, *custs, record=record)
        self.assertEqual(
            found,
            {
                mtn(f"10.0.0.{n}", f"10.0.0.{n}", "10.0.0.4(C00R103)"): n * 100 + 1
                for n in range(111, 119)
            },
        )

    def test_the_preload_from_the_factory_stays_when_others_get_a_new_one(self):
        record = Record("build", (500, 501, None), SECOND)
        uploads = *HISTORY[:2], HISTORY[3], *HISTORY[4:]
        self.assertEqual(self.combine(*uploads, record=record), {FIRST: 101, SECOND: 501})

    def test_releases_before_the_first_preload_that_fits_go_with_that_one(self):
        preloads = [
            f"{id} MTN-AN80-PRELOAD {number}(C00R103)"
            for id, number in ((90, "8.0.0.1"), (40_000, "10.0.0.2"), (40_050, "10.0.0.3"))
        ]
        uploads = *HISTORY[:2], *HISTORY[4:], *preloads
        early = mtn("10.0.0.112", "10.0.0.111", "10.0.0.2(C00R103)")
        late = mtn("10.0.0.135", "10.0.0.130", "10.0.0.2(C00R103)")
        latest = mtn("10.0.0.135", "10.0.0.130", "10.0.0.3(C00R103)")
        self.assertEqual(self.combine(*uploads), {early: 40_000, late: 40_000, latest: 40_050})
        # What the server has confirmed is a guess too, unless it is for another variant
        confirmed = replace(early, preload="MTN-AN80-PRELOAD 10.0.0.1(C00R103)")
        found = self.combine(*uploads, record=Record("", None, confirmed))
        self.assertEqual((found[confirmed], found[early]), (101, 40_000))
        other = Record("", None, variant(confirmed, "R201"))
        self.assertEqual(self.combine(*uploads, record=other), self.combine(*uploads))

    def test_a_variant_begins_when_others_had_a_preload_already(self):
        late = "40000 MTN-AN80-PRELOAD 10.0.0.2(C00R103)"
        self.assertEqual(
            self.combine(*HISTORY[:2], HISTORY[3], *HISTORY[4:], late),
            {mtn("10.0.0.135", "10.0.0.130", "10.0.0.2(C00R103)"): 40_000},
        )

    def test_the_packages_of_a_build(self):
        parts = Parts(index_of(*HISTORY, "900 MTN-LGRP7-CHN 10.0.0.135"))
        self.assertEqual(parts.find(LANE, SECOND), [[500, 900], [501], [102]])
        never_uploaded = replace(SECOND, preload="MTN-AN80-PRELOAD 10.0.0.9(C00R103)")
        self.assertEqual(parts.find(LANE, never_uploaded), [[500, 900], [501], []])
        self.assertEqual(Parts(index_of()).find(LANE, SECOND), [[], [], []])

    def test_a_cust_for_several_models_is_found_under_the_name_of_each(self):
        parts = Parts(
            index_of("1 MTN-ANXX-CUST 10.0.0.130(C00)", "2 MTN-AN00-CUST 10.0.0.130(C00)")
        )
        self.assertEqual(parts.find(LANE, SECOND)[1], [1])

    def test_a_whole_package_has_one_id_for_all_parts(self):
        whole = f"{SECOND.base} + {SECOND.cust} + {SECOND.preload}"
        self.assertEqual(Parts(index_of(*HISTORY, f"800 {whole}")).find(LANE, SECOND), [[800]])


class RunAfterRun(unittest.TestCase):
    """The search for older builds, run after run with what the last one has saved."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path, self.gone = Path(folder.name, "builds.json"), Path(folder.name, "gone.txt")
        self.replace("CLEARED", 0)

    def replace(self, name: str, replacement: object) -> None:
        patch = mock.patch.object(history, name, replacement)
        patch.start()
        self.addCleanup(patch.stop)

    def load(self) -> History:
        return History(str(self.path), Gone(mock.Mock(), str(self.gone)))

    def search(self, server, *uploads, records=None, wanted=(LANE,), questions=100):
        """One run. Returns what the server was asked, and keeps the trouble."""
        past, once, records = self.load(), AskedOnce(server), records or {}
        past.note(records, once)
        server.asked.clear()
        # The clock goes on by one with every question
        clock = mock.patch.object(history, "monotonic", lambda: once.count)
        with clock, redirect_stdout(io.StringIO()):
            self.troubles = past.ask(once, index_of(*uploads), records, wanted, questions)
        self.is_behind, self.trouble = past.is_behind, past.trouble
        return list(server.asked)

    def builds(self, lane: Lane = LANE) -> Builds:
        """What is saved about a lane."""
        return self.load().lanes[lane]


class SearchTest(RunAfterRun):
    def test_only_an_unregistered_build_is_unknown(self):
        server = FakeServer()
        server.answers = {FIRST: Refusal.NO_PATH, SECOND: Refusal.PARTIAL}
        self.assertEqual(self.search(server, *HISTORY, *NEWER, END), [FIRST, SECOND, THIRD])
        self.assertEqual(self.builds(), Builds(902, {FIRST, SECOND}))

    def test_what_the_server_offers_is_known_too(self):
        offered = mtn("10.0.0.120", "10.0.0.119", "10.0.0.7(C00R201)")
        self.search(FakeServer(FIRST, offered), *HISTORY, END)
        self.assertEqual(self.builds(), Builds(501, {FIRST}))
        self.assertEqual(self.builds(OTHER_VARIANT), Builds(0, {offered}))

    def test_the_firmware_from_the_shops_is_no_build_of_a_demo_unit(self):
        demo = replace(LANE, tag="C735", vendor_country="demo/cn")
        server = mock.Mock(asked=[])
        server.recovery.return_value = Offer(THIRD, (1, 2, 3), "build")
        self.search(server, *(upload.replace("(C00", "(C735") for upload in HISTORY), wanted=[demo])
        self.assertEqual(list(self.load().lanes), [demo])
        known = {state.base for state in self.builds(demo).known}
        self.assertEqual(known, {FIRST.base, SECOND.base})

    def test_the_builds_in_the_records_need_no_question(self):
        odd = mtn("10.0.0.112", "10.0.0.99", "9.0.0.1(C00R103)")  # no upload suggests this one
        moved = variant(THIRD, "R201")
        records = {
            LANE: Record("build", (1, 2, 3), SECOND, odd),
            replace(LANE, variant="R101"): Record("build", (1, 2, 3), moved, FIRST),
        }
        self.assertEqual(self.search(FakeServer(), *HISTORY, END, records=records), [])
        self.assertEqual(self.builds(), Builds(501, {FIRST, SECOND, odd}))
        self.assertEqual(self.builds(OTHER_VARIANT), Builds(0, {moved}))

    def test_every_published_build_is_known(self):
        past = History(str(CLONE / update.BUILDS), Gone(mock.Mock(), str(self.gone)))
        past.note(match.load(str(CLONE / update.LANES)), AskedOnce(mock.Mock()))
        known = {
            (lane.model, lane.tag, lane.variant, *compose(state))
            for lane, builds in past.lanes.items()
            for state in builds.known
        }
        page = json.loads((CLONE / catalog.CATALOG).read_text("utf-8"))
        for _, region, build in catalog.builds(page):
            place = build["model"], region["code"], build["variant"]
            self.assertIn((*place, build["version"], build["build"]), known)

    def test_what_the_search_for_the_newest_build_has_asked_is_not_asked_again(self):
        server, offered = FakeServer(SECOND), mtn("10.0.0.140", "10.0.0.140", "10.0.0.1(C00R103)")
        server.releases.append(offered)
        once, past = AskedOnce(server), self.load()
        for state in FIRST, SECOND:
            once.recovery(LANE.model, LANE.vendor_country, state)
        past.note({}, once)
        self.assertEqual(past.lanes[LANE].known, {SECOND, offered})
        with redirect_stdout(io.StringIO()):
            past.ask(once, index_of(*HISTORY, *NEWER, END), {}, [LANE], inf)
        self.assertEqual((once.count, server.asked), (3, [FIRST, SECOND, THIRD]))
        self.assertEqual(self.builds(), Builds(902, {SECOND, offered}))

    def test_a_search_whose_time_is_up_goes_on_where_it_has_stopped(self):
        server, uploads = FakeServer(), (*HISTORY, *NEWER, END)
        for state, asked, is_behind in (FIRST, 102, True), (SECOND, 501, True), (THIRD, 902, False):
            self.assertEqual(self.search(server, *uploads, questions=1), [state])
            self.assertEqual((self.builds(), self.is_behind), (Builds(asked), is_behind))
        self.assertEqual((self.search(server, *uploads), self.is_behind), ([], False))
        self.assertIsNone(self.trouble)

    def test_a_package_counts_when_all_builds_with_it_have_had_their_turn(self):
        uploads = *HISTORY[:2], *HISTORY[4:], "800 MTN-AN80-PRELOAD 10.0.0.2(C00R103)", END
        both = set(self.search(FakeServer(), *uploads, questions=1))
        self.assertEqual((len(both), self.builds()), (1, Builds()))
        both |= set(self.search(FakeServer(), *uploads))
        self.assertEqual((len(both), self.builds()), (2, Builds(800)))

    def test_new_packages_are_asked_about_until_they_are_three_weeks_old(self):
        server = FakeServer()
        uploads = *HISTORY, *NEWER, "15501 XYZ-LGRP1-CHN 1.0.0.1"
        self.assertEqual(self.search(server, *uploads), [FIRST, SECOND, THIRD])
        self.assertEqual(self.builds(), Builds(501))
        server.releases.append(THIRD)  # HONOR has registered it days after the upload
        self.assertEqual(self.search(server, *uploads), [THIRD])
        self.assertEqual(self.search(server, *uploads), [])
        self.assertEqual(self.builds(), Builds(501, {THIRD}))

    def test_a_new_cust_for_an_old_base_is_asked_about(self):
        self.search(FakeServer(), *HISTORY, END)
        cust = "91000 MTN-AN80-CUST 10.0.0.133(C00)"
        self.assertEqual(
            self.search(FakeServer(), *HISTORY, END, cust),
            [mtn("10.0.0.135", "10.0.0.133", "10.0.0.1(C00R103)")],
        )

    def test_a_phone_starts_from_zero_when_its_variant_is_confirmed(self):
        uploads, factory = (*HISTORY[:2], *HISTORY[4:], END), replace(LANE, variant=FACTORY)
        self.assertEqual(self.search(FakeServer(), *uploads, wanted=[factory]), [])
        self.assertEqual(json.loads(self.path.read_text()), {})
        records = {LANE: Record("build", (500, 501, None), SECOND)}
        self.assertEqual(self.search(FakeServer(), *uploads, records=records), [FIRST])
        self.assertEqual(self.builds(), Builds(501, {SECOND}))

    def test_lanes_that_nobody_has_asked_about_come_first_with_china_ahead(self):
        uploads = ["1 AAA-LGRP2-OVS 10.0.0.1", "2 AAA-LGRP1-CHN 10.0.0.1"]
        phones = ("AAA-N01", "C431"), ("BBB-AN01", "C00"), ("CCC-N01", "C431"), ("DDD-N01", "C431")
        for number, (model, tag) in enumerate(phones, 1):
            uploads.append(f"{number}0 {model}-CUST 10.0.0.1({tag})")
            uploads.append(f"{number}1 {model}-PRELOAD 10.0.0.1({tag}R1)")
        asked = {
            f"{model} C431 def/eea R1": {"asked": id}
            for model, id in (("CCC-N01", 30), ("DDD-N01", 20))
        }
        self.path.write_text(json.dumps(asked))
        asked = self.search(FakeServer(), *uploads, wanted=lanes(index_of(*uploads), {}))
        self.assertEqual(
            [parse(state.cust).model for state in asked],
            ["BBB-AN01", "AAA-N01", "DDD-N01", "CCC-N01"],
        )

    def test_silence_costs_nothing_but_time(self):
        server = FakeServer()
        server.answers = dict.fromkeys((FIRST, SECOND), Unanswered("timeout"))
        self.assertEqual(self.search(server, *HISTORY, END), [FIRST, SECOND])
        self.assertEqual(self.builds(), Builds(501, silent={FIRST, SECOND}))
        server.answers = {SECOND: Refusal.NO_PATH}
        self.assertEqual(self.search(server, *HISTORY, *NEWER, END), [THIRD, FIRST, SECOND])
        self.assertEqual(self.builds(), Builds(902, {SECOND}))

    def test_a_silent_build_has_one_turn_in_a_run(self):
        server = FakeServer()
        server.answers[SECOND] = Unanswered("timeout")
        for _ in range(2):
            self.assertEqual(self.search(server, *HISTORY), [FIRST, SECOND])

    def test_a_build_that_an_offer_confirms_is_no_longer_silent(self):
        server = FakeServer(FIRST, SECOND)
        server.answers[SECOND] = Unanswered("timeout")
        self.search(server, *HISTORY[1:], "600 MTN-LGRP7-CHN 10.0.0.112", END)
        self.assertEqual(self.builds(), Builds(600, {FIRST, SECOND}))

    def test_a_lost_connection_or_refused_keys_end_the_search_but_not_the_run(self):
        for trouble in KeysRefused("expired"), GaveUp("no answer for a long time"):
            server = FakeServer(FIRST)
            server.answers[SECOND] = trouble
            with self.subTest(trouble=trouble):
                self.path.unlink(missing_ok=True)
                asked = self.search(server, *HISTORY, *NEWER, END, wanted=[LANE, OTHER_VARIANT])
                self.assertEqual((asked, self.troubles), ([FIRST, SECOND], {LANE: trouble}))
                self.assertEqual((self.is_behind, self.trouble), (True, trouble))
                self.assertEqual(self.builds(), Builds(102, {FIRST}))
                self.assertEqual(self.search(FakeServer(), *HISTORY, *NEWER, END), [SECOND, THIRD])

    def test_a_long_row_of_questions_without_an_answer_ends_the_search(self):
        self.replace("SAVE_AFTER", 2)
        server = FakeServer()
        server.answers = dict.fromkeys((FIRST, SECOND, THIRD), Unanswered("no verdict"))
        asked = self.search(server, *HISTORY, *NEWER, END, wanted=[LANE, OTHER_VARIANT])
        self.assertEqual((asked, list(self.troubles)), ([FIRST, SECOND], [LANE]))
        self.assertIsInstance(self.troubles[LANE], GaveUp)
        self.assertEqual(self.builds().silent, {FIRST, SECOND})

    def test_nothing_more_is_asked_when_the_finds_cannot_be_saved(self):
        self.replace("SAVE_AFTER", 1)
        server = FakeServer()
        full = mock.patch("honorfw.files.write", side_effect=OSError("no space left"))
        with full, self.assertRaisesRegex(OSError, "no space left"):
            self.search(server, *HISTORY, *NEWER, END, wanted=[LANE, OTHER_VARIANT])
        self.assertEqual(server.asked, [FIRST])

    def test_a_surprise_in_one_lane_does_not_stop_the_others(self):
        combine, surprise = Parts.combine, ValueError("a surprise")

        def fail(parts: Parts, lane: Lane, record: Record) -> dict[State, int]:
            if lane == LANE:
                raise surprise
            return combine(parts, lane, record)

        with mock.patch.object(Parts, "combine", fail):
            asked = self.search(FakeServer(), *HISTORY, END, wanted=[LANE, OTHER_VARIANT])
        self.assertEqual(asked, [variant(FIRST, "R201"), variant(SECOND, "R201")])
        self.assertEqual((self.troubles, self.builds()), ({LANE: surprise}, Builds()))

    def test_silent_builds_keep_nobody_waiting(self):
        both = [LANE, OTHER_VARIANT]
        server = FakeServer()
        server.answers[FIRST] = Unanswered("timeout")
        self.search(server, *HISTORY, END, wanted=both)
        server.answers = {FIRST: GaveUp("no answer for a long time")}
        asked = self.search(
            server, *HISTORY, *NEWER, "903 MTN-AN80-PRELOAD 11.0.0.1(C00R201)", END, wanted=both
        )
        self.assertEqual(asked, [variant(THIRD, "R201"), THIRD, FIRST])

    def test_a_search_that_is_stopped_saves_its_finds(self):
        server = mock.Mock(asked=[])
        server.recovery.side_effect = Refusal.NO_PATH, KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.search(server, *HISTORY, *NEWER, END)
        self.assertEqual(self.builds(), Builds(102, {FIRST}))

    def test_a_long_search_saves_its_finds_on_the_way(self):
        self.replace("SAVE_AFTER", 2)
        saved, server = [], mock.Mock(asked=[])
        server.recovery.side_effect = lambda *question: (
            saved.append(self.builds()) or Refusal.NO_PATH
        )
        self.search(server, *HISTORY, *NEWER, "950 MTN-LGRP7-CHN 11.0.0.115", END)
        self.assertEqual(saved, [Builds()] * 2 + [Builds(102, {FIRST, SECOND})] * 2)


class DeletedPackageTest(RunAfterRun):
    """HONOR has deleted most old packages."""

    def setUp(self):
        super().setUp()
        self.replace("CLEARED", 800)
        self.replace("fetch_package", self.fetch_package)
        self.deleted, self.silent, self.looked_up = {100}, set(), []

    def fetch_package(self, client: object, package_id: int) -> object | None:
        self.looked_up.append(package_id)
        if package_id in self.silent:
            raise Unanswered("timeout")
        return None if package_id in self.deleted else client

    def test_builds_with_a_deleted_part_are_not_asked_about(self):
        both = [LANE, OTHER_VARIANT]
        asked = self.search(FakeServer(), *HISTORY, END, wanted=both)
        self.assertEqual(asked, [SECOND, variant(SECOND, "R201")])
        self.assertEqual(self.builds(), Builds(501))
        self.assertEqual(self.looked_up, [100, 500, 501, 102, 103])  # every old package once
        self.assertEqual(self.gone.read_text(), "100\n")

    def test_a_package_that_is_listed_is_gone_for_good(self):
        self.gone.write_text("100\n900\n")
        self.assertEqual(self.search(FakeServer(), *HISTORY, *NEWER, END), [SECOND])
        self.assertNotIn(100, self.looked_up)

    def test_a_package_that_is_there_after_all_brings_its_builds_back(self):
        self.search(FakeServer(), *HISTORY, END)
        self.deleted, server = set(), FakeServer(FIRST)
        for week, asked in (1, []), (4, [FIRST]), (8, []):  # package 100 has its turn in week 4
            past = self.load()
            past.expect(past.gone.look_again(week), index_of(*HISTORY, END), {LANE: Record()})
            server.asked.clear()
            with redirect_stdout(io.StringIO()):
                past.ask(AskedOnce(server), index_of(*HISTORY, END), {}, [LANE], inf)
            self.assertEqual(server.asked, asked)
        self.assertEqual((self.gone.read_text(), self.builds()), ("", Builds(501, {FIRST})))

    def test_a_late_package_is_asked_about_however_soon_the_search_ends(self):
        """Its builds had their turn when nobody knew it. Other lanes may use up the time first."""
        late = "300 MTN-LGRP7-CHN 10.0.0.120"
        state = mtn("10.0.0.120", "10.0.0.111", "10.0.0.1(C00R103)")
        self.search(FakeServer(), *HISTORY, END)
        past = self.load()
        past.expect({300}, index_of(*HISTORY, late, END), {LANE: Record()})
        both, server = [LANE, OTHER_VARIANT], FakeServer(state)
        self.assertNotIn(state, self.search(server, *HISTORY, late, END, wanted=both, questions=1))
        self.assertIn(state, self.search(server, *HISTORY, late, END, wanted=both))
        self.assertEqual((self.builds().known, self.builds().silent), ({state}, set()))

    def test_silence_takes_nothing_from_the_list(self):
        self.gone.write_text("100\n104\n")
        self.silent, gone = {100}, self.load().gone
        self.assertEqual((gone.look_again(52), gone.ids), ({104}, {100}))
        self.replace("fetch_package", mock.Mock(side_effect=GaveUp("gave up")))
        with self.assertRaises(GaveUp):
            gone.look_again(52)
        self.assertEqual(gone.ids, {100})

    def test_another_upload_of_the_same_package_will_do(self):
        again = "700 MTN-LGRP7-CHN 10.0.0.112"
        ahead = mtn("10.0.0.112", "10.0.0.130", "10.0.0.1(C00R103)")
        self.assertEqual(self.search(FakeServer(), *HISTORY, again, END), [SECOND, FIRST, ahead])
        self.assertNotIn(100, self.looked_up)  # the newest upload is the best bet

    def test_a_build_comes_back_when_its_deleted_part_is_uploaded_again(self):
        newer = "600 MTN-AN80-PRELOAD 10.0.0.2(C00R103)"
        self.assertNotIn(FIRST, self.search(FakeServer(), *HISTORY, newer, END))
        again = "91000 MTN-LGRP7-CHN 10.0.0.112"
        first = replace(FIRST, preload="MTN-AN80-PRELOAD 10.0.0.2(C00R103)")
        ahead = replace(first, cust="MTN-AN80-CUST 10.0.0.130(C00)")
        asked = self.search(FakeServer(), *HISTORY, newer, END, again)
        self.assertCountEqual(asked, [FIRST, first, ahead])  # all that would go with it today

    def test_a_package_counts_as_there_while_the_cdn_is_silent(self):
        self.silent = {100}
        self.assertEqual(self.search(FakeServer(), *HISTORY, END), [FIRST, SECOND])
        self.assertEqual(self.gone.read_text(), "")

    def test_a_lost_connection_ends_the_search(self):
        trouble = GaveUp("gave up")
        self.replace("fetch_package", mock.Mock(side_effect=trouble))
        self.assertEqual(self.search(FakeServer(), *HISTORY, END), [])
        self.assertEqual((self.troubles, self.builds()), ({LANE: trouble}, Builds()))

    def test_a_silent_build_that_has_lost_a_part_is_forgotten(self):
        first = [FIRST.base, "10.0.0.111", "10.0.0.1"]
        self.path.write_text(json.dumps({" ".join(astuple(LANE)): {"silent": [first]}}))
        self.assertEqual(self.search(FakeServer(), *HISTORY, END), [SECOND])
        self.assertEqual(self.builds(), Builds(501))


class FileTest(RunAfterRun):
    LINES = (
        '{\n"PTP-N49 C185 def/meafnaf R3": {"asked": 974688, "known": '
        '[["PTP-LGRP2-OVS 10.0.0.157", "10.0.0.7", "10.0.0.3"], '
        '["PTP-LGRP2-OVS 10.0.0.161", "10.0.0.7", "10.0.0.3"], '
        '["PTP-LGRP2-OVS 10.0.0.166", "10.0.0.7", "10.0.0.2"], '
        '["PTP-LGRP2-OVS 10.0.0.166", "10.0.0.7", "10.0.0.3"]]},\n'
        '"PTP-N49 C431 def/eea R2": {"silent": [["PTP-LGRP2-OVS 9.0.0.1(log)", "9.0.0.2", '
        '"9.0.0.3"]]}\n}\n'
    )

    def test_every_lane_has_a_line_that_only_changes_with_it(self):
        self.path.write_text(self.LINES)
        past = self.load()
        builds = past.lanes[Lane("PTP-N49", "C185", "def/meafnaf", "R3")]
        newest = State(
            "PTP-LGRP2-OVS 10.0.0.166",
            "PTP-N49-CUST 10.0.0.7(C185)",
            "PTP-N49-PRELOAD 10.0.0.3(C185R3)",
        )
        self.assertEqual((builds.asked, len(builds.known)), (974_688, 4))
        self.assertIn(newest, builds.known)
        past.save()
        self.assertEqual(self.path.read_text(), self.LINES)

    def test_deleted_packages_are_listed_in_the_order_of_upload(self):
        self.gone.write_text("7\n30\n100\n")
        past = self.load()
        past.gone.ids.add(9)
        past.save()
        self.assertEqual(self.gone.read_text(), "7\n9\n30\n100\n")

    def test_there_is_nothing_before_the_first_search(self):
        past = self.load()
        self.assertEqual((past.lanes, past.gone.ids), ({}, set()))


if __name__ == "__main__":
    unittest.main()
