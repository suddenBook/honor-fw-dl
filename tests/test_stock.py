import unittest
from collections import Counter, defaultdict
from dataclasses import astuple, replace
from pathlib import Path
from unittest import mock

from honorfw import catalog, match, stock, update
from honorfw.api import State
from honorfw.catalog import Known
from honorfw.devices import Devices
from honorfw.history import Builds, Gone, History, Parts
from honorfw.index import Index
from honorfw.match import Lane, Record
from honorfw.versions import compose, split_build
from tests.helpers import FakePackages, make_lists, record
from tests.test_match import index_of

CLONE = Path(__file__).parents[1]


class NewestTest(unittest.TestCase):
    def test_the_newer_version_wins_whatever_its_ids(self):
        old = record("ELZ-AN10 7.0.0.9(C00E1R6P1)", 700)
        new = record("ELZ-AN10 8.0.0.7(C00E1R6P1)", 500)
        lanes = [
            (Lane("ELZ-AN10", "C00", "all/cn", "R5"), new),
            (Lane("ELZ-AN10", "C00", "all/cn", "R6"), old),
        ]
        for order in lanes, lanes[::-1]:
            found = stock.newest(dict(order))
            self.assertEqual(list(found), [("ELZ-AN10", "C00", "R6")])
            self.assertIs(found["ELZ-AN10", "C00", "R6"][1], new)

    def test_different_tags_are_different_places(self):
        lanes = {
            Lane("ELZ-AN10", tag, "all/cn", "R6"): record(f"ELZ-AN10 8.0.0.7({tag}E1R6P1)")
            for tag in ("C00", "CHNC00", "CNC00")
        }
        self.assertEqual(
            sorted(stock.newest(lanes)),
            [("ELZ-AN10", tag, "R6") for tag in ("C00", "CHNC00", "CNC00")],
        )

    def test_the_variant_is_that_of_the_files(self):
        moved = record("LGN-AN10S 9.0.0.236(C00E214R102P1)")
        found = stock.newest({Lane("LGN-AN10S", "C00", "all/cn", "R101"): moved})
        self.assertEqual(list(found), [("LGN-AN10S", "C00", "R102")])

    def test_a_released_preload_is_newer_than_none(self):
        complete = record("PTP-N49 11.0.0.1(C431E1R2P1)")
        without = replace(complete, ids=(100, 101, None))
        lanes = [
            (Lane("PTP-N49", "C431", "def/eea", v), r)
            for v, r in (("R2", complete), ("R3", without))
        ]
        for order in lanes, lanes[::-1]:
            [(_, found)] = stock.newest(dict(order)).values()
            self.assertIs(found, complete)

    def test_lanes_without_a_build_are_left_out(self):
        self.assertEqual(stock.newest({Lane("PTP-N49", "C431", "def/eea", "R2"): Record()}), {})


class KnownBuildsTest(unittest.TestCase):
    """What of the history can be published, and in which order."""

    LANE = Lane("PTP-N49", "C431", "def/eea", "R2")
    PLACE = ("PTP-N49", "C431", "R2")
    UPLOADS = (
        "10 PTP-LGRP2-OVS 10.0.0.160",
        "11 PTP-N49-CUST 10.0.0.7(C431)",
        "12 PTP-N49-PRELOAD 10.0.0.3(C431R2)",
        "20 PTP-LGRP2-OVS 10.0.0.166",
        "30 PTP-LGRP2-OVS 11.0.0.107BETA(SP6)",
        "31 PTP-N49-CUST 11.0.0.5(C431)",
        "40 PTP-LGRP2-OVS 11.0.0.140",
        "41 PTP-N49-PRELOAD 11.0.0.2(C431R2)",
    )

    def state(self, base: str, cust: str = "10.0.0.7", preload: str = "10.0.0.3") -> State:
        return State(
            f"PTP-LGRP2-OVS {base}",
            f"PTP-N49-CUST {cust}(C431)",
            f"PTP-N49-PRELOAD {preload}(C431R2)",
        )

    def known(
        self, *states, uploads=UPLOADS, offer=None, others=(), last=None, lists=None, gone=()
    ):
        """The builds of the place, when the history has these states and the records an offer."""
        history = History("no such file", Gone(mock.Mock(), "no such file"))
        history.lanes[self.LANE] = Builds(known=set(states))
        history.gone.ids.update(gone)
        records = {self.LANE: offer} if offer else {}
        records |= {replace(self.LANE, tag=f"C{n}"): each for n, each in enumerate(others)}
        last = last or {}
        published = catalog.join([last, lists or {}])
        found = stock.known_builds(records, history, index_of(*uploads), last, published)
        return found.get(self.PLACE, [])

    def uploads(self, *states, **rest) -> list[list[int]]:
        """The ids for each part of a single build."""
        [build] = self.known(*states, **rest)
        return build.uploads

    def test_a_place_without_an_offer_starts_with_its_newest_release(self):
        beta = self.state("11.0.0.107BETA(SP6)", "11.0.0.5")
        found = self.known(self.state("10.0.0.160"), beta, self.state("10.0.0.166"))
        self.assertEqual(
            found,
            [
                Known("10.0.0.166", "C431E7R2P3", [[20], [11], [12]]),
                Known("10.0.0.160", "C431E7R2P3", [[10], [11], [12]]),
                Known("11.0.0.107BETA(SP6)", "C431E5R2P3", [[30], [31], [12]]),
            ],
        )
        self.assertEqual([build.version for build in self.known(beta)], ["11.0.0.107BETA(SP6)"])

    def test_the_offer_leads_and_what_the_catalog_has_is_next(self):
        old, middle, newest = (
            self.state("10.0.0.160"),
            self.state("10.0.0.166"),
            self.state("11.0.0.140", "11.0.0.5", "11.0.0.2"),
        )
        offer = Record("PTP-N49 10.0.0.166(C431E7R2P3)", (20, 11, 12), middle)
        found = self.known(old, middle, newest, offer=offer)
        self.assertEqual(
            [(build.version, build.offered) for build in found],
            [("10.0.0.166", True), ("11.0.0.140", False), ("10.0.0.160", False)],
        )
        last, _, _ = make_lists(
            {self.PLACE: [Known("10.0.0.160", "C431E7R2P3", [[10], [11], [12]])]}
        )
        in_order = ["10.0.0.166", "10.0.0.160", "11.0.0.140"]
        found = self.known(old, middle, newest, offer=offer, last=last)
        self.assertEqual([build.version for build in found], in_order)
        # Without an offer, the catalog moves on to the newest build
        found = self.known(old, middle, newest, last=last)
        self.assertEqual(found[0].version, "11.0.0.140")

    def test_the_version_decides_before_the_time_of_the_upload(self):
        late = *self.UPLOADS, "90 PTP-LGRP2-OVS 9.0.0.5", "91 PTP-N49-CUST 9.0.0.4(C431)"
        old = self.state("9.0.0.5", "9.0.0.4", "9.0.0.1")
        found = self.known(old, self.state("10.0.0.166"), uploads=late)
        self.assertEqual([build.version for build in found], ["10.0.0.166", "9.0.0.5"])

    def test_of_two_builds_with_the_same_name_the_one_with_the_newer_parts_comes_first(self):
        both = [self.state("11.0.0.140", "11.0.0.5", f"{n}.0.0.3") for n in (10, 11)]
        uploads = *self.UPLOADS, "9 PTP-N49-PRELOAD 11.0.0.3(C431R2)"
        found = self.known(*both, uploads=uploads)
        self.assertEqual({build.build for build in found}, {"C431E5R2P3"})
        self.assertEqual([build.uploads[2] for build in found], [[9], [12]])
        # The same number of another base line only differs in the time of the upload
        other = replace(self.state("10.0.0.166"), base="PTX-LGRP2-OVS 10.0.0.166")
        for number, order in (19, [[20], [19]]), (21, [[21], [20]]):
            uploads = *self.UPLOADS, f"{number} {other.base}"
            found = self.known(self.state("10.0.0.166"), other, uploads=uploads)
            self.assertEqual([build.uploads[0] for build in found], order)

    def test_only_a_preload_may_be_missing_from_the_index(self):
        without_cust = self.state("10.0.0.166", cust="10.0.0.8")
        without_base = self.state("10.0.0.167")
        self.assertEqual(self.known(without_cust, without_base), [])
        never_released = self.state("10.0.0.166", preload="10.0.0.1")
        self.assertEqual(self.uploads(never_released), [[20], [11]])

    def test_builds_with_a_deleted_part_are_left_out(self):
        both = self.state("10.0.0.160"), self.state("10.0.0.166")
        found = self.known(*both, gone={10})
        self.assertEqual([build.version for build in found], ["10.0.0.166"])
        self.assertEqual(self.known(*both, gone={12}), [])
        # Another upload of the same part will do
        again = *self.UPLOADS, "50 PTP-LGRP2-OVS 10.0.0.160"
        self.assertEqual(len(self.known(*both, uploads=again, gone={10})), 2)
        # What HONOR offers stays, since its loss is worth a report
        offer = Record("PTP-N49 10.0.0.166(C431E7R2P3)", (20, 11, 12), both[1])
        self.assertEqual(len(self.known(*both, offer=offer, gone={20})), 2)

    def test_a_whole_package_is_a_single_part(self):
        state = self.state("7.1.0.196", "7.1.0.185", "7.1.0.2")
        whole = " + ".join(astuple(state))
        uploads = *self.UPLOADS, f"60 {whole}", f"61 {whole}", "62 PTP-LGRP2-OVS 7.1.0.196"
        self.assertEqual(
            self.known(state, uploads=uploads), [Known("7.1.0.196", "C431E185R2P2", [[61, 60]])]
        )

    def test_the_newest_of_several_uploads_comes_first(self):
        again = *self.UPLOADS, "25 PTP-LGRP2-OVS 10.0.0.166", "26 PTP-LGRP2-OVS 10.0.0.166"
        self.assertEqual(self.uploads(self.state("10.0.0.166"), uploads=again)[0], [26, 25, 20])

    def test_honor_knows_best_which_upload_is_the_right_one(self):
        again = *self.UPLOADS, "25 PTP-LGRP2-OVS 10.0.0.166", "26 PTP-LGRP2-OVS 10.0.0.166"
        state = self.state("10.0.0.166")
        for_another = Record("PTP-N49 10.0.0.166(C0E7R2P3)", (25, 11, 12), state)
        self.assertEqual(self.uploads(state, uploads=again, others=[for_another])[0], [25, 26, 20])
        # Its offer for this very phone counts most
        offer = Record("PTP-N49 10.0.0.166(C431E7R2P3)", (20, 11, 12), state)
        found = self.uploads(state, uploads=again, others=[for_another], offer=offer)
        self.assertEqual(found[0], [20, 25, 26])

    def test_a_published_upload_only_gives_way_to_one_that_came_after_the_last_run(self):
        state, base = self.state("10.0.0.166"), "PTP-LGRP2-OVS 10.0.0.166"
        published = [
            Known("11.0.0.140", "C431E5R2P2", [[40], [31], [41]]),
            Known("10.0.0.166", "C431E7R2P3", [[22], [11], [12]]),
        ]
        _, lists, _ = make_lists({self.PLACE: published})
        for number, order in (25, [22, 25, 20]), (90, [90, 22, 20]):
            uploads = *self.UPLOADS, f"22 {base}", f"{number} {base}"
            with self.subTest(number=number):
                found = self.uploads(state, uploads=uploads, last=lists, lists=lists)
                self.assertEqual(found[0], order)
        # A run that was cut off has given it to some phones only, and the others still need it
        for_another = [Known("10.0.0.166", "C94E7R2P3", [[90], [11], [12]])]
        _, ahead, _ = make_lists({self.PLACE: published, ("PTP-N49", "C94", "R2"): for_another})
        found = self.uploads(state, uploads=uploads, last=lists, lists=ahead)
        self.assertEqual(found[0], [90, 22, 20])

    def test_a_published_upload_stays_when_honor_offers_another_one_to_others(self):
        state, uploads = self.state("10.0.0.166"), (*self.UPLOADS, "25 PTP-LGRP2-OVS 10.0.0.166")
        for_another = Record("PTP-N49 10.0.0.166(C0E7R2P3)", (25, 11, 12), state)
        found = self.uploads(state, uploads=uploads, others=[for_another])
        self.assertEqual(found[0], [25, 20])
        _, lists, _ = make_lists(
            {self.PLACE: [Known("10.0.0.166", "C431E7R2P3", [[20], [11], [31]])]}
        )
        found = self.uploads(state, uploads=uploads, others=[for_another], lists=lists)
        self.assertEqual(found[0], [20, 25])

    def test_a_new_build_gets_a_package_that_others_have_already(self):
        """So nobody has to look at the newest one again, which may not have been good enough."""
        others = [
            Known("11.0.0.140", "C431E5R2P2", [[40], [31], [41]]),
            Known("10.0.0.166", "C431E8R2P3", [[20], [15], [12]]),
        ]
        _, lists, _ = make_lists({("PTP-N49", "C94", "R2"): others})
        uploads = *self.UPLOADS, *(f"{number} PTP-LGRP2-OVS 10.0.0.166" for number in (25, 90))
        found = self.uploads(self.state("10.0.0.166"), uploads=uploads, last=lists)
        self.assertEqual(found[0], [20, 90, 25])

    def test_a_cust_has_to_have_the_right_name(self):
        """All of these seem to serve the phone, but XXX stands for models such as PTP-N49X."""
        state = self.state("10.0.0.166", cust="10.0.0.9")
        uploads = (
            *self.UPLOADS,
            "50 PTP-NXX-CUST 10.0.0.9(C431)",
            "51 PTP-NXXX-CUST 10.0.0.9(C431)",
        )
        for_another = Record("PTP-N49X 10.0.0.166(C0E9R2P3)", (20, 51, 12), state)
        found = self.uploads(state, uploads=uploads, others=[for_another])
        self.assertEqual(found[1], [50, 51])
        uploads = *uploads, "13 PTP-N49-CUST 10.0.0.9(C431)"
        self.assertEqual(self.uploads(state, uploads=uploads)[1], [13, 50, 51])

    def test_a_package_that_the_index_lacks_is_known_from_an_offer(self):
        state = self.state("10.0.0.166", cust="10.0.0.8")
        offer = Record("PTP-N49 10.0.0.166(C431E8R2P3)", (20, 15, 12), state)
        ids = [[20], [15], [12]]
        self.assertEqual(self.uploads(state, offer=offer), ids)
        # It is still known when HONOR offers something newer
        _, lists, _ = make_lists({self.PLACE: [Known("10.0.0.166", "C431E8R2P3", ids)]})
        self.assertEqual(self.uploads(state, lists=lists), ids)
        # Nor does it matter if the index has it under another name
        uploads = *self.UPLOADS, "15 PTP-N49-CUST 10.0.0.9(C431)"
        self.assertEqual(self.uploads(state, offer=offer, uploads=uploads), ids)

    def test_a_published_upload_of_an_older_preload_does_not_pass_for_the_newer_one(self):
        _, lists, _ = make_lists(
            {self.PLACE: [Known("11.0.0.140", "C431E5R2P3", [[40], [31], [12]])]}
        )
        uploads = *self.UPLOADS, "42 PTP-N49-PRELOAD 11.0.0.3(C431R2)"
        newer = self.state("11.0.0.140", "11.0.0.5", "11.0.0.3")
        self.assertEqual(self.uploads(newer, uploads=uploads, lists=lists), [[40], [31], [42]])

    def test_every_build_in_the_data_of_this_clone_is_in_the_list_of_its_phone(self):
        records = match.load(str(CLONE / update.LANES))
        index = Index.load(str(CLONE / update.PACKAGES))
        history = History(str(CLONE / update.BUILDS), Gone(mock.Mock(), "no such file"))
        history.note(records, match.AskedOnce(mock.Mock()))
        devices, nothing = Devices.load(CLONE / update.DEVICES), catalog.join([])
        known = stock.known_builds(records, history, index, nothing, nothing)
        phones = catalog.list_phones(known, devices, FakePackages(), Counter(), defaultdict(list))
        newest, listed = {}, {}
        for made, lists in phones:
            newest |= catalog.by_name(made)
            listed |= catalog.by_name(lists)
        self.assertLessEqual(newest.items(), listed.items())
        parts = Parts(index)
        for lane, each in records.items():
            for state in filter(None, (each.state, each.previous)):
                if state == each.state or all(parts.find(lane, state)[:2]):
                    self.assertIn((lane.model, lane.tag, *compose(state)), listed)
        for (model, tag, _), (_, each) in stock.newest(records).items():
            files = newest[model, tag, *split_build(each.build)]
            self.assertEqual(files, [number for number in each.ids if number])


if __name__ == "__main__":
    unittest.main()
