"""The published files: a list of all known builds for every phone, and the catalog of the newest
releases."""

import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Container, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Any, TypeVar

from honorfw import files, versions
from honorfw.api import KeysRefused
from honorfw.cdn import RangeFile, fetch_package, file_url, is_converter, is_due, upload_day
from honorfw.devices import (
    COMPANIES,
    OTHER,
    REGIONS,
    SERIES,
    UNKNOWN_COMPANIES,
    Device,
    Devices,
    home,
    region_name,
    sort_key,
)
from honorfw.http import Client, GaveUp, Unanswered
from honorfw.index import THREADS
from honorfw.payload import Payload, android_release
from honorfw.versions import COMPANY, DEMO, RETAIL, is_test

CATALOG = "docs/data/catalog.json"
PHONES = "docs/data/phones.json"
LISTS = "docs/data/phones"

ROLES = ("base", "cust", "preload")
WHOLE = "whole"  # stands for the role of a package that holds all three
TOO_MANY = 1000  # published files that cannot be gone all at once
NO_ANSWER = "HONOR did not answer, the next run asks again"
HOPELESS = (GaveUp, KeysRefused)  # after these errors no further question can succeed

T = TypeVar("T")
Catalog = dict[str, Any]
Build = dict[str, Any]
Place = tuple[str, str, str]  # model, region tag and preload variant: all that decides what fits
Problems = defaultdict[str, list[str]]  # what is wrong -> where


class Missing(ValueError):
    """A package that cannot be offered: it is not on the CDN, or it only has the right name."""


@dataclass(frozen=True)
class Known:
    """A build that HONOR knows, by the two parts of its name. For its base, cust and preload, or
    for the one package that holds them all, it has the ids of all uploads, the best first."""

    version: str
    build: str
    uploads: Sequence[Sequence[int]]
    offered: bool = False  # whether HONOR offers it as the newest one


def load() -> Catalog:
    """The catalog as last published; empty before the first run."""
    path = Path(CATALOG)
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def load_lists() -> Catalog:
    """The lists of all phones as last published, together in one catalog."""
    paths = sorted(Path(LISTS).glob("*.json"))
    return join(json.loads(path.read_text("utf-8")) for path in paths)


def join(catalogs: Iterable[Catalog]) -> Catalog:
    """Several catalogs as one, with the phones of a series together."""
    zips, phones = {}, defaultdict(list)
    for catalog in catalogs:
        zips |= catalog.get("files", {})
        for series in catalog.get("series", []):
            phones[series["name"]] += series["models"]
    return {
        "files": zips,
        "series": [{"name": series, "models": found} for series, found in phones.items()],
    }


def builds(catalog: Catalog) -> Iterator[tuple[str, dict[str, Any], Build]]:
    """Every build with the name of its phone and its region, in the order of the page. In the
    catalog the first one of a region is the usual one."""
    for series in catalog.get("series", []):
        for phone in series["models"]:
            for region in phone["regions"]:
                for build in region["builds"]:
                    yield phone["name"], region, build


def by_name(catalog: Catalog) -> dict[tuple[str, str, str, str], list[int]]:
    """The packages of every build. Model, tag, version and build code tell it from all others."""
    return {
        (build["model"], region["code"], build["version"], build["build"]): build["files"]
        for _, region, build in builds(catalog)
    }


class Packages:
    """Files, days of upload and Android releases of packages. What is published already is taken
    from there, so that only new packages are looked up."""

    def __init__(
        self,
        client: Client,
        published: Catalog,
        often: Collection[int] = (),
        gone: Collection[int] = (),
        week: int = 0,
    ) -> None:
        """Published files are checked in every run if they are among those to check often, and
        otherwise when it is their turn in this week of the year."""
        self._client, self._gone = client, frozenset(gone)
        self._often, self._week = often, week
        self._published = {int(number): file for number, file in published.get("files", {}).items()}
        self._answers: dict[tuple[str, int], Any] = {}
        for _, _, build in builds(published):
            self._answers["release", build["files"][0]] = build["android"], build["patch"]
            if "date" in build:
                self._answers["day", max(build["files"])] = build["date"]
        self._silent: list[int] = []
        self.lost: set[int] = set()  # ids that the CDN does not have, or not yet

    @property
    def silent(self) -> list[str]:
        """The published packages that gave no answer. Those of older builds are only counted."""
        named = [f"package {number}" for number in sorted(self._silent) if number in self._often]
        others = len(self._silent) - len(named)
        return named + ([f"{others} packages of older builds"] if others else [])

    def files(self, ids: Sequence[int]) -> dict[int, list[Any]]:
        """Name, size and SHA-256 of a build's ZIPs, each asked for once per run."""
        return {number: self._file(number, role) for number, role in zip(ids, _roles(ids))}

    def release(self, base: int) -> tuple[int, str]:
        """Android version and security patch date of a base package."""
        return self._once("release", base, lambda: android_release(Payload(self._open(base))))

    def day(self, number: int) -> str:
        """The day on which a package was uploaded. If its file has not told, the file list does,
        which has come to the CDN together with it."""
        address = file_url(number, "filelist.xml")
        return self._once("day", number, lambda: upload_day(self._client.get(address)))

    def check_published(self) -> int:
        """Check the published files that have their turn, before any list is written. If too many
        seem to be gone at once, the answers must be wrong. Then these files stay, and their number
        is returned."""
        with ThreadPoolExecutor(THREADS) as pool:
            for _ in pool.map(partial(self._prepare, role=""), self._published):
                pass
        gone = self.lost & self._published.keys()
        if len(gone) <= TOO_MANY:
            return 0
        self.lost -= gone
        self._answers |= {("file", number): self._published[number] for number in gone}
        return len(gone)

    def choose(self, build: Known) -> list[int]:
        """The packages of a build: for each part the first upload that will do."""
        return [
            self._pick(uploads, role, build.offered)
            for uploads, role in zip(build.uploads, _roles(build.uploads))
        ]

    def prepare(self, pool: Executor, wanted: Iterable[Known]) -> None:
        """Look up side by side what many builds need, as far as that is clear from the start.
        Trouble with a package comes up when somebody asks for it."""
        tasks = {
            uploads[0]: role
            for build in wanted
            for uploads, role in zip(build.uploads, _roles(build.uploads))
        }
        for _ in pool.map(self._prepare, tasks.keys(), tasks.values()):
            pass

    def _prepare(self, number: int, role: str) -> None:
        try:
            self._file(number, role)
            if role in ("base", WHOLE):
                self.release(number)
        except Exception:
            pass  # it is remembered

    def _pick(self, uploads: Sequence[int], role: str, offered: bool) -> int:
        """The first upload that is there and can be read. One that does not answer may be the right
        one, so the build has to wait for it.

        Some bases only turn demo units into retail phones. They have the name of another base, so
        a name with several uploads needs a look, unless HONOR itself offers the package.
        """
        troubles = []
        for number in uploads:
            is_clear = number in self._published or offered and number == uploads[0]
            try:
                self._file(number, role)
                if role == "base" and len(uploads) > 1 and not is_clear:
                    self._refuse_converter(number)
                if role in ("base", WHOLE):
                    self.release(number)
                return number
            except Unanswered:
                raise
            except Exception as problem:
                troubles.append(problem)
        raise min(troubles, key=lambda problem: isinstance(problem, Missing))

    def _refuse_converter(self, number: int) -> None:
        if self._once("converter", number, lambda: is_converter(self._open(number))):
            raise Missing(f"package {number} is only for demo units")

    def _open(self, number: int) -> RangeFile:
        name, size, _ = self.files([number])[number]
        return RangeFile(self._client, file_url(number, name), size)

    def _file(self, number: int, role: str) -> list[Any]:
        return self._once("file", number, lambda: self._check(number, role))

    def _once(self, what: str, number: int, look_up: Callable[[], T]) -> T:
        """Look something up once per run. Trouble with it comes back whenever somebody asks."""
        if (what, number) not in self._answers:
            try:
                self._answers[what, number] = look_up()
            except Exception as problem:
                self._answers[what, number] = problem
        answer = self._answers[what, number]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _check(self, number: int, role: str) -> list[Any]:
        """A file that is there. Silence deletes no published file."""
        if number in self._gone:
            raise Missing(f"the file of package {number} is gone")
        published = self._published.get(number)
        if published and number not in self._often and not is_due(number, self._week):
            return published
        file = published or self._look_up(number, role)
        try:
            self._visit(number, file)
        except HOPELESS:
            raise
        except Unanswered:
            if published is None:
                raise
            self._silent.append(number)
        return file

    def _look_up(self, number: int, role: str) -> list[Any]:
        """What the file list of a new package says. A whole package goes by one of two roles."""
        accepted = ("base", "combine") if role == WHOLE else (role,)
        package = fetch_package(self._client, number)
        if package is None:
            self.lost.add(number)
        if package is None or not package.full or package.role not in accepted:
            trouble = Missing if package is None else ValueError
            raise trouble(f"HONOR has no full {accepted[0]} package {number}")
        file = [package.name, package.size, package.sha256]
        if not all(file):
            raise ValueError(f"the file list of package {number} is incomplete")
        return file

    def _visit(self, number: int, file: list[Any]) -> None:
        """See that a file is there in full, and since when."""
        first = self._client.get(file_url(number, file[0]), 0, 0)
        if first.status == 404:
            self.lost.add(number)
        if first.headers.get("Content-Range") != f"bytes 0-0/{file[1]}":
            raise Missing(f"the file of package {number} is gone")
        if "Last-Modified" in first.headers:
            self._answers.setdefault(("day", number), upload_day(first))


def _roles(packages: Sequence[Any]) -> Sequence[str]:
    """What the packages of a build are. A single one is the whole build."""
    return ROLES if len(packages) > 1 else (WHOLE,)


def publish(
    known: Mapping[Place, Sequence[Known]],
    phones: Devices,
    packages: Packages,
    uploads: Counter[Place],
    problems: Problems,
) -> tuple[Catalog, Catalog]:
    """Write everything that the page and the command line read. Returns the catalog and the lists
    of all phones together.

    The list of a phone is saved as soon as it is complete, so that the next run can go on from
    there if this one is cut off. The lists of phones that no longer exist are deleted at the end.
    """
    Path(LISTS).mkdir(parents=True, exist_ok=True)
    catalogs, lists = [], []
    for newest_builds, all_builds in list_phones(known, phones, packages, uploads, problems):
        [phone] = all_builds["series"][0]["models"]
        if _write(f"{LISTS}/{file_name(phone['name'])}.json", all_builds):
            count = sum(len(region["builds"]) for region in phone["regions"])
            print(f"{phone['name']}: {count} builds", flush=True)
        if newest_builds["files"]:
            catalogs.append(newest_builds)
        lists.append(all_builds)
    catalog, all_lists = join(catalogs), join(lists)
    contents = _contents(all_lists)
    _write(PHONES, contents)
    _write(CATALOG, catalog)
    owned = {phone["file"] for series in contents for phone in series["phones"]}
    for path in Path(LISTS).glob("*.json"):
        if path.stem not in owned:
            path.unlink()
    return catalog, all_lists


def list_phones(
    known: Mapping[Place, Sequence[Known]],
    phones: Devices,
    packages: Packages,
    uploads: Counter[Place],
    problems: Problems,
) -> Iterator[tuple[Catalog, Catalog]]:
    """One phone after the other: what the catalog has of it, and the list of all its builds.

    The catalog has the first build of a place, for everybody who asks for no version. Nobody gets a
    test build that way, so a place that only has test builds stays out. So does one that would be
    in the way of another.

    A build that cannot be shown in full is left out. That is reported for what HONOR offers now.
    Trouble with older ones is only counted, and a deleted package is no trouble there. A phone,
    region or company without a name is reported too, but it is shown.
    """
    offered = {place for place, (first, *_) in known.items() if first.offered}
    found_phones = _by_phone(known, phones, problems)
    in_the_way = _in_the_way(chain.from_iterable(places for _, _, places in found_phones), offered)
    left_out: Problems = defaultdict(list)
    with ThreadPoolExecutor(THREADS) as pool:
        for series, name, places in found_phones:
            packages.prepare(pool, chain.from_iterable(known[place] for place, _ in places))
            newest_builds, all_builds = defaultdict(list), defaultdict(list)
            for place, label in places:
                found = _complete(place, known[place], packages, problems, left_out)
                if found := [build | {"label": label} for build in found]:
                    all_builds[place[1]] += found
                    if place not in in_the_way and not is_test(found[0]["version"]):
                        first = {key: value for key, value in found[0].items() if key != "date"}
                        newest_builds[place[1]].append(first)
            if all_builds:
                make = partial(_catalog_of, series, name, packages, uploads)
                yield make(newest_builds, offered), make(all_builds)
    for reason, found in left_out.items():
        problems[reason].append(f"{len(found)} older builds left out, such as {found[0]}")


def _by_phone(
    known: Mapping[Place, Sequence[Known]], phones: Devices, problems: Problems
) -> list[tuple[str, str, list[tuple[Place, str]]]]:
    """Series, name and places of all phones, in the order of the page. Each place comes with the
    model number that is printed on the phone there."""
    tree: dict[str, dict[str, list[tuple[Place, str]]]] = defaultdict(lambda: defaultdict(list))
    for place, (first, *_) in known.items():
        model, tag, _ = place
        phone = _phone(model, home(tag), phones, problems)
        if region_name(tag, model) is None:
            problems["region without a name"].append(tag)
        if versions.edition(tag) == COMPANY and tag not in UNKNOWN_COMPANIES.union(COMPANIES):
            ids = [uploads[0] for uploads in first.uploads]
            cust = ids[1] if len(ids) > 1 else ids[0]
            problems["company without a name"].append(f"{tag} ({model}, package {cust})")
        tree[phone.series][phone.name].append((place, phone.label))
    found = [
        (series, name, tree[series][name])
        for series in SERIES
        for name in sorted(tree[series], key=partial(sort_key, series))
    ]
    owners = defaultdict(list)
    for _, name, _ in found:
        owners[file_name(name)].append(name)
    if twins := [", ".join(names) for names in owners.values() if len(names) > 1]:
        raise ValueError(f"phones with the same file name: {'; '.join(twins)}")
    return found


def _in_the_way(places: Iterable[tuple[Place, str]], offered: Container[Place]) -> set[Place]:
    """The places that would be in the way in the catalog. There a phone is found by its firmware
    model or its printed number and the bare region. So the older firmware line of a phone, such as
    C00 next to CHNC00, would be taken for the one that HONOR offers."""
    owners: defaultdict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    addresses = {}
    for (model, tag, variant), number in places:
        region = tag if versions.edition(tag) == COMPANY else versions.region(tag)
        addresses[model, tag, variant] = (model, region), (number, region)
        if (model, tag, variant) in offered:
            for address in addresses[model, tag, variant]:
                owners[address].add((model, tag))
    found = set()
    for place, both in addresses.items():
        rivals = set().union(*(owners[address] for address in both))
        if rivals and place[:2] not in rivals:
            found.add(place)
    return found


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


def file_name(phone: str) -> str:
    """What the list of a phone is called: "Magic3 Pro+" -> "magic3-pro-plus"."""
    return re.sub(r"[^a-z0-9]+", "-", phone.lower().replace("+", "-plus")).strip("-")


def _complete(
    place: Place,
    known: Sequence[Known],
    packages: Packages,
    problems: Problems,
    left_out: Problems,
) -> list[Build]:
    """The builds of a place that can be shown in full. An older preload can have the same last
    number, so that two builds go by the same name. Then the one with the newer parts counts."""
    where, found = " ".join(place), {}
    for build in known:
        name = build.version, build.build
        if name in found:
            continue
        try:
            found[name] = describe(place, build, packages)
        except HOPELESS:
            raise
        except Exception as problem:
            if build.offered:
                problems[explain(problem)].append(where)
            elif not isinstance(problem, Missing):
                reason = re.sub(r" \d+", "", explain(problem))
                left_out[reason].append(f"{where} {build.version}")
    if known[0].offered and not found:
        problems["left off the page"].append(where)
    return list(found.values())


def describe(place: Place, build: Known, packages: Packages) -> Build:
    """The entry of a build. Raises an error if any part of it is missing.

    A new phone comes with a preload that HONOR has not released. Its build has two files.
    """
    ids = packages.choose(build)
    android, patch = packages.release(ids[0])
    return {
        "model": place[0],
        "variant": place[2],
        "version": build.version,
        "build": build.build,
        "android": android,
        "patch": patch,
        "date": packages.day(max(ids)),
        "files": ids,
    }


def _catalog_of(
    series: str,
    name: str,
    packages: Packages,
    uploads: Counter[Place],
    regions: dict[str, list[Build]],
    leading: Container[Place] = (),
) -> Catalog:
    """Builds of one phone in the structure of the catalog."""
    zips = {}
    for found in regions.values():
        for build in found:
            zips |= packages.files(build["files"])
    phone = {"name": name, "regions": _regions(regions, uploads, leading)}
    return {
        "files": {str(number): zips[number] for number in sorted(zips)},
        "series": [{"name": series, "models": [phone]}],
    }


def _contents(lists: Catalog) -> list[dict[str, Any]]:
    """All phones with the names of their lists and their model numbers, the printed ones too."""
    contents = []
    for series in lists["series"]:
        phones = []
        for phone in series["models"]:
            found = [build for region in phone["regions"] for build in region["builds"]]
            numbers = {build[key] for build in found for key in ("model", "label")}
            entry = {"name": phone["name"], "file": file_name(phone["name"])}
            phones.append(entry | {"numbers": sorted(numbers)})
        contents.append({"name": series["name"], "phones": phones})
    return contents


def _write(path: str, content: Any) -> bool:
    """Save a published file and tell whether that was necessary."""
    text = json.dumps(content, ensure_ascii=False, separators=(",", ":")) + "\n"
    if Path(path).exists() and Path(path).read_text("utf-8") == text:
        return False
    files.write(path, text)
    return True


def _regions(
    regions: dict[str, list[Build]], uploads: Counter[Place], leading: Container[Place]
) -> list[dict[str, Any]]:
    """The tags of a phone in the order of their regions, and of one region the newest first. Demo
    units and company editions follow by their code."""
    entries = []
    for tag in sorted(regions):
        found = _in_order(tag, regions[tag], uploads, leading)
        name = region_name(tag, found[0]["model"]) or "Other region"
        entries.append({"code": tag, "name": name, "builds": found})
    entries.sort(key=lambda entry: versions.numbers(entry["builds"][0]["version"]), reverse=True)
    return sorted(entries, key=lambda entry: _position(entry["code"]))


def _position(tag: str) -> tuple[int, int, str]:
    """Where a tag stands in the list of a phone."""
    edition, region = versions.edition(tag), versions.region(tag)
    if edition != RETAIL:
        return (RETAIL, DEMO, COMPANY).index(edition), 0, tag
    return 0, list(REGIONS).index(region) if region in REGIONS else len(REGIONS), ""


def _in_order(
    tag: str, builds: list[Build], uploads: Counter[Place], leading: Container[Place]
) -> list[Build]:
    """The leading places first. Then the newest version counts, the newest upload, the variant that
    was uploaded most often, and the lowest number."""

    def rarity(build: Build) -> tuple[int, tuple[int, ...], str]:
        times = uploads[build["model"], tag, build["variant"]]
        return -times, versions.numbers(build["variant"]), build["model"]

    def age(build: Build) -> tuple[bool, tuple[int, ...], str]:
        leads = (build["model"], tag, build["variant"]) in leading
        return leads, versions.numbers(build["version"]), build.get("date", "")

    return sorted(sorted(builds, key=rarity), key=age, reverse=True)


def explain(problem: Exception) -> str:
    """What the summary says about a problem."""
    if isinstance(problem, Unanswered):
        return NO_ANSWER
    return str(problem) if isinstance(problem, (ValueError, KeysRefused)) else repr(problem)
