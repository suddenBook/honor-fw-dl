"""Firmware packages on the public CDN: what an id holds, and its ZIP read in place."""

import errno
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import deque
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import BinaryIO

from honorfw.http import Client, Reply, Unanswered
from honorfw.payload import CHUNK, Payload

BASE_URL = "https://update.hihonorcdn.com/TDS/data/bl/files/"
WINDOW = 66 * 1024  # covers the 64 KB that zipfile searches when an archive ends in a comment
_WHOLE = "cota_version_in_hota.tag"  # a file that only the ZIP of a whole package has
_CONVERTER = "demochange.tag"  # one that only bases for turning demo units into retail phones have
_PART = re.compile(rb"ro\.comp\.hl\.product_(?:cust|preload)_version=(.+)")


@dataclass(frozen=True)
class Package:
    """One package id. Name, size and SHA-256 describe its ZIP and are empty when it has none."""

    id: int
    role: str
    full: bool
    name: str
    size: int
    sha256: str


def file_url(package_id: int, name: str) -> str:
    return f"{BASE_URL}v{package_id}/f1/full/{name}"


def fetch_package(client: Client, package_id: int) -> Package | None:
    """Look an id up. None means that the CDN says it does not exist."""
    url = file_url(package_id, "filelist.xml")
    reply = client.get(url)
    if reply.status == 404:
        return None
    try:
        listing = ET.fromstring(reply.body)
        zips = (file for file in listing.iter("file") if _text(file, "spath").endswith(".zip"))
        archive = next(zips, ET.Element("file"))
        size = int(_text(archive, "size") or 0)
    except (ET.ParseError, ValueError) as error:
        raise Unanswered(f"{url}: not a file list, {error}") from error
    return Package(
        id=package_id,
        role=_text(listing, "packageSolution"),
        full=_text(listing, "packageType") == "full",
        name=_text(archive, "spath"),
        size=size,
        sha256=_text(archive, "sha256").lower(),
    )


def _text(element: ET.Element, tag: str) -> str:
    return (element.findtext(tag) or "").strip()


def is_due(package_id: int, week: int) -> bool:
    """Whether it is the turn of a known package to be looked up again in this week of the year. It
    has one about every fourth week."""
    return package_id % 4 == week % 4


def upload_day(reply: Reply) -> str:
    """The day on which the file in a reply came to the CDN, such as "2026-11-27"."""
    return parsedate_to_datetime(reply.headers["Last-Modified"]).date().isoformat()


class RangeFile(io.RawIOBase):
    """A remote file that can be read and searched like a local one.

    Every miss fetches at least one window, and near the end the last window, so a ZIP's
    directory and its small neighbours arrive in one request.
    """

    def __init__(self, client: Client, url: str, size: int) -> None:
        self._client = client
        self._url = url
        self._size = size
        self._position = 0
        self._windows: deque[tuple[int, bytes]] = deque(maxlen=4)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        start = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}[whence]
        if start + offset < 0:
            raise OSError(errno.EINVAL, "seek before the start of the file")
        self._position = start + offset
        return self._position

    def readinto(self, buffer: bytearray | memoryview) -> int:
        """Fill the whole buffer unless the file ends first, as zipfile expects of any file."""
        wanted = max(0, min(len(buffer), self._size - self._position))
        filled = 0
        while filled < wanted:
            start, data = self._window(self._position, wanted - filled)
            skipped = self._position - start
            piece = data[skipped : skipped + wanted - filled]
            buffer[filled : filled + len(piece)] = piece
            filled += len(piece)
            self._position += len(piece)
        return filled

    def _window(self, position: int, length: int) -> tuple[int, bytes]:
        for start, data in self._windows:
            if start <= position < start + len(data):
                return start, data
        start = min(position, max(0, self._size - WINDOW))
        end = min(self._size, max(position + length, start + WINDOW))
        reply = self._client.get(self._url, start, end - 1)
        if reply.status == 404:
            raise FileNotFoundError(errno.ENOENT, "not on the server", self._url)
        if len(reply.body) != end - start:
            raise Unanswered(f"{self._url}: asked for {end - start} bytes, got {len(reply.body)}")
        self._windows.append((start, reply.body))
        return start, reply.body


def open_package(client: Client, package: Package) -> RangeFile:
    """The package's ZIP as a file; only the parts that are read get downloaded."""
    return RangeFile(client, file_url(package.id, package.name), package.size)


def is_converter(firmware: BinaryIO) -> bool:
    """Whether the ZIP of a base only turns demo units into retail phones. It goes by the name of
    the base that it is made from."""
    with zipfile.ZipFile(firmware) as archive:
        return _CONVERTER in archive.namelist()


def read_version(client: Client, package: Package) -> str:
    """The first line of VERSION.mbn, such as "MTN-LGRP7-CHN 10.0.0.175".

    It is "" for a package without that file and for one whose ZIP is missing. In a whole package
    the file names only the base, so cust and preload are added as their images name them. The
    names in SOFTWARE_VER.mbn are not always the right ones.
    """
    file = open_package(client, package)
    try:
        with zipfile.ZipFile(file) as archive:
            text = archive.read("VERSION.mbn").decode("utf-8", "replace")
            is_whole = package.role in ("base", "combine") and _WHOLE in archive.namelist()
    except (KeyError, zipfile.BadZipFile):  # zipfile reports a missing file as a bad one
        return ""
    version = text.partition("\n")[0].strip()
    if not is_whole:
        return version
    payload = Payload(file)
    cust, preload = _part(payload, "version"), _part(payload, "preload")
    if not cust:
        raise ValueError("a whole package does not name its cust")
    return f"{version} + {cust}" + (f" + {preload}" if preload else "")


def _part(payload: Payload, image: str) -> str:
    """The version of a cust or preload, from the properties at the start of its image. The image
    of a cust is called "version"."""
    found = _PART.search(payload.reader(image)(0, CHUNK))
    return found[1].decode() if found else ""
