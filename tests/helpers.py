"""What the tests of several modules share: builds, packages and servers that are made up.

Firmware to read is made up in test_payload.py and test_cdn.py, and an index in test_match.py.
"""

import hashlib
import io
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, timedelta

from honorfw import catalog, stock
from honorfw.api import State
from honorfw.catalog import ROLES, Catalog, Known, Place
from honorfw.cdn import file_url
from honorfw.devices import Devices
from honorfw.http import Reply, Unanswered
from honorfw.match import Record

DEVICES = [
    {"name": "Magic7 Pro", "series": "Magic", "models": {"PTP-N49": "PTP-N49"}},
    {"name": "Magic8", "series": "Magic", "models": {"BKQ-N49": "BKQ-NX9"}},
    {"name": "X9d", "series": "X", "models": {"MTN-N21": "MTN-NX1"}},
    {"name": "X70", "series": "X", "models": {"MTN-AN80": "MTN-AN80"}},
    {"name": "X80i", "series": "X", "models": {"XEI-AN00": "XEI-AN00"}},
    {"name": "X70 Pro Max", "series": "X", "models": {"MTN-AN90": "MTN-AN90"}},
]
SHA256 = "ab" * 32
UPLOADED = "Fri, 27 Nov 2026 08:02:51 GMT"  # when all files of the fake servers were uploaded


def record(build: str, first_id: int = 100) -> Record:
    """A confirmed build such as "PTP-N49 11.0.0.129(C431E5R2P1)". Its state only has the right
    model and variant."""
    model, _, rest = build.partition(" ")
    variant = rest.rpartition("R")[2].partition("P")[0]
    parts = "XYZ-LGRP2-OVS 11.0.0.1", f"{model}-CUST 11.0.0.1(C431)"
    state = State(*parts, f"{model}-PRELOAD 11.0.0.1(C431R{variant})")
    return Record(build, (first_id, first_id + 1, first_id + 2), state)


def offers(records: dict[Place, Record]) -> dict[Place, list[Known]]:
    """The builds of places where nothing is known but what HONOR offers."""
    return {place: [stock.offered(each)] for place, each in records.items()}


def day(number: int) -> str:
    """When the fake packages were uploaded: every day one, in the order of their ids."""
    return (date(2026, 1, 1) + timedelta(days=number)).isoformat()


class FakePackages:
    """Every package is there, except the dead ones."""

    silent, lost = ["package 7"], frozenset({100, 7})  # what a whole run has to report

    def __init__(self, dead: dict[int, Exception] | None = None) -> None:
        self.dead = dead or {}

    def check_published(self) -> int:
        return 0

    def prepare(self, pool: object, wanted: Iterable[Known]) -> None:
        self.prepared = list(wanted)

    def choose(self, build: Known) -> list[int]:
        ids = [uploads[0] for uploads in build.uploads]
        self.files(ids)
        return ids

    def day(self, number: int) -> str:
        return day(number)

    def files(self, ids: tuple[int, ...]) -> dict[int, list]:
        for number in ids:
            if number in self.dead:
                raise self.dead[number]
        named = zip(ids, ROLES)
        return {number: [f"{role}.zip", number * 10, SHA256] for number, role in named}

    def release(self, base: int) -> tuple[int, str]:
        return 17, "2026-11-01"


def make_lists(
    known: Mapping[Place, Sequence[Known]],
    packages: catalog.Packages | FakePackages | None = None,
    uploads: Mapping[Place, int] | None = None,
    devices: list[dict] = DEVICES,
) -> tuple[Catalog, Catalog, dict[str, list[str]]]:
    """The catalog, the lists of all phones together, and what is reported about them."""
    problems, packages = defaultdict(list), packages or FakePackages()
    phones = catalog.list_phones(known, Devices(devices), packages, Counter(uploads), problems)
    catalogs, lists = [], []
    for newest_builds, all_builds in phones:
        catalogs.append(newest_builds)
        lists.append(all_builds)
    return catalog.join(catalogs), catalog.join(lists), dict(problems)


class FakeServer:
    """Stands in for the client. Files are at their address, everything else is a 404."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def get(self, url: str, first: int | None = None, last: int | None = None) -> Reply:
        if url not in self.files:
            return Reply(404, {}, b"")
        content = self.files[url]
        if first is None:
            return Reply(200, {"Last-Modified": UPLOADED}, content)
        size = f"bytes {first}-{last}/{len(content)}"
        headers = {"Content-Range": size, "Last-Modified": UPLOADED}
        return Reply(206, headers, content[first : last + 1])

    def add_package(self, number: int, role: str, content: bytes, seller: str = "") -> list:
        """Put a full package on the server, and return what a catalog says about its file."""
        name, sha256 = f"update_full_{role}{seller}.zip", hashlib.sha256(content).hexdigest()
        listing = (
            f"<root><packageType>full</packageType><packageSolution>{role}</packageSolution>"
            f"<files><file><spath>{name}</spath><size>{len(content)}</size>"
            f"<sha256>{sha256}</sha256></file></files></root>"
        )
        self.files[file_url(number, "filelist.xml")] = listing.encode()
        self.files[file_url(number, name)] = content
        return [name, len(content), sha256]


class CountingServer(FakeServer):
    """Notes every request as the id and the range that was asked for, and may stay silent."""

    silent, trouble = frozenset(), Unanswered("timeout")

    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.asked: list[tuple[int, int | None, int | None]] = []

    def get(self, url: str, first: int | None = None, last: int | None = None) -> Reply:
        number = int(url.split("/v")[-1].split("/")[0])
        self.asked.append((number, first, last))
        if number in self.silent:
            raise self.trouble
        return super().get(url, first, last)


def with_entry(firmware: bytes, name: str, text: str) -> bytes:
    """The ZIP with one more entry."""
    output = io.BytesIO(firmware)
    with zipfile.ZipFile(output, "a") as archive:
        archive.writestr(name, text)
    return output.getvalue()
