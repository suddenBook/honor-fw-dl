"""The weekly run: finds new packages, asks HONOR about builds, names new phones and publishes."""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from itertools import groupby
from math import inf

from honorfw import match, versions
from honorfw.api import UpdateServer
from honorfw.catalog import (
    HOPELESS,
    NO_ANSWER,
    Catalog,
    Known,
    Packages,
    Place,
    Problems,
    builds,
    by_name,
    explain,
    join,
    load_lists,
    publish,
)
from honorfw.cdn import fetch_package
from honorfw.devices import Devices, english, home, read_names, stand_in
from honorfw.history import History
from honorfw.http import Client, GaveUp, Unanswered
from honorfw.index import Cursor, Index, scan
from honorfw.match import AskedOnce, Lane, Record
from honorfw.stock import known_builds
from honorfw.versions import RETAIL, Cust, Preload

PACKAGES = "data/packages.tsv"
SCAN = "data/scan.json"
LANES = "data/lanes.json"
BUILDS = "data/builds.json"
GONE = "data/gone.txt"
DEVICES = "data/devices.json"


def update(
    client: Client,
    server: UpdateServer,
    history: History,
    last: Catalog,
    until: float = inf,
    only_older: bool = False,
) -> str:
    """The weekly check: find new packages, ask for newer builds and about older ones, name new
    phones and publish.

    The search for older builds ends at a time of the monotonic clock. What is left then is for the
    next run, and that can do without all that comes before.

    When the connection is lost or the keys are refused, the run ends there: what it has found is
    saved, and the catalog stays as it was. The search for older builds is the exception, the run
    goes on without it. Only a run that gets to the end counts as the check of the week. Returns a
    summary.
    """
    today = datetime.now(UTC).date()
    problems: Problems = defaultdict(list)
    index, cursor, records = Index.load(PACKAGES), Cursor.load(SCAN), match.load(LANES)
    phones, indexed, once = Devices.load(DEVICES), len(index), AskedOnce(server)
    if not only_older:
        _find_new(client, once, history, index, cursor, records, problems)
    week = today.isocalendar().week
    looked_back = _look_back(history, once, index, records, until, week, problems)
    counts, findings = _publish_known(client, history, index, records, phones, last, week, problems)
    cursor.behind = history.is_behind
    if not only_older:
        cursor.checked = today.isoformat()
    cursor.save(SCAN)
    return "\n".join(
        [
            f"- {len(index) - indexed} new packages, up to id {cursor.next - 1}",
            looked_back,
            *counts,
            *(
                f"- {title}: {', '.join(dict.fromkeys(entries))}"
                for title, entries in (findings | problems).items()
                if entries
            ),
        ]
    )


def _find_new(
    client: Client,
    server: AskedOnce,
    history: History,
    index: Index,
    cursor: Cursor,
    records: dict[Lane, Record],
    problems: Problems,
) -> None:
    """Find new packages and ask for newer builds. Whatever ends that, all that it has found is
    saved."""
    indexed = {upload.id for upload in index}
    print(f"Looking for new packages from id {cursor.next}", flush=True)
    try:
        for number, problem in scan(client, index, cursor).items():
            problems[explain(problem)].append(f"package {number}")
    finally:
        index.save(PACKAGES)
        cursor.save(SCAN)
    history.expect({upload.id for upload in index} - indexed, index, records)
    try:
        _refresh(server, index.releases(), records, problems)
    finally:
        match.save(LANES, records)
        history.note(records, server)
        history.save()


def _refresh(
    server: AskedOnce, index: Index, records: dict[Lane, Record], problems: Problems
) -> None:
    """Ask for newer builds model by model, so that trouble with one does not stop the others. If
    most questions stay without an answer, the run ends here."""
    lanes, answered = match.lanes(index, records), 0
    print(f"Asking HONOR about {len(lanes)} variants of all phones", flush=True)
    for model, group in groupby(lanes, key=lambda lane: lane.model):
        wanted = list(group)
        try:
            silent = match.refresh_all(server, index, records, wanted)
        except HOPELESS:
            raise
        except Exception as problem:
            problems[explain(problem)].append(model)
            continue
        answered += len(wanted) - len(silent)
        for lane, reason in silent.items():
            problems[f"{NO_ANSWER} ({reason})"].append(f"{lane.model} {lane.tag} {lane.variant}")
    if answered < len(lanes) / 2:
        raise Unanswered("; ".join(filter(problems.get, problems)))


def _look_back(
    history: History,
    server: AskedOnce,
    index: Index,
    records: Mapping[Lane, Record],
    until: float,
    week: int,
    problems: Problems,
) -> str:
    """Ask about older builds. Trouble with them does not keep the newest ones from the page.
    Returns a line for the summary."""
    print("Asking HONOR about older builds", flush=True)
    try:
        history.expect(history.gone.look_again(week), index, records)
    except GaveUp as problem:
        problems[explain(problem)].append("deleted packages")
    before, lanes = server.count, match.lanes(index, records)
    for lane, problem in history.ask(server, index, records, lanes, until).items():
        problems[explain(problem)].append(f"older builds of {lane.model} {lane.tag} {lane.variant}")
    if silent := sum(len(found.silent) for found in history.lanes.values()):
        problems[NO_ANSWER].append(f"{silent} older builds")
    rest = ", the next run goes on" if history.is_behind else ""
    return f"- {server.count - before} questions about older builds{rest}"


def _publish_known(
    client: Client,
    history: History,
    index: Index,
    records: Mapping[Lane, Record],
    phones: Devices,
    last: Catalog,
    week: int,
    problems: Problems,
) -> tuple[list[str], dict[str, list[str]]]:
    """Name new phones and publish all builds that HONOR knows. Returns lines for the summary: how
    many builds there are, and which phones are new, named or missing."""
    lists_before = load_lists()
    published = join([last, lists_before])
    known = known_builds(records, history, index, last, published)
    named, stand_ins = _name_new_phones(client, known, phones, problems)
    phones.save(DEVICES)
    # A stand-in is for the page only, so that the next run looks for the proper name again
    for (model, region), (name, label) in stand_ins.items():
        phones.add(model, {region: name}, label)
    print(f"Checking the files of {sum(map(len, known.values()))} builds", flush=True)
    # The first build of every place and what is in the catalog are checked in every run
    often = {ids[0] for first, *_ in known.values() for ids in first.uploads}
    often.update(map(int, last.get("files", ())))
    packages = Packages(client, published, often=often, gone=history.gone.ids, week=week)
    if count := packages.check_published():
        problems["so many published files cannot be gone at once, so they stay"].append(str(count))
    try:
        catalog, lists = publish(known, phones, packages, _uploads(index), problems)
    finally:
        # HONOR may offer a package that is yet to come. Only one that the index has can be deleted
        history.gone.ids |= packages.lost & {upload.id for upload in index}
        history.save()
    problems[NO_ANSWER] += packages.silent

    old, new = ({tuple(build["files"]) for _, _, build in builds(each)} for each in (last, catalog))
    past, present = (by_name(each).keys() for each in (lists_before, lists))
    counts = [
        f"- {len(new)} builds in the catalog, {len(new - old)} of them new",
        f"- {len(present)} builds in all lists, {len(present - past)} of them new, "
        f"{len(past - present)} gone",
    ]
    before, shown = _phones(published), _phones(lists)
    return counts, {
        "new on the page": [name for phone, name in shown.items() if phone not in before],
        "named from firmware": named,
        "not on the page": _absent(index, records, phones, shown),
    }


def _name_new_phones(
    client: Client, known: Mapping[Place, Sequence[Known]], phones: Devices, problems: Problems
) -> tuple[list[str], dict[tuple[str, str], tuple[str, str]]]:
    """Enter phones that are not in the device list yet, under the name in their own firmware.

    Returns who has been named, and a name and label for the others: those whose own has an unknown
    word, and those that are not in the shops yet, where the name may still change.
    """
    named, stand_ins = [], {}
    firsts = {place: first for place, (first, *_) in known.items()}
    # Of the variants of a phone, one that HONOR offers comes last and decides, or else the newest
    in_order = sorted(
        firsts, key=lambda place: (firsts[place].offered, versions.numbers(firsts[place].version))
    )
    bases = {place[:2]: firsts[place].uploads[0][0] for place in in_order}
    shops_first = sorted(bases.items(), key=lambda item: versions.edition(item[0][1]) != RETAIL)
    for (model, tag), number in shops_first:
        region = home(tag)
        if phones.find(model, region) or (model, region) in stand_ins:
            continue
        try:
            base = fetch_package(client, number)
            official = read_names(client, base, {model}).get(model) if base else None
            text = official.name(region) if official else ""
            if official and (name := english(text)):
                if versions.edition(tag) == RETAIL:
                    phones.add(model, {region: name}, official.label)
                    named.append(f"{name} ({model} {tag})")
                else:
                    stand_ins[model, region] = name, official.label
            elif official and text:  # publishing reports the phones without any name
                problems[f"no English for {text}"].append(f"{model} {tag}")
                stand_ins[model, region] = stand_in(text, model), official.label
        except HOPELESS:
            raise
        except Exception as problem:
            problems[explain(problem)].append(f"{model} {tag}")
    return named, stand_ins


def _uploads(index: Index) -> Counter[Place]:
    """How often each preload variant has been uploaded."""
    return Counter(
        (version.model, version.tag, version.variant)
        for upload in index
        if isinstance(version := upload.version, Preload)
    )


def _phones(catalog: Catalog) -> dict[tuple[str, str], str]:
    """The phones on the page: model and tag -> how the summary calls them."""
    return {
        (build["model"], region["code"]): f"{name} ({build['model']} {region['code']})"
        for name, region, build in builds(catalog)
    }


def _absent(
    index: Index,
    records: Mapping[Lane, Record],
    phones: Devices,
    shown: Mapping[tuple[str, str], str],
) -> list[str]:
    """What has packages but is not on the page. Demo units and company editions are only counted,
    since the server offers nothing for many of them.

    One firmware line of a region is enough, since HONOR closes old lines when it opens new ones.
    A cust for a group of models or regions is covered by any phone on the page that it serves.
    """
    covered = {
        (model, versions.region(tag)) for model, tag in shown if versions.edition(tag) == RETAIL
    }
    lanes = [lane for lane in match.lanes(index, records) if (lane.model, lane.tag) in shown]
    parts = (upload.version for upload in index if isinstance(upload.version, (Cust, Preload)))
    made = {(part.model, part.tag): part for part in parts}
    absent, others = [], 0
    for (model, tag), part in sorted(made.items()):
        if versions.edition(tag) != RETAIL:
            others += (model, tag) not in shown
            continue
        served = isinstance(part, Cust) and any(match.serves(part, lane) for lane in lanes)
        if (model, versions.region(tag)) not in covered and not served:
            phone = phones.find(model, versions.region(tag))
            absent.append(f"{phone.name if phone else 'without a name'} ({model} {tag})")
    if others:
        absent.append(f"demo units and company editions ({others})")
    return absent
