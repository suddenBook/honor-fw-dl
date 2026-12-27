"""The published catalog: the newest confirmed build of every phone, for the page and the CLI."""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from typing import Any

from honorfw import files, match, versions
from honorfw.api import KeysRefused, UpdateServer
from honorfw.cdn import RangeFile, fetch_package, file_url
from honorfw.devices import (
    COMPANIES,
    OTHER,
    REGIONS,
    SERIES,
    UNKNOWN_COMPANIES,
    Device,
    Devices,
    english,
    home,
    read_names,
    region_name,
    sort_key,
    stand_in,
)
from honorfw.http import Client, GaveUp, Unanswered
from honorfw.index import Cursor, Index, scan
from honorfw.match import Lane, Record
from honorfw.payload import Payload, android_release
from honorfw.versions import COMPANY, DEMO, RETAIL, Base, Cust, Preload

PACKAGES = "data/packages.tsv"
SCAN = "data/scan.json"
LANES = "data/lanes.json"
DEVICES = "data/devices.json"
CATALOG = "docs/data/catalog.json"

ROLES = ("base", "cust", "preload")
NO_ANSWER = "HONOR did not answer, the next run asks again"
HOPELESS = (GaveUp, KeysRefused)  # after these errors no further question can succeed

Catalog = dict[str, Any]
Build = dict[str, Any]
Place = tuple[str, str, str]  # model, region tag and preload variant: all that decides what fits
Problems = defaultdict[str, list[str]]  # what is wrong -> where


def update(client: Client, server: UpdateServer, last: Catalog) -> str:
    """The weekly check: find new packages, ask for newer builds, name new phones and publish.

    When the connection is lost or the keys are refused, the run ends there: what it has found is
    saved, and the catalog stays as it was. Only a run that gets to the end counts as the check of
    the week. Returns a summary.
    """
    today = datetime.now(UTC).date().isoformat()
    problems: Problems = defaultdict(list)
    index, cursor, records = Index.load(PACKAGES), Cursor.load(SCAN), match.load(LANES)
    phones, known = Devices.load(DEVICES), len(index)
    print(f"Looking for new packages from id {cursor.next}", flush=True)
    try:
        for number, problem in scan(client, index, cursor).items():
            problems[_reason(problem)].append(f"package {number}")
    finally:
        index.save(PACKAGES)
        cursor.save(SCAN)
    try:
        _refresh(server, index, records, problems)
    finally:
        match.save(LANES, records)
    confirmed = {place: record for place, (_, record) in newest(records).items()}
    named, stand_ins = _name_new_phones(client, confirmed, phones, problems)
    phones.save(DEVICES)
    # A stand-in is for the page only, so that the next run looks for the proper name again
    for (model, region), (name, label) in stand_ins.items():
        phones.add(model, {region: name}, label)
    print(f"Checking the files of {len(confirmed)} builds", flush=True)
    packages = Packages(client, last)
    catalog = publish(confirmed, phones, packages, _uploads(index), last, problems)
    problems[NO_ANSWER] += packages.silent
    if catalog != last:
        text = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
        files.write(CATALOG, text + "\n")
    cursor.checked = today
    cursor.save(SCAN)

    old, new = ({tuple(build["files"]) for _, _, build in builds(each)} for each in (last, catalog))
    before, shown = _phones(last), _phones(catalog)
    lists = {
        "new on the page": [name for phone, name in shown.items() if phone not in before],
        "named from firmware": named,
        "not on the page": _absent(index, records, phones, shown),
    }
    return "\n".join(
        [
            f"- {len(index) - known} new packages, up to id {cursor.next - 1}",
            f"- {len(new)} builds published, {len(new - old)} of them new",
            *(
                f"- {title}: {', '.join(dict.fromkeys(entries))}"
                for title, entries in (lists | problems).items()
                if entries
            ),
        ]
    )


def load() -> Catalog:
    """The catalog as last published; empty before the first run."""
    path = Path(CATALOG)
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def builds(catalog: Catalog) -> Iterator[tuple[str, dict[str, Any], Build]]:
    """Every build with the name of its phone and its region, the default of a region first."""
    for series in catalog.get("series", []):
        for phone in series["models"]:
            for region in phone["regions"]:
                for build in region["builds"]:
                    yield phone["name"], region, build


def newest(records: Mapping[Lane, Record]) -> dict[Place, tuple[Lane, Record]]:
    """The newest confirmed build for each place, and the lane that led to it.

    Two lanes can lead to the same place, since an update may change the preload variant.
    """

    def age(entry: tuple[Lane, Record]) -> tuple[list[int], tuple[int, ...]]:
        version = entry[1].build.partition(" ")[2].partition("C")[0]
        return _numbers(version), tuple(number or 0 for number in entry[1].ids or ())

    found = {}
    for lane, record in sorted(records.items(), key=age):
        if record.ids and record.state:
            preload = versions.parse(record.state.preload)
            variant = preload.variant if isinstance(preload, Preload) else lane.variant
            found[lane.model, lane.tag, variant] = lane, record
    return found


def _refresh(
    server: UpdateServer, index: Index, records: dict[Lane, Record], problems: Problems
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
            problems[_reason(problem)].append(model)
            continue
        answered += len(wanted) - len(silent)
        for lane, reason in silent.items():
            problems[f"{NO_ANSWER} ({reason})"].append(f"{lane.model} {lane.tag} {lane.variant}")
    if answered < len(lanes) / 2:
        raise Unanswered("; ".join(filter(problems.get, problems)))


def _name_new_phones(
    client: Client, confirmed: Mapping[Place, Record], phones: Devices, problems: Problems
) -> tuple[list[str], dict[tuple[str, str], tuple[str, str]]]:
    """Enter phones that are not in the device list yet, under the name in their own firmware.

    Returns who has been named, and a name and label for the others: those whose own has an unknown
    word, and those that are not in the shops yet, where the name may still change.
    """
    named, stand_ins = [], {}
    bases = {place[:2]: record.ids[0] for place, record in confirmed.items() if record.ids}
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
            problems[_reason(problem)].append(f"{model} {tag}")
    return named, stand_ins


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
    parts = (upload.version for upload in index if not isinstance(upload.version, Base))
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


def _uploads(index: Index) -> Counter[Place]:
    """How often each preload variant has been uploaded."""
    return Counter(
        (version.model, version.tag, version.variant)
        for upload in index
        if isinstance(version := upload.version, Preload)
    )


class Packages:
    """Files and Android releases of packages, from the last catalog where it has them."""

    def __init__(self, client: Client, last: Catalog) -> None:
        self._client = client
        self._known = {int(number): file for number, file in last.get("files", {}).items()}
        self._releases = {
            build["files"][0]: (build["android"], build["patch"]) for _, _, build in builds(last)
        }
        self._checked: dict[int, list[Any] | None] = {}
        self.silent: list[str] = []

    def files(self, ids: Sequence[int]) -> dict[int, list[Any]]:
        """Name, size and SHA-256 of a build's ZIPs, each asked for once per run."""
        for number, role in zip(ids, ROLES):
            if number not in self._checked:
                self._checked[number] = self._check(number, role)
            if self._checked[number] is None:
                raise ValueError(f"the file of package {number} is gone")
        return {number: self._checked[number] for number in ids}

    def release(self, base: int) -> tuple[int, str]:
        """Android version and security patch date of a base package."""
        if base not in self._releases:
            name, size, _ = self.files([base])[base]
            firmware = RangeFile(self._client, file_url(base, name), size)
            self._releases[base] = android_release(Payload(firmware))
        return self._releases[base]

    def _check(self, number: int, role: str) -> list[Any] | None:
        """A file that is there, or None if HONOR has deleted it. Silence deletes no known file."""
        file = known = self._known.get(number)
        if file is None:
            package = fetch_package(self._client, number)
            if package is None or not package.full or package.role != role:
                raise ValueError(f"HONOR has no full {role} package {number}")
            file = [package.name, package.size, package.sha256]
            if not all(file):
                raise ValueError(f"the file list of package {number} is incomplete")
        try:
            first = self._client.get(file_url(number, file[0]), 0, 0)
        except HOPELESS:
            raise
        except Unanswered:
            if known is None:
                raise
            self.silent.append(f"package {number}")
            return known
        return file if first.headers.get("Content-Range") == f"bytes 0-0/{file[1]}" else None


def publish(
    confirmed: Mapping[Place, Record],
    phones: Devices,
    packages: Packages,
    uploads: Counter[Place],
    last: Catalog,
    problems: Problems,
) -> Catalog:
    """Arrange the newest builds for the page.

    A build that cannot be shown in full is reported. The last published one stays in its place
    if that is still complete. A phone, region or company without a name is reported too, but it is
    shown.
    """
    before = {
        (build["model"], region["code"], build["variant"]): build
        for _, region, build in builds(last)
    }
    tree: dict[str, dict[str, dict[str, list[Build]]]] = defaultdict(dict)
    zips = {}
    for place, record in confirmed.items():
        model, tag, _ = place
        phone = _phone(model, home(tag), phones, problems)
        if region_name(tag, model) is None:
            problems["region without a name"].append(tag)
        if versions.edition(tag) == COMPANY and tag not in UNKNOWN_COMPANIES.union(COMPANIES):
            where = f"{tag} ({model}, package {record.ids[1]})"
            problems["company without a name"].append(where)
        try:
            build = describe(place, record, packages)
        except HOPELESS:
            raise
        except Exception as problem:
            problems[_reason(problem)].append(" ".join(place))
            build = _take_last(place, before, confirmed, packages)
            if build is None:
                problems["left off the page"].append(" ".join(place))
                continue
        zips |= packages.files(build["files"])
        found = tree[phone.series].setdefault(phone.name, {}).setdefault(tag, [])
        found.append(build | {"label": phone.label})
    return {
        "files": {str(number): file for number, file in zips.items()},
        "series": [
            {
                "name": series,
                "models": [
                    {"name": name, "regions": _regions(tree[series][name], uploads)}
                    for name in sorted(tree[series], key=lambda name: sort_key(series, name))
                ],
            }
            for series in SERIES
            if series in tree
        ],
    }


def _phone(model: str, region: str, phones: Devices, problems: Problems) -> Device:
    """The phone as the page shows it. One without a name goes by its number."""
    phone = phones.find(model, region)
    if phone is None:
        problems["phone without a name"].append(f"{model} {region}")
        return Device(model, OTHER, model)
    if phone.series not in SERIES:
        problems[f"unknown series {phone.series!r}"].append(f"{model} {region}")
        return replace(phone, series=OTHER)
    return phone


def _take_last(
    place: Place, before: dict[Place, Build], confirmed: Mapping[Place, Record], packages: Packages
) -> Build | None:
    """What was published for a place, or for a variant that has moved on to it since."""
    moved = (other for other in before if other[:2] == place[:2] and other not in confirmed)
    build = before.pop(place if place in before else next(moved, place), None)
    try:
        return build if build and packages.files(build["files"]) else None
    except ValueError:
        return None  # it has lost a file as well


def describe(place: Place, record: Record, packages: Packages) -> Build:
    """The catalog entry of a build. Raises an error if any part of it is missing.

    A new phone comes with a preload that HONOR has not released. Its build has two files.
    """
    version, build = versions.split_build(record.build)
    ids = [number for number in record.ids if number]
    packages.files(ids)
    android, patch = packages.release(ids[0])
    return {
        "model": place[0],
        "variant": place[2],
        "version": version,
        "build": build,
        "android": android,
        "patch": patch,
        "files": ids,
    }


def _regions(regions: dict[str, list[Build]], uploads: Counter[Place]) -> list[dict[str, Any]]:
    """The tags of a phone in the order of their regions, and of one region the newest first. Demo
    units and company editions follow by their code."""
    entries = []
    for tag in sorted(regions):
        found = _default_first(tag, regions[tag], uploads)
        entry = {"code": tag, "name": region_name(tag, found[0]["model"]) or "Other region"}
        if versions.edition(tag) != RETAIL:
            entry["edition"] = versions.edition(tag)
        entries.append(entry | {"builds": found})
    entries.sort(key=lambda entry: _numbers(entry["builds"][0]["version"]), reverse=True)
    return sorted(entries, key=lambda entry: _position(entry["code"]))


def _position(tag: str) -> tuple[int, int, str]:
    """Where a tag stands in the list of a phone."""
    edition, region = versions.edition(tag), versions.region(tag)
    if edition != RETAIL:
        return (RETAIL, DEMO, COMPANY).index(edition), 0, tag
    return 0, list(REGIONS).index(region) if region in REGIONS else len(REGIONS), ""


def _default_first(tag: str, builds: list[Build], uploads: Counter[Place]) -> list[Build]:
    """Newest version first, then the variant uploaded most often, then the lowest number."""

    def rarity(build: Build) -> tuple[int, list[int], str]:
        times = uploads[build["model"], tag, build["variant"]]
        return -times, _numbers(build["variant"]), build["model"]

    common_first = sorted(builds, key=rarity)
    return sorted(common_first, key=lambda build: _numbers(build["version"]), reverse=True)


def _numbers(text: str) -> list[int]:
    return [int(number) for number in re.findall(r"\d+", text)]


def _reason(problem: Exception) -> str:
    if isinstance(problem, Unanswered):
        return NO_ANSWER
    return str(problem) if isinstance(problem, ValueError) else repr(problem)
