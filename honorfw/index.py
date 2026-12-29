"""The index of all known packages, and the scan that adds what is new on the CDN."""

import json
import re
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial

from honorfw import cdn, files, versions
from honorfw.http import Client, GaveUp
from honorfw.versions import Base, Cust, Preload, Whole

FRONTIER = 2000  # this many free ids in a row mean that nothing newer has been uploaded
OVERLAP = 2000  # this many ids are looked up twice, since large packages take longer to appear
BATCH = 100
THREADS = 8
_ROLES = {"base", "cust", "preload", "combine"}  # the last one is that of some whole packages
_VENDOR_COUNTRY = re.compile(r"update_full_(?:cust|preload)_[^_]+_([^_]+)_([^_.]+)")


@dataclass(frozen=True)
class Upload:
    """A package on the CDN. Ids are given out in order, when an upload begins."""

    id: int
    version: Base | Cust | Preload | Whole
    vendor_country: str


class Index:
    """All known packages in the order of their upload."""

    def __init__(self) -> None:
        self._uploads: dict[int, Upload] = {}

    @classmethod
    def load(cls, path: str) -> "Index":
        index = cls()
        with open(path, encoding="utf-8") as lines:
            for line in lines:
                package_id, version, vendor_country = line.rstrip("\n").split("\t")
                index.add(int(package_id), version, vendor_country)
        return index

    def save(self, path: str) -> None:
        lines = (f"{it.id}\t{it.version.text}\t{it.vendor_country}\n" for it in self)
        files.write(path, "".join(lines))

    def add(self, package_id: int, version: str, vendor_country: str) -> None:
        """Record a package; a name that is not firmware is ignored."""
        if parsed := versions.parse(version):
            self._uploads[package_id] = Upload(package_id, parsed, vendor_country)

    def releases(self) -> "Index":
        """What the newest build of a phone can consist of: no test bases, no whole packages."""
        index = Index()
        for upload in self:
            part = upload.version
            if isinstance(part, (Cust, Preload)) or isinstance(part, Base) and not part.test:
                index._uploads[upload.id] = upload
        return index

    def __iter__(self) -> Iterator[Upload]:
        return (self._uploads[package_id] for package_id in sorted(self._uploads))

    def __len__(self) -> int:
        return len(self._uploads)


@dataclass
class Cursor:
    """Where the next scan starts, the ids before it that have not answered yet, the day of the last
    complete check, and whether older builds are still waiting for their question."""

    next: int
    retry: list[int]
    checked: str = ""
    behind: bool = False

    @classmethod
    def load(cls, path: str) -> "Cursor":
        with open(path, encoding="utf-8") as file:
            return cls(**json.load(file))

    def save(self, path: str) -> None:
        files.write(path, json.dumps(vars(self)) + "\n")


def vendor_country(file_name: str) -> str:
    """The part of a ZIP name that says who sells the phone where, such as "def/eea". It is empty
    for bases, for whole packages and for custs that serve several regions."""
    match = _VENDOR_COUNTRY.match(file_name)
    return "/".join(match.groups()) if match else ""


def scan(client: Client, index: Index, cursor: Cursor) -> dict[int, Exception]:
    """Add everything uploaded since the last scan, and return the ids that failed and why.

    Only a definite "not found" makes an id free, and only for the moment: the base of a release
    has the lowest id but arrives last. So a scan starts a little before the end of the last one,
    and tries again what failed before. Index and cursor agree after every batch; a scan that is
    interrupted, or raises GaveUp because the connection is lost, can be saved and continued.
    """
    visit = partial(_visit, client, index)
    position = cursor.next - OVERLAP
    early = [package_id for package_id in cursor.retry if package_id < position]
    with ThreadPoolExecutor(THREADS) as pool:
        failed = _failures(early, pool.map(visit, early))
        while position < cursor.next + FRONTIER:
            batch = range(position, position + BATCH)
            answers = list(pool.map(visit, batch))
            failed |= _failures(batch, answers)
            used = [package_id for package_id, answer in zip(batch, answers) if answer is True]
            cursor.next = max([cursor.next, *(package_id + 1 for package_id in used)])
            cursor.retry = [package_id for package_id in failed if package_id < cursor.next]
            if lost := next((a for a in answers if isinstance(a, GaveUp)), None):
                raise lost
            position += BATCH
    return failed


def _failures(ids: Iterable[int], answers: Iterable[bool | Exception]) -> dict[int, Exception]:
    return {i: answer for i, answer in zip(ids, answers) if isinstance(answer, Exception)}


def _visit(client: Client, index: Index, package_id: int) -> bool | Exception:
    """Look an id up, index its package if that is a full base, cust or preload or a whole one, and
    tell whether the id is in use. Whatever goes wrong with one package is returned instead of
    raised, so that it does not keep the scan from the packages behind it."""
    try:
        package = cdn.fetch_package(client, package_id)
        if package and package.full and package.role in _ROLES:
            version = cdn.read_version(client, package)
            index.add(package_id, version, vendor_country(package.name))
        return package is not None
    except Exception as problem:
        return problem
