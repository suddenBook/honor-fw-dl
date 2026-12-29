"""Finds out which older builds HONOR's update server knows.

The server has no list of them, but it tells versions that were registered together from any others.
So it is asked about every combination of base, cust and preload that the order of upload suggests,
lane by lane and the oldest first. The next search goes on from there, so that it asks only about
new uploads.
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import astuple, dataclass, field, replace
from itertools import chain, groupby
from math import inf
from pathlib import Path
from time import monotonic
from typing import Any

from honorfw import files, match
from honorfw.api import KeysRefused, Offer, Refusal, State
from honorfw.cdn import fetch_package, is_due
from honorfw.http import Client, GaveUp, Unanswered
from honorfw.index import Index, Upload
from honorfw.match import AskedOnce, Lane, Record
from honorfw.versions import Cust, Whole, parse

MARGIN = 15_000  # ids of three weeks, since HONOR may register a build days after its upload
CLEARED = 213_000  # HONOR has deleted most packages with a lower id
SAVE_AFTER = 500  # questions. As many in a row without an answer end the search


@dataclass
class Builds:
    """The builds of a lane that the server knows. Every combination whose newest part has an id up
    to `asked` has had its turn, and `silent` holds those that got no answer."""

    asked: int = 0
    known: set[State] = field(default_factory=set)
    silent: set[State] = field(default_factory=set)


class Gone:
    """The packages that HONOR has deleted.

    It takes a client of its own. If that gives up, the others can still go on.
    """

    def __init__(self, client: Client, path: str) -> None:
        self._client, self._path = client, path
        listed = Path(path).read_text("utf-8") if Path(path).exists() else ""
        self.ids = {int(number) for number in listed.split()}
        self._there: set[int] = set()

    def save(self) -> None:
        files.write(self._path, "".join(f"{number}\n" for number in sorted(self.ids)))

    def is_gone(self, package_id: int) -> bool:
        """Look a package up, once per run, and list it if it is gone; save() keeps the list. One
        that gets no answer counts as there."""
        if package_id not in self.ids and package_id not in self._there:
            there = self._is_there(package_id, otherwise=True)
            (self._there if there else self.ids).add(package_id)
        return package_id in self.ids

    def look_again(self, week: int) -> set[int]:
        """Look up the listed packages that have their turn in this week of the year. Those that
        are there after all leave the list and are returned, so that a wrong answer does not
        last."""
        due = sorted(number for number in self.ids if is_due(number, week))
        back = {number for number in due if self._is_there(number, otherwise=False)}
        self.ids -= back
        return back

    def _is_there(self, package_id: int, otherwise: bool) -> bool:
        """Whether the CDN has a package, or what to assume without an answer."""
        try:
            return fetch_package(self._client, package_id) is not None
        except GaveUp:
            raise
        except Unanswered:
            return otherwise


class Parts:
    """The packages of the index as parts of builds."""

    def __init__(self, index: Index) -> None:
        self._index, self._releases = index, index.releases()
        self._ids: defaultdict[str, list[int]] = defaultdict(list)
        self._custs: defaultdict[tuple[int, ...], list[Upload]] = defaultdict(list)
        self._whole: defaultdict[tuple[str, str, str], dict[State, int]] = defaultdict(dict)
        self.newest = 0
        for upload in index:
            version = upload.version
            self.newest = upload.id
            self._ids[version.text].append(upload.id)
            if isinstance(version, Cust):
                self._custs[version.number].append(upload)
            elif isinstance(version, Whole) and (preload := version.preload):
                state = State(version.base.text, version.cust.text, preload.text)
                self._whole[preload.model, preload.tag, preload.variant][state] = upload.id

    def combine(self, lane: Lane, record: Record) -> dict[State, int]:
        """Every build that a lane may have had, with the id of its newest part."""
        preload = parse(record.state.preload) if record.state else None
        confirmed = preload.text if preload and preload.variant == lane.variant else ""
        found = match.combinations(lane, self._releases, confirmed)
        # A cust or preload seems to belong to a test base that was uploaded in between. So the
        # releases are combined without test bases, and only the test builds with them.
        for state, newest in match.combinations(lane, self._index, confirmed).items():
            if parse(state.base).test:
                found[state] = newest
        return found | self._whole.get((lane.model, lane.tag, lane.variant), {})

    def find(self, lane: Lane, state: State) -> list[list[int]]:
        """The ids of all uploads of base, cust and preload, the oldest first. A build that is one
        whole package has a single list. The list of a part that is not in the index is empty; for
        a preload that means that HONOR has never released it."""
        if whole := self._ids.get(" + ".join(astuple(state))):
            return [whole]
        custs = self._custs.get(parse(state.cust).number, [])
        return [
            self._ids.get(state.base, []),
            [upload.id for upload in custs if match.serves(upload.version, lane)],
            self._ids.get(state.preload, []),
        ]


class History:
    """The builds of all lanes that the server knows, as far as it has been asked."""

    def __init__(self, path: str, gone: Gone) -> None:
        """Take up what earlier searches have found, if there are any."""
        self._path, self.gone = path, gone
        self.is_behind = False  # whether the last search has left something for the next one
        self.trouble: Exception | None = None  # what has ended it before its time
        self.lanes: defaultdict[Lane, Builds] = defaultdict(Builds)
        if Path(path).exists():
            for lane, entry in match.read_lanes(path).items():
                known, silent = (
                    {_state(lane, *names) for names in entry.get(key, ())}
                    for key in ("known", "silent")
                )
                self.lanes[lane] = Builds(entry.get("asked", 0), known, silent)

    def save(self) -> None:
        entries = {lane: _entry(builds) for lane, builds in self.lanes.items()}
        match.write_lanes(self._path, {lane: entry for lane, entry in entries.items() if entry})
        self.gone.save()

    def note(self, records: Mapping[Lane, Record], server: AskedOnce) -> None:
        """Take over the builds in the records and what the server has said so far."""
        for lane, record in records.items():
            for state in filter(None, (record.previous, record.state)):
                self._file(lane, state)
        for (model, vendor_country, state), answer in server.answers.items():
            self._learn(Lane(model, parse(state.cust).tag, vendor_country, ""), state, answer)

    def expect(self, late: set[int], index: Index, records: Mapping[Lane, Record]) -> None:
        """Let the builds with packages that have come late wait like those without an answer. Their
        turn may be over already, and this search may end before it gets to them."""
        farthest = max((builds.asked for builds in self.lanes.values()), default=0)
        if min(late, default=inf) > farthest:
            return
        parts = Parts(index)
        for lane in match.lanes(index, records):
            builds = self.lanes[lane]
            for state, newest in parts.combine(lane, records.get(lane, Record())).items():
                ids = parts.find(lane, state)
                is_over = self._complete(newest, ids) <= builds.asked and state not in builds.known
                if is_over and not late.isdisjoint(chain(*ids)):
                    builds.silent.add(state)
        self.save()

    def ask(
        self,
        server: AskedOnce,
        index: Index,
        records: Mapping[Lane, Record],
        wanted: Iterable[Lane],
        until: float,
    ) -> dict[Lane, Exception]:
        """Go on with the search in the wanted lanes until a time of the monotonic clock. Whatever
        ends it, all that it has found is saved, and `is_behind` tells whether something is left.

        The run can do without this search, so trouble is returned with its lane instead of raised.
        The other lanes still get their turn, unless the connection or the keys fail for good.
        """
        parts, silence, self.is_behind = Parts(index), 0, True
        troubles: dict[Lane, Exception] = {}
        try:
            for lane in sorted(wanted, key=self._turn):
                try:
                    for state in self._open(lane, parts, records.get(lane, Record())):
                        if monotonic() >= until:
                            return troubles
                        silence = 0 if self._put(server, lane, state) else silence + 1
                        if silence >= SAVE_AFTER:
                            raise GaveUp(f"no answer to {silence} questions in a row")
                except OSError:  # the finds cannot be saved, so nothing more must be asked
                    raise
                except Exception as problem:
                    troubles[lane] = problem
                    if isinstance(problem, (GaveUp, KeysRefused)):
                        self.trouble = problem
                        break
            else:
                self.is_behind = False
        finally:
            self.save()
        return troubles

    def _turn(self, lane: Lane) -> tuple[int, bool, bool, int]:
        """Lanes that nobody has asked about yet come first, and among them those of China. The
        others mostly have new uploads, which are asked about for weeks anyway. Those with silent
        builds are the last, and with the most of them at the very end: after a row of questions
        without an answer the client gives up, and nobody behind them would ever have a turn."""
        builds = self.lanes[lane]
        in_china = lane.vendor_country.endswith("/cn")
        return len(builds.silent), builds.asked > 0, not in_china, builds.asked

    def _open(self, lane: Lane, parts: Parts, record: Record) -> Iterator[State]:
        """The builds of a lane that need an answer, in the order of upload and then the ones that
        got none last time.

        Whoever comes back for the next one has dealt with the last one. So the lane counts as
        asked up to an id as soon as all that this package has made possible have had their turn.
        Only the newest packages do not count yet. Without a confirmed variant there is nothing to
        ask about.
        """
        builds, waiting = self.lanes[lane], {}
        silent = sorted(builds.silent, key=astuple)
        for state, newest in parts.combine(lane, record).items():
            ids = parts.find(lane, state)
            complete = self._complete(newest, ids)
            if complete > builds.asked and state not in builds.silent:
                waiting[state] = complete

        def is_open(state: State) -> bool:
            if state in builds.known:
                return False
            if any(map(self._is_lost, parts.find(lane, state))):
                builds.silent.discard(state)
                return False
            return True

        for newest, states in groupby(sorted(waiting, key=waiting.get), key=waiting.get):
            yield from filter(is_open, states)
            builds.asked = max(builds.asked, min(newest, parts.newest - MARGIN))
        yield from filter(is_open, silent)

    def _complete(self, newest: int, parts: list[list[int]]) -> int:
        """The id with which a build became complete. That is a later one if HONOR has deleted a
        part and uploaded it again."""
        left = ([number for number in ids if number not in self.gone.ids] for ids in parts)
        return max([newest, *(ids[0] for ids in left if ids)])

    def _is_lost(self, ids: list[int]) -> bool:
        """Whether HONOR has deleted all uploads of a part. Only old ones have to be looked up."""
        return bool(ids) and all(
            number in self.gone.ids or number < CLEARED and self.gone.is_gone(number)
            for number in reversed(ids)
        )

    def _put(self, server: AskedOnce, lane: Lane, state: State) -> bool:
        """Ask about a build and tell whether there is an answer. If not, the build has to wait for
        the next search."""
        silent, count = self.lanes[lane].silent, server.count
        try:
            answer = server.recovery(lane.model, lane.vendor_country, state)
        except GaveUp:
            raise
        except Unanswered:
            silent.add(state)
        else:
            self._learn(lane, state, answer)
            silent.discard(state)
        if server.count > count and server.count % SAVE_AFTER == 0:
            self.save()
            print(f"{server.count} questions so far, now at {' '.join(astuple(lane))}", flush=True)
        return state not in silent

    def _learn(self, lane: Lane, state: State, answer: Offer | Refusal) -> None:
        """Only versions that were never registered together are unknown to the server. What it
        offers is a build too."""
        if isinstance(answer, Offer):
            self._file(lane, answer.state)
        if answer is not Refusal.UNREGISTERED:
            self._file(lane, state)

    def _file(self, lane: Lane, state: State) -> None:
        """Add a build to the variant that it is for, unless it is for another phone or region."""
        cust, preload = parse(state.cust), parse(state.preload)
        if (cust.model, cust.tag) == (preload.model, preload.tag) == (lane.model, lane.tag):
            builds = self.lanes[replace(lane, variant=preload.variant)]
            builds.known.add(state)
            builds.silent.discard(state)


def _entry(builds: Builds) -> dict[str, Any]:
    entry = {
        "asked": builds.asked,
        "known": sorted(map(_names, builds.known)),
        "silent": sorted(map(_names, builds.silent)),
    }
    return {key: value for key, value in entry.items() if value}


def _names(state: State) -> list[str]:
    """The name of the base and the numbers of the others. The rest of their names is the lane."""
    cust, preload = (re.search(r"[\d.]+(?=\()", name)[0] for name in (state.cust, state.preload))
    return [state.base, cust, preload]


def _state(lane: Lane, base: str, cust: str, preload: str) -> State:
    return State(
        base,
        f"{lane.model}-CUST {cust}({lane.tag})",
        f"{lane.model}-PRELOAD {preload}({lane.tag}{lane.variant})",
    )
