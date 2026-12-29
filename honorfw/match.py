"""Finds out which versions a phone can have installed, and follows the server to its newest build.

The update server answers only for base, cust and preload versions that were released together, and
it never says which ones were. The order of upload gives them away: a release starts with its base,
its custs and preloads follow, and a part that is not uploaded again is still the one from before.

The server often repeats an old build instead of leading on to a newer one that it has. So the
newest releases that were uploaded after the build it leads to are tried as well.
"""

import hashlib
import json
import math
from collections import Counter, defaultdict
from collections.abc import Container, Iterable, Iterator, Mapping
from dataclasses import astuple, dataclass, replace
from itertools import groupby, product
from typing import Any

from honorfw import files
from honorfw.api import Offer, Refusal, State, UpdateServer
from honorfw.http import GaveUp, Unanswered
from honorfw.index import Index, Upload
from honorfw.versions import (
    COMPANY,
    DEMO,
    RETAIL,
    Base,
    Cust,
    Preload,
    edition,
    parse,
    prefix,
)

FACTORY = "factory"  # stands for the variant of a phone until the server has confirmed one
GUESSES = 12  # the most a lane gets in one run, and as many for releases after its newest build
FACTORY_GUESSES = 36  # a dozen names for the preload, each with three releases
SIDE_BY_SIDE = 60  # a part uploaded this soon after a base still goes with it
REACH = 30_000  # ids of six weeks. No region is known to have waited longer for its parts
_SHARED = {"C901": {"C94", "C185", "C605", "C636"}, "C903": {"C186", "C363"}}  # one cust for all


@dataclass(frozen=True, order=True)
class Lane:
    """A phone as sold: a model, its region, and the variant of its preinstalled apps.

    HONOR uploads a preload only when it changes. As long as a phone has the one from the factory,
    only its cust is known, and the variant is FACTORY until the server confirms a real one.
    """

    model: str
    tag: str
    vendor_country: str
    variant: str


@dataclass(frozen=True)
class Record:
    """What is known about a lane: its newest build, or the guesses the server turned down.

    The last id is None if the preload was never uploaded. Base and cust are the whole firmware
    then, and the phone keeps the preload it has.
    """

    build: str = ""
    ids: tuple[int, int, int | None] | None = None
    state: State | None = None
    previous: State | None = None
    refused: frozenset[str] = frozenset()


def load(path: str) -> dict[Lane, Record]:
    return {lane: _record(entry) for lane, entry in read_lanes(path).items()}


def save(path: str, records: dict[Lane, Record]) -> None:
    write_lanes(path, {lane: _entry(record) for lane, record in records.items()})


def read_lanes(path: str) -> dict[Lane, dict[str, Any]]:
    with open(path, encoding="utf-8") as file:
        return {Lane(*name.split(" ")): entry for name, entry in json.load(file).items()}


def write_lanes(path: str, entries: dict[Lane, dict[str, Any]]) -> None:
    """Write one lane per line, so that a change to a lane is a change to its line."""
    named = ((" ".join(astuple(lane)), entries[lane]) for lane in sorted(entries))
    lines = (f"{json.dumps(name)}: {json.dumps(entry)}" for name, entry in named)
    files.write(path, "{\n" + ",\n".join(lines) + "\n}\n")


def _entry(record: Record) -> dict[str, object]:
    entry = {
        "build": record.build,
        "ids": record.ids,
        "state": record.state and astuple(record.state),
        "previous": record.previous and astuple(record.previous),
        "refused": sorted(record.refused),
    }
    return {key: value for key, value in entry.items() if value}


def _record(entry: dict) -> Record:
    return Record(
        build=entry.get("build", ""),
        ids=tuple(entry["ids"]) if "ids" in entry else None,
        state=State(*entry["state"]) if "state" in entry else None,
        previous=State(*entry["previous"]) if "previous" in entry else None,
        refused=frozenset(entry.get("refused", ())),
    )


def lanes(index: Index, records: Mapping[Lane, Record]) -> list[Lane]:
    """Every phone, tablet and television, in all variants that the index or the server knows."""
    known = {lane for lane, record in records.items() if record.build}
    phones = set()
    for upload in index:
        version = upload.version
        if not isinstance(version, (Cust, Preload)):
            continue
        if "XX" not in version.model and version.tag not in _SHARED:
            phone = Lane(version.model, version.tag, upload.vendor_country, FACTORY)
            phones.add(phone)
            if isinstance(version, Preload):
                known.add(replace(phone, variant=version.variant))
    return sorted(known | (phones - {replace(lane, variant=FACTORY) for lane in known}))


class AskedOnce:
    """Puts every question to the server once, remembers the answer and counts the questions.

    Some variants of a phone have moved on to the same one, so that they ask the same questions,
    and the search for older builds comes across what the search for the newest ones has asked.
    """

    def __init__(self, server: UpdateServer) -> None:
        self._server = server
        self.answers: dict[tuple[str, str, State], Offer | Refusal] = {}
        self.count = 0

    def recovery(self, model: str, vendor_country: str, state: State) -> Offer | Refusal:
        question = model, vendor_country, state
        if question not in self.answers:
            self.count += 1
            self.answers[question] = self._server.recovery(*question)
        return self.answers[question]


def refresh_all(
    server: AskedOnce, index: Index, records: dict[Lane, Record], wanted: Iterable[Lane]
) -> dict[Lane, str]:
    """Bring the wanted lanes up to date. Returns those that may have missed a build because the
    server gave no proper answer, with what went wrong. If the connection or the credentials fail
    for good, that is raised, and the records hold everything up to there.

    The variants of a phone share base and cust, so what one of them has found helps the others.
    """
    silent = {}
    for _, variants in groupby(sorted(wanted), key=lambda lane: replace(lane, variant="")):
        solved: set[tuple[str, str]] = set()
        for lane in sorted(variants, key=lambda lane: records.get(lane, Record()).state is None):
            known = records.get(lane, Record())
            record, silence = _advance(server, lane, known, index, solved=solved)
            records.pop(replace(lane, variant=FACTORY), None)
            records[_confirmed(lane, record)] = record
            if silence:
                silent[lane] = str(silence)
            solved |= {(s.base, s.cust) for s in (record.previous, record.state) if s}
    return silent


def _confirmed(lane: Lane, record: Record) -> Lane:
    """The lane under its real variant, as soon as that is known."""
    if lane.variant != FACTORY or record.state is None:
        return lane
    return replace(lane, variant=parse(record.state.preload).variant)


def refresh(server: UpdateServer, lane: Lane, record: Record, index: Index) -> Record:
    """Bring one lane up to date. Raises Unanswered if silence has kept it from finding a build."""
    found, silence = _advance(server, lane, record, index)
    if silence and found.ids == record.ids:
        raise silence
    return found


def _advance(
    server: UpdateServer,
    lane: Lane,
    record: Record,
    index: Index,
    solved: Container[tuple[str, str]] = (),
) -> tuple[Record, Unanswered | None]:
    """Go on from the lane's newest build, or else look for a state that the server accepts. From
    where that leads, go on to what was uploaded later.

    The server may not accept a build as installed yet when it already offers it; then the state
    before leads there again. A guess that led nowhere can be right later, because packages are
    uploaded before their release, but it waits until all others have had their turn. The base and
    cust that other variants have solved go first.
    """
    for state in filter(None, (record.state, record.previous)):
        answer = _follow(server, lane, state, record.previous, index)
        if isinstance(answer, Record):
            return _catch_up(server, lane, _newer(answer, record), index, solved)
        if isinstance(answer, Unanswered):
            return record, answer
    guesses = sorted(candidates(lane, index), key=lambda s: (s.base, s.cust) not in solved)
    fresh = [state for state in guesses if _digest(state) not in record.refused]
    refused = record.refused if fresh else frozenset()
    limit = FACTORY_GUESSES if lane.variant == FACTORY else GUESSES
    answers = {}
    for state in (fresh or guesses)[:limit]:
        answer = _follow(server, lane, state, None, index)
        if isinstance(answer, Record):
            return _catch_up(server, lane, _newer(answer, record), index, solved)
        answers[_digest(state)] = answer
    silence = next((a for a in answers.values() if isinstance(a, Unanswered)), None)
    if any(isinstance(answer, Refusal) for answer in answers.values()):
        record = replace(record, refused=refused | answers.keys())
    return record, silence


def _catch_up(
    server: UpdateServer,
    lane: Lane,
    record: Record,
    index: Index,
    solved: Container[tuple[str, str]],
) -> tuple[Record, Unanswered | None]:
    """Try the releases that were uploaded after the build that the server has led to."""
    silence = None
    for state in _later(lane, record.state, index, solved):
        answer = _follow(server, lane, state, record.state, index)
        if isinstance(answer, Record) and _newer(record, answer) is answer:
            return answer, None
        if isinstance(answer, Unanswered):
            silence = answer
    return record, silence


def _follow(
    server: UpdateServer, lane: Lane, state: State, previous: State | None, index: Index
) -> Record | Refusal | Unanswered:
    """Install one offer after the other until the server offers what is installed already, or has
    nothing more to say."""
    offer = _ask(server, lane, state, index)
    if not isinstance(offer, Offer):
        return offer
    installed = {state}
    while offer.state not in installed:
        previous, state = state, offer.state
        installed.add(state)
        answer = _ask(server, lane, state, index)
        if not isinstance(answer, Offer):
            break
        offer = answer
    return Record(offer.build, offer.ids, offer.state, previous)


def _ask(
    server: UpdateServer, lane: Lane, state: State, index: Index
) -> Offer | Refusal | Unanswered:
    """Put a question. Only trouble that concerns all lanes is raised."""
    try:
        answer = server.recovery(lane.model, lane.vendor_country, state)
    except GaveUp:
        raise
    except Unanswered as silence:
        return silence
    return _completed(answer, lane, index) if isinstance(answer, Offer) else answer


def _completed(offer: Offer, lane: Lane, index: Index) -> Offer | Refusal:
    """Add the packages that the server has left out. It still names their versions, and the index
    knows the packages by name. A preload that is not there was never uploaded: the phone keeps
    the one from the factory, and the offer is complete without it.

    Some demo units are offered the firmware from the shops, which is no build for a demo unit. A
    test build is never the newest one of a phone."""
    if parse(offer.state.cust).tag != lane.tag or parse(offer.state.base).test:
        return Refusal.NO_PATH
    if None not in offer.ids:
        return offer
    known = {upload.version.text: upload.id for upload in [*index, *_custs(lane, index)]}
    names = astuple(offer.state)
    ids = tuple(number or known.get(name) for number, name in zip(offer.ids, names))
    return Refusal.PARTIAL if None in ids[:2] else replace(offer, ids=ids)


def _newer(found: Record, known: Record) -> Record:
    """A known build is never given up for an older one, even if the server offers that again.

    The version decides before the ids, because an older version may be uploaded once more after a
    newer one.
    """

    def age(record: Record) -> tuple:
        ids = [number or 0 for number in record.ids or ()]
        return (parse(record.state.base).number, ids) if record.state else ()

    return max(found, known, key=age)


def _digest(state: State) -> str:
    return hashlib.sha256("|".join(astuple(state)).encode()).hexdigest()[:8]


def candidates(lane: Lane, index: Index) -> Iterator[State]:
    """States the phone may be in, the most likely first.

    If none of its preloads was ever uploaded, it still has the one from the factory. The likely
    names for that are tried with the three newest releases.
    """
    custs = _custs(lane, index)
    preloads = _preloads(lane, index).get(lane.variant, [])
    releases = _releases(lane, custs, preloads, index)
    if preloads:
        parts = ((base, cust, _current(preloads, base, at)) for base, cust, at in releases)
        yield from dict.fromkeys(
            State(base.version.text, cust.version.text, preload.version.text)
            for base, cust, preload in parts
            if preload
        )
        return
    newest = dict.fromkeys((base.version.text, cust.version.text) for base, cust, _ in releases)
    for name in _factory_names(lane, custs, index) if newest else ():
        yield from (State(base, cust, name) for base, cust in list(newest)[:3])


def combinations(lane: Lane, index: Index, confirmed: str = "") -> dict[State, int]:
    """All states the phone may have been in so far, each with the id of its newest part.

    They are composed like the candidates, but more freely, since not only the first few of them
    are asked about. Regions share their bases, and some get their own parts only when the next
    bases are there. So a part goes not only with the last base before it, but with all that are
    up to REACH ids older, and that of a company edition with all older ones. And HONOR gives up
    some versions, so more than one may be in force.

    A release that came before all preloads of the phone counts too, however old it is, with the
    one from the factory. That may be the confirmed one or the first upload that fits. A variant
    that came after others has no such releases.
    """
    custs, variants = _newest_first(_custs(lane, index)), _preloads(lane, index)
    preloads = variants.get(lane.variant, [])
    confirmed_id = next((each.id for each in preloads if each.version.text == confirmed), 0)
    reach = math.inf if edition(lane.tag) == COMPANY else REACH
    found: dict[State, int] = {}
    for base, moment in _moments(preloads + custs, _bases(lane, index), reach):
        likely = _in_force(preloads, base, moment, confirmed)
        names = [(preload.version.text, preload.id) for preload in likely]
        of_all_variants = (_current(each, base, moment) for each in variants.values())
        if not names and (not preloads or not any(of_all_variants)):
            fitting = [each for each in preloads if _fits(each.version, base.version)]
            names = [(first.version.text, first.id) for first in fitting[-1:]]
            if confirmed:
                names.append((confirmed, confirmed_id))
        for cust, (name, number) in product(_in_force(custs, base, moment), names):
            state = State(base.version.text, cust.version.text, name)
            found[state] = max(found.get(state, 0), base.id, cust.id, number)
    return found


def _later(
    lane: Lane, known: State, index: Index, solved: Container[tuple[str, str]]
) -> list[State]:
    """States to try after the known one: the newest releases, and the one that the lane's newest
    package was uploaded for. What other variants have solved goes first.

    A newer cust was made for this very lane. A newer base alone may be meant for others that share
    the line, except in the shops of China. The phone keeps its preload until there is a newer one.
    """
    base, cust, preload = map(parse, astuple(known))
    custs = _custs(lane, index)
    preloads = _preloads(lane, index).get(preload.variant, [])
    has_own_line = _in_china(lane) and edition(lane.tag) == RETAIL
    states, own = {}, []
    for new_base, new_cust, moment in _releases(lane, custs, preloads, index):
        numbers = new_base.version.number, new_cust.version.number
        is_later = numbers[0] >= base.number and numbers[1] > cust.number
        is_patch = numbers[0] > base.number and numbers[1] == cust.number
        if is_later or is_patch and has_own_line:
            latest = _current(preloads, new_base, moment)
            is_newer = latest is not None and latest.version.number > preload.number
            parts = new_base.version, new_cust.version, latest.version if is_newer else preload
            state = State(*(part.text for part in parts))
            states[state] = (state.base, state.cust) in solved, numbers
            if moment != new_base.id:
                own.append(state)
    newest = sorted(states, key=states.get, reverse=True)[:GUESSES]
    return list(dict.fromkeys(newest + own[:1]))


def _releases(
    lane: Lane, custs: list[Upload], preloads: list[Upload], index: Index
) -> Iterator[tuple[Upload, Upload, int]]:
    """Bases with the cust that went with them at a certain moment, the most likely release first.

    The upload of its newest preload is the last moment when a release was certainly made for this
    very lane. Next come the other moments when it got a package of its own, the latest first, and
    then every other upload of the base.
    """
    parts = preloads[:1] + _newest_first(preloads[1:] + custs)
    for base, moment in _moments(parts, _newest_first(_bases(lane, index))):
        if cust := _current(custs, base, moment):
            yield base, cust, moment


def _moments(
    parts: list[Upload], bases: list[Upload], reach: float = 0
) -> Iterator[tuple[Upload, int]]:
    """Bases with the moments when they may have been released: when a part came that goes with
    them, in the order of the parts, and then when they came themselves. A part goes with the base
    before it, and with all others that are at most `reach` ids older."""
    for part in parts:
        if fitting := [base for base in bases if _fits(part.version, base.version)]:
            yield _base_of(part, fitting), part.id
            yield from ((base, part.id) for base in fitting if 0 < part.id - base.id <= reach)
    for base in bases:
        yield base, base.id


def _factory_names(lane: Lane, custs: list[Upload], index: Index) -> list[str]:
    """What the preload may be called that a phone came with and that was never uploaded.

    Its number starts like that of the phone's first cust. For the variant and the last digit, the
    names count that other phones of the same market, edition and time started with, the usual ones
    first.
    """
    started: dict[tuple[str, str], Preload] = {}
    for upload in index:
        version = upload.version
        if isinstance(version, Preload) and _in_china(upload) == _in_china(lane):
            if edition(version.tag) == edition(lane.tag):
                started.setdefault((version.model, version.tag), version)
    origin = min(custs, key=lambda cust: cust.id).version.number
    recent = [version for version in started.values() if version.number[0] >= origin[0] - 1]
    usual = Counter((version.variant, version.number[3]) for version in recent)
    number = ".".join(map(str, origin[:3]))
    return [
        f"{lane.model}-PRELOAD {number}.{last}({lane.tag}{variant})"
        for (variant, last), _ in usual.most_common()
        if lane.variant in (variant, FACTORY)
    ]


def _current(parts: list[Upload], base: Upload, moment: int) -> Upload | None:
    """The part that went with a base at a certain moment: the highest version that fits it."""
    latest = max(moment, base.id) + SIDE_BY_SIDE
    known = [part for part in parts if part.id <= latest and _fits(part.version, base.version)]
    return max(known, key=lambda part: (part.version.number, part.id), default=None)


def _in_force(parts: list[Upload], base: Upload, moment: int, confirmed: str = "") -> list[Upload]:
    """The parts that may have gone with a base at a certain moment: the current one, the last
    upload, the one that came at this very moment and the confirmed one. Mostly these are the same.
    Now and then a cust is ahead of its base: it came before, but has a higher number. The last one
    before the base may be such a cust. The parts are given and returned newest first."""
    latest = max(moment, base.id) + SIDE_BY_SIDE
    there = [part for part in parts if part.id <= latest]
    known = [
        part
        for part in there
        if _fits(part.version, base.version, at_once=0 < part.id - base.id <= SIDE_BY_SIDE)
    ]
    usual = [_current(parts, base, moment), *known[:1]]
    before = (
        part
        for part in there
        if part.id < base.id
        and isinstance(part.version, Cust)
        and part.version.number[:2] == base.version.number[:2]
    )
    last = next(before, None)
    if last and last.version.number > base.version.number:
        usual.append(last)
    chosen = {part.id for part in usual if part}
    chosen |= {part.id for part in known if moment == part.id or part.version.text == confirmed}
    return [part for part in there if part.id in chosen]


def _fits(part: Cust | Preload, base: Base, at_once: bool = False) -> bool:
    """As a rule no part has a higher number than its base, but the cust of a demo unit may, and
    one that follows its base at once. A cust is made anew for every system version, while a
    preload may still be the one of the version before."""
    if isinstance(part, Cust):
        in_order = part.number <= base.number or edition(part.tag) == DEMO or at_once
        return in_order and part.number[:2] == base.number[:2]
    return base.number[0] - 1 <= part.number[0] and part.number <= base.number


def _base_of(part: Upload, bases: list[Upload]) -> Upload:
    """The last base before a part, unless one follows at once, as it does in older releases."""
    return min(bases, key=lambda base: _distance(part, base))


def _distance(part: Upload, base: Upload) -> int:
    """How far apart the two were uploaded. A base after the part is the less likely one, so it
    has to be much closer to count."""
    ahead = part.id - base.id
    return ahead if ahead > 0 else -10 * ahead


def _preloads(lane: Lane, index: Index) -> dict[str, list[Upload]]:
    """The preloads of the lane's phone by their variants, the newest first."""
    phone = lane.model, lane.tag
    uploads = [
        upload
        for upload in index
        if isinstance(version := upload.version, Preload) and (version.model, version.tag) == phone
    ]
    variants: defaultdict[str, list[Upload]] = defaultdict(list)
    for upload in _newest_first(uploads):
        variants[upload.version.variant].append(upload)
    return variants


def _custs(lane: Lane, index: Index) -> list[Upload]:
    """The lane's custs. One that serves several models or regions is registered for each of them
    under their own name, so it is listed here as if it had been made for the lane alone."""
    custs = []
    for upload in index:
        cust = upload.version
        if isinstance(cust, Cust) and serves(cust, lane):
            text = cust.text.replace(cust.model, lane.model).replace(cust.tag, lane.tag)
            cust = Cust(lane.model, cust.number, lane.tag, text)
            custs.append(replace(upload, version=cust))
    return custs


def serves(cust: Cust, lane: Lane) -> bool:
    """Whether a cust is for this phone. BKQ-ANXX serves BKQ-AN00 and all its siblings, and C901 a
    group of regions."""
    siblings, shared, _ = cust.model.partition("XX")
    right_model = lane.model.startswith(siblings) if shared else lane.model == cust.model
    return right_model and (cust.tag == lane.tag or lane.tag in _SHARED.get(cust.tag, ()))


def _in_china(sold: Lane | Upload) -> bool:
    return sold.vendor_country.endswith("/cn")


def _bases(lane: Lane, index: Index) -> list[Upload]:
    """All uploads of the base line that the lane's model runs on: the one that was uploaded
    closest to the model's own packages.

    The region makes no difference, except that a new tag in China, such as CNC00, comes with a
    line of its own.
    """
    parts = [
        upload
        for upload in index
        if isinstance(version := upload.version, (Cust, Preload))
        and version.model == lane.model
        and (not _in_china(lane) or prefix(version.tag) == prefix(lane.tag))
    ]

    def closeness(line: list[Upload]) -> float:
        return sum(1 / (1 + _distance(part, _base_of(part, line))) for part in parts)

    return max(_lines(lane, index), key=closeness, default=[])


def _lines(lane: Lane, index: Index) -> list[list[Upload]]:
    """The base lines that may serve a model.

    A line belongs to the models it is named after. One named after no model at all belongs to
    those with a similar name: LGS bases run on LGE models. A model without any such line runs on
    that of another one. Most company editions in China have lines of their own.
    """
    in_china = "ENT" if prefix(lane.tag) == "ENT" else "CHN"
    market = in_china if _in_china(lane) else "OVS"
    lines: defaultdict[tuple[str, str], list[Upload]] = defaultdict(list)
    named = set()
    for upload in index:
        version = upload.version
        if isinstance(version, (Cust, Preload)):
            named.add(_family(version.model))
        elif isinstance(version, Base) and version.market == market:
            lines[version.family, version.group].append(upload)
    family = _family(lane.model)
    related = [
        uploads
        for (name, _), uploads in lines.items()
        if name == family or name not in named and name[:2] == family[:2]
    ]
    return related or list(lines.values())


def _family(model: str) -> str:
    return model.partition("-")[0]


def _newest_first(uploads: list[Upload]) -> list[Upload]:
    return sorted(uploads, key=lambda upload: -upload.id)
