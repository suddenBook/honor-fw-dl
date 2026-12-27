"""Finds out which versions a phone can have installed, and follows the server to its newest build.

The update server answers only for base, cust and preload versions that were released together, and
it never says which ones were. The order of upload gives them away: a release starts with its base,
its custs and preloads follow, and a part that is not uploaded again is still the one from before.

The server often repeats an old build instead of leading on to a newer one that it has. So the
newest releases that were uploaded after the build it leads to are tried as well.
"""

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Container, Iterable, Iterator, Mapping
from dataclasses import astuple, dataclass, replace
from itertools import groupby

from honorfw import files
from honorfw.api import Offer, Refusal, State, UpdateServer
from honorfw.http import GaveUp, Unanswered
from honorfw.index import Index, Upload
from honorfw.versions import (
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
    with open(path, encoding="utf-8") as file:
        return {Lane(*name.split(" ")): _record(entry) for name, entry in json.load(file).items()}


def save(path: str, records: dict[Lane, Record]) -> None:
    """Write one lane per line, so that a change to a lane is a change to its line."""
    entries = ((" ".join(astuple(lane)), _entry(records[lane])) for lane in sorted(records))
    lines = (f"{json.dumps(name)}: {json.dumps(entry)}" for name, entry in entries)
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
        if isinstance(version, Base):
            continue
        if "XX" not in version.model and version.tag not in _SHARED:
            phone = Lane(version.model, version.tag, upload.vendor_country, FACTORY)
            phones.add(phone)
            if isinstance(version, Preload):
                known.add(replace(phone, variant=version.variant))
    return sorted(known | (phones - {replace(lane, variant=FACTORY) for lane in known}))


def refresh_all(
    server: UpdateServer, index: Index, records: dict[Lane, Record], wanted: Iterable[Lane]
) -> dict[Lane, str]:
    """Bring the wanted lanes up to date. Returns those that may have missed a build because the
    server gave no proper answer, with what went wrong. If the connection or the credentials fail
    for good, that is raised, and the records hold everything up to there.

    The variants of a phone share base and cust, so what one of them has found helps the others.
    Some have moved on to the same variant, so that they would ask the same questions.
    """
    silent = {}
    for _, variants in groupby(sorted(wanted), key=lambda lane: replace(lane, variant="")):
        solved: set[tuple[str, str]] = set()
        once = _AskedOnce(server)
        for lane in sorted(variants, key=lambda lane: records.get(lane, Record()).state is None):
            known = records.get(lane, Record())
            record, silence = _advance(once, lane, known, index, solved=solved)
            records.pop(replace(lane, variant=FACTORY), None)
            records[_confirmed(lane, record)] = record
            if silence:
                silent[lane] = str(silence)
            solved |= {(s.base, s.cust) for s in (record.previous, record.state) if s}
    return silent


class _AskedOnce:
    """Puts every question to the server once and remembers the answer."""

    def __init__(self, server: UpdateServer) -> None:
        self._server = server
        self._answers: dict[tuple[str, str, State], Offer | Refusal] = {}

    def recovery(self, model: str, vendor_country: str, state: State) -> Offer | Refusal:
        question = model, vendor_country, state
        if question not in self._answers:
            self._answers[question] = self._server.recovery(*question)
        return self._answers[question]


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

    Some demo units are offered the firmware from the shops, which is no build for a demo unit."""
    if parse(offer.state.cust).tag != lane.tag:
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
    preloads = _newest_first(_preloads(lane, index))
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
    preloads = _newest_first(_preloads(replace(lane, variant=preload.variant), index))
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
    bases = _newest_first(_bases(lane, index))
    if not bases:
        return
    parts = preloads[:1] + _newest_first(preloads[1:] + custs)
    moments = []
    for part in parts:
        if fitting := [base for base in bases if _fits(part.version, base.version)]:
            moments.append((_base_of(part, fitting), part.id))
    moments += [(base, base.id) for base in bases]
    for base, moment in moments:
        if cust := _current(custs, base, moment):
            yield base, cust, moment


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


def _fits(part: Cust | Preload, base: Base) -> bool:
    """As a rule no part has a higher number than its base, but the cust of a demo unit may. A cust
    is made anew for every system version, while a preload may still be the one of the version
    before."""
    if isinstance(part, Cust):
        in_order = part.number <= base.number or edition(part.tag) == DEMO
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


def _preloads(lane: Lane, index: Index) -> list[Upload]:
    return [
        upload
        for upload in index
        if isinstance(version := upload.version, Preload)
        and (version.model, version.tag, version.variant) == (lane.model, lane.tag, lane.variant)
    ]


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
        if not isinstance(version := upload.version, Base)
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
        if not isinstance(version, Base):
            named.add(_family(version.model))
        elif version.market == market:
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
