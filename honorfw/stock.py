"""Which builds HONOR knows, and which packages each of them consists of."""

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import astuple
from functools import partial
from operator import itemgetter

from honorfw import versions
from honorfw.api import State
from honorfw.catalog import Catalog, Known, Place, builds, by_name
from honorfw.history import History, Parts
from honorfw.index import Index
from honorfw.match import Lane, Record
from honorfw.versions import Preload


def newest(records: Mapping[Lane, Record]) -> dict[Place, tuple[Lane, Record]]:
    """The newest confirmed build for each place, and the lane that led to it.

    Two lanes can lead to the same place, since an update may change the preload variant.
    """

    def age(entry: tuple[Lane, Record]) -> tuple[tuple[int, ...], tuple[int, ...]]:
        version = entry[1].build.partition(" ")[2].partition("C")[0]
        return versions.numbers(version), tuple(number or 0 for number in entry[1].ids or ())

    found = {}
    for lane, record in sorted(records.items(), key=age):
        if record.ids and record.state:
            preload = versions.parse(record.state.preload)
            variant = preload.variant if isinstance(preload, Preload) else lane.variant
            found[lane.model, lane.tag, variant] = lane, record
    return found


def offered(record: Record) -> Known:
    """The build that HONOR offers, in just the packages that it names."""
    uploads = [[number] for number in record.ids if number]
    return Known(*versions.split_build(record.build), uploads, offered=True)


def known_builds(
    records: Mapping[Lane, Record],
    history: History,
    index: Index,
    last: Catalog,
    published: Catalog,
) -> dict[Place, list[Known]]:
    """All builds that HONOR knows and whose packages may be there, by their places.

    The first one of a place that turns out to be complete goes to the catalog, unless it is a test
    build. So if HONOR offers a build, that leads, followed by the one in the last catalog. Then
    come all others, the releases before the test builds and the newest first. What is published,
    be it in the catalog or in a list, keeps its packages if it can.
    """
    offers = {place: record for place, (_, record) in newest(records).items()}
    states: defaultdict[Place, set[State]] = defaultdict(set)
    for lane, found in history.lanes.items():
        states[lane.model, lane.tag, lane.variant] |= found.known
    for place, record in offers.items():
        states[place].add(record.state)
    shown = {
        (build["model"], region["code"], build["variant"]): (build["version"], build["build"])
        for _, region, build in builds(last)
    }

    def rank(place: Place, state: State, build: Known) -> tuple:
        base, cust, preload = map(versions.parse, astuple(state))
        numbers = base.number, cust.number, preload.number
        is_shown = place in offers and (build.version, build.build) == shown.get(place)
        newest_ids = [ids[0] for ids in build.uploads]
        return build.offered, is_shown, not base.test, numbers, newest_ids

    stock = Stock(records, index, last, published, history.gone.ids)
    known = {}
    for place, found in states.items():
        ranked = [
            (rank(place, state, build), build)
            for state in found
            if (build := stock.find(place, state, offers.get(place)))
        ]
        if ranked:
            ranked.sort(key=itemgetter(0), reverse=True)
            known[place] = [build for _, build in ranked]
    return known


class Stock:
    """Finds the packages that a build consists of."""

    def __init__(
        self,
        records: Mapping[Lane, Record],
        index: Index,
        last: Catalog,
        published: Catalog,
        gone: Collection[int],
    ) -> None:
        self._parts, self._gone = Parts(index), frozenset(gone)
        self._indexed = {upload.id: upload.version for upload in index}
        self._named = {number for record in records.values() for number in record.ids or ()}
        self._published = {int(number) for number in published["files"]}
        # The lists can be ahead of the catalog, which only a run that gets to its end replaces
        self._newest = max(map(int, last.get("files", ())), default=0)
        self._by_name = by_name(published)

    def find(self, place: Place, state: State, offer: Record | None) -> Known | None:
        """A build with all uploads of its parts, or None if one of them has no upload that is left.
        What HONOR offers comes back in any case, so that the loss is reported."""
        model, tag, variant = place
        is_offered = offer is not None and offer.state == state
        name = versions.split_build(offer.build) if is_offered else versions.compose(state)
        own = offer.ids if is_offered else ()
        published = self._by_name.get((model, tag, *name), ())
        uploads = [list(ids) for ids in self._parts.find(Lane(model, tag, "", variant), state)]
        if len(uploads) > 1:
            # The index can lack a package that HONOR offers, or one that is published because
            # HONOR has offered it before
            for ids, number in [*zip(uploads, own), *zip(uploads, published)]:
                is_extra = number in own or number not in self._indexed
                if number and is_extra and number not in ids:
                    ids.append(number)
        if not uploads[-1]:  # HONOR has never released this preload
            uploads.pop()
        if not all(uploads) or not is_offered and any(map(self._gone.issuperset, uploads)):
            return None
        for ids in uploads:
            rank = partial(self._rank, model=model, own=own, published=published)
            ids.sort(key=rank, reverse=True)
        return Known(*name, uploads, is_offered)

    def _rank(
        self, number: int, model: str, own: Collection[int | None], published: Collection[int]
    ) -> tuple[bool | int, ...]:
        """How good an upload is for a build. A published build keeps its packages unless something
        new has come up, and a new one gets those that others have already, or else the newest."""
        made_for = getattr(self._indexed.get(number), "model", model)
        return (
            number in own,  # HONOR offers it to this very phone
            made_for == model,
            len(made_for) == len(model),  # MTN-NXX is for MTN-N21, and MTN-NXXX for MTN-N21X
            bool(published) and number > self._newest,  # nobody has looked at it yet
            number in published,
            number in self._named,
            number in self._published,
            number,
        )
