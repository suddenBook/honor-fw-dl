"""The honorfw command line."""

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import zipfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import astuple, replace
from pathlib import Path
from typing import Any

from honorfw import catalog, cdn, match, pki, stock, update, versions
from honorfw.api import KeysRefused, State, UpdateServer
from honorfw.catalog import Build, Catalog
from honorfw.history import Gone, History
from honorfw.http import Client, GaveUp, Unanswered
from honorfw.index import Index
from honorfw.match import Lane, Record
from honorfw.payload import Payload, android_release
from honorfw.versions import COMPANY, Preload

PAGE = "https://suddenbook.github.io/honor-fw-dl/"
REPOSITORY = "https://github.com/suddenBook/honor-fw-dl"
KEYS = "HONOR_DEVICE_CERTIFICATE, HONOR_KEY_ATTESTATION and HONOR_DEVICE_ID"
CHUNK = 16 * 1024 * 1024
FULL = "full firmware"
Entry = tuple[str, dict[str, Any], Build]  # phone, region and build, as in catalog.builds()


class Failure(Exception):
    """A problem the user should read as one plain message."""


def main(arguments: list[str] | None = None) -> int:
    options = _parser().parse_args(arguments)
    try:
        options.run(options)
    except KeysRefused:
        return _complain(f"HONOR refuses these keys. Renew {KEYS}, or the files in ./pki", 1)
    except Unanswered as problem:
        return _complain(f"no answer, try again later ({problem})", 3)
    except (Failure, OSError) as problem:
        return _complain(problem, 1)
    except KeyboardInterrupt:
        return _complain("stopped", 130)
    return 0


def _complain(problem: object, code: int) -> int:
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") else "honorfw: "
    print(f"{prefix}{problem}", file=sys.stderr)
    return code


def _note(text: str) -> None:
    print(f"Note: {text}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="honorfw",
        description="Find, download and unpack official HONOR phone firmware.",
        epilog="Exit codes: 0 done, 1 failed, 2 wrong usage, 3 no answer, so try again later.",
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    listing = commands.add_parser("versions", help="list all versions for a phone")
    _add_phone(listing)
    listing.set_defaults(run=_versions)

    download = commands.add_parser("download", help="download a build and check it")
    _add_phone(download)
    download.add_argument(
        "--version",
        metavar="V",
        help="such as 10.0.0.166 or 11.0.0.125SP2, if not the newest release",
    )
    _add_variant(download)
    download.add_argument("-o", "--output", metavar="DIR", default=".", help="where to save it")
    download.set_defaults(run=_download)

    check = commands.add_parser("check", help="ask HONOR for the newest build; needs ./pki")
    _add_phone(check, model_count="?")
    _add_variant(check)
    check.add_argument("--adb", action="store_true", help="ask for the connected phone")
    check.set_defaults(run=_check, usage=check.error)

    inspect = commands.add_parser("inspect", help="show what a package holds")
    inspect.add_argument("source", metavar="SOURCE", help="a ZIP file or a package id")
    inspect.set_defaults(run=_inspect)

    extract = commands.add_parser("extract", help="unpack partition images from a package")
    extract.add_argument("source", metavar="SOURCE", help="a ZIP file or a package id")
    extract.add_argument("--parts", metavar="A,B", help="only these partitions")
    extract.add_argument("-o", "--output", metavar="DIR", default="extracted")
    extract.set_defaults(run=_extract)

    keys = commands.add_parser("extract-pki", help="save the keys of a phone to ./pki")
    source = keys.add_mutually_exclusive_group(required=True)
    source.add_argument("image", metavar="oeminfo.img", nargs="?", help="a dump of that partition")
    source.add_argument("--adb", action="store_true", help="read the connected, rooted phone")
    keys.set_defaults(run=_extract_pki)

    weekly = commands.add_parser("update", help="refresh the catalog, for maintainers")
    weekly.add_argument(
        "--minutes",
        metavar="N",
        type=float,
        default=math.inf,
        help="ask HONOR about older builds only until the run is N minutes old",
    )
    weekly.add_argument(
        "--older", action="store_true", help="only go on with the older builds, for a long search"
    )
    weekly.set_defaults(run=_update)
    return parser


def _add_phone(command: argparse.ArgumentParser, model_count: str | None = None) -> None:
    command.add_argument("model", metavar="MODEL", nargs=model_count, help="such as PTP-N49")
    command.add_argument(
        "region", metavar="REGION", nargs="?", default="", help="such as C431 or CHNC00, or a list"
    )


def _add_variant(command: argparse.ArgumentParser) -> None:
    command.add_argument("--variant", metavar="R103", help="preload variant, if not the usual one")


def _versions(options: argparse.Namespace) -> None:
    entries = _find(_lists(Client(), options.model), options.model, options.region)
    phone, region, _ = entries[0]
    print(f"HONOR {phone} ({region['name']})")
    widths = [max(len(build[key]) for _, _, build in entries) for key in ("version", "build")]
    for _, _, build in entries:
        name = f"{build['version']:<{widths[0]}}  {build['build']:<{widths[1]}}"
        print(f"{name}  {build['date']}  {_release(build)}")


def _published(client: Client, name: str) -> Any:
    """What a file of the page says."""
    address = f"{PAGE}data/{name}.json"
    reply = client.get(address)
    if reply.status != 200:
        raise Failure(f"the list of firmware is missing from {address}")
    with _explained(address):
        return json.loads(reply.body)


def _lists(client: Client, model: str) -> Catalog:
    """All builds of the phones that a model number belongs to. It can be printed on several."""
    files = [
        phone["file"]
        for series in _published(client, "phones")
        for phone in series["phones"]
        if model.upper() in phone["numbers"]
    ]
    return catalog.join(_published(client, f"phones/{file}") for file in files)


def _download(options: argparse.Namespace) -> None:
    client, version = Client(), options.version
    published = _lists(client, options.model) if version else _published(client, "catalog")
    phone, region, build = choose(
        published, options.model, options.region, options.variant, version
    )
    print(f"HONOR {phone} ({region['name']})")
    _show(build)
    name = re.sub(r"[^\w.-]+", "_", f"{build['model']}_{build['version']}_{build['build']}")
    folder = Path(options.output, name)
    folder.mkdir(parents=True, exist_ok=True)
    for number in build["files"]:
        file, size, sha256 = published["files"][str(number)]
        fetch(client, cdn.file_url(number, file), folder / Path(file).name, size, sha256)
    print(f"Saved to {folder}")


def choose(
    published: Catalog, model: str, region: str, variant: str | None, version: str | None = None
) -> Entry:
    """The build for a phone: the first one, or the first with the given version and variant.

    Now and then a version has several builds of a variant. As on the page, all its builds go by
    their whole code then.
    """
    entries, key = _find(published, model, region), "variant"
    if version:
        entries = _of_version(version, entries)
        if len({build["variant"] for _, _, build in entries}) < len(entries):
            key = "build"
    variants: dict[str, Entry] = {}
    for entry in entries:
        variants.setdefault(entry[2][key], entry)
    usual, *others = variants
    if variant is None and others:
        _note(f"this is preload {usual}. For another, add --variant {' or '.join(others)}")
    if (wanted := (variant or usual).upper()) not in variants:
        name = f"{model.upper()} {version or ''}".strip()
        raise Failure(f"{name} comes with these preload variants: {', '.join(variants)}")
    return variants[wanted]


def _find(published: Catalog, model: str, region: str) -> list[Entry]:
    """All builds for a phone in a region, in their order on the page."""
    number = model.upper()
    entries = [
        entry
        for entry in catalog.builds(published)
        if number in (entry[2]["model"], entry[2]["label"])
    ]
    if not entries:
        raise Failure(f"no firmware for {number}. All phones are listed at {PAGE}")
    return _of_model(number, _in_region(number, region.upper(), entries))


def _in_region(number: str, code: str, entries: list[Entry]) -> list[Entry]:
    """The entries for a region tag. The bare code will do if only one tag contains it.

    C00, CHNC00 and CNC00 all mean China, but their firmware must never be mixed up. A company
    edition goes only by its full code, since the number in that is no region.
    """
    tags = {region["code"]: region["name"] for _, region, _ in entries}
    regions = {tag: versions.region(tag) for tag in tags if versions.edition(tag) != COMPANY}
    fitting = [tag for tag in tags if code in (tag, regions.get(tag))]
    if not fitting or (len(fitting) > 1 and code not in tags):
        start = f"{number} does not come with {code}, only" if code else f"{number} comes"
        raise Failure(f"{start} with these regions: {_list(tags)}")
    tag = code if code in tags else fitting[0]
    if others := [other for other in fitting if other != tag]:
        _note(
            f"{number} also exists with {' and '.join(others)}, which needs other firmware than "
            f"{tag}. The build number in the phone's settings contains the right one"
        )
    return [entry for entry in entries if entry[1]["code"] == tag]


def _of_model(number: str, entries: list[Entry]) -> list[Entry]:
    """The entries for a firmware model. One printed number can stand for several of them."""
    phones = {build["model"]: phone for phone, _, build in entries}
    if number not in phones and len(phones) > 1:
        raise Failure(
            f"{number} is printed on phones with different firmware: {_list(phones)}. The phone "
            "knows its own: adb shell getprop ro.comp.hl.product_preload_version"
        )
    model = number if number in phones else next(iter(phones))
    del phones[model]
    if phones:
        _note(f"{number} is also printed on phones with other firmware: {_list(phones)}")
    return [entry for entry in entries if entry[2]["model"] == model]


def _of_version(version: str, entries: list[Entry]) -> list[Entry]:
    """The entries for a version. The case of its letters and the brackets around a service pack do
    not matter, since a shell needs quotes for brackets."""

    def plain(name: str) -> str:
        return re.sub(r"[()]", "", name).upper()

    if found := [entry for entry in entries if plain(entry[2]["version"]) == plain(version)]:
        return found
    names = dict.fromkeys(build["version"] for _, _, build in entries)
    if longer := [name for name in names if re.match(r"[\d.]+", name)[0] == version]:
        raise Failure(f"{version} only comes as {', '.join(longer)}. Brackets can be left out")
    _, region, build = entries[0]
    place = f"{build['model']} {region['code']}"
    raise Failure(f"no {version} for {place}. All are listed by: honorfw versions {place}")


def _list(names: Mapping[str, str]) -> str:
    return ", ".join(f"{key} ({name})" for key, name in names.items())


def _show(build: Build, why: str = "HONOR has not released a preload for this phone") -> None:
    print(f"{build['model']} {build['version']} {build['build']}, {_release(build)}", flush=True)
    if len(build["files"]) == 2:  # a single one holds everything
        _note(f"{why}, so the one on the phone stays")


def _release(build: Build) -> str:
    return f"Android {build['android']}, security patch {build['patch']}"


def fetch(client: Client, url: str, path: Path, size: int, sha256: str) -> None:
    """Download a file, or the rest of it, and give it its name once it has been checked."""
    print(f"{path.name}, {_size(size)}", flush=True)
    if path.exists() and _sha256(path) == sha256:
        return
    part = path.with_name(f"{path.name}.part")
    if shutil.which("aria2c"):
        _fetch_with_aria2c(url, part)
    else:
        _fetch_in_chunks(client, url, part, size)
    if _sha256(part) != sha256:
        part.unlink()
        raise Failure(f"{path.name} arrived damaged and was removed. Run the command again")
    part.replace(path)


def _fetch_with_aria2c(url: str, path: Path) -> None:
    command = ["aria2c", "--continue", "--split=16", "--max-connection-per-server=16"]
    command += ["--min-split-size=2M", "--file-allocation=none", "--retry-wait=2"]
    command += ["--console-log-level=warn", "--summary-interval=0", "--download-result=hide"]
    command += [f"--dir={path.parent}", f"--out={path.name}", url]
    # Unlike run(), this leaves a stopped aria2c the time to note which pieces it has.
    with subprocess.Popen(command) as process:
        code = process.wait()
    if code == 3:
        raise Failure(f"HONOR has removed {url}")
    if code:
        raise Failure("aria2c did not finish. Run the command again to continue")


def _fetch_in_chunks(client: Client, url: str, path: Path, size: int) -> None:
    with path.open("ab") as file:
        while (done := file.tell()) < size:
            print(f"\r{done * 100 // size} %", end="", file=sys.stderr, flush=True)
            reply = client.get(url, done, min(done + CHUNK, size) - 1)
            if reply.status == 404:
                raise Failure(f"HONOR has removed {url}")
            file.write(reply.body)
    print("\r100 %", file=sys.stderr)


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _size(count: int) -> str:
    for unit, scale in ("GB", 10**9), ("MB", 10**6), ("KB", 10**3):
        if count >= scale:
            return f"{count / scale:.1f} {unit}"
    return f"{count} B"


def _check(options: argparse.Namespace) -> None:
    if options.adb == bool(options.model) or (options.adb and options.variant):
        options.usage("give MODEL and REGION, or --adb alone")
    server = _update_server()
    lane, known = _connected_phone() if options.adb else _known_phone(options)
    index = Index.load(update.PACKAGES) if Path(update.PACKAGES).exists() else Index()
    # Without its ids, a record that comes back unchanged cannot pass for HONOR's answer.
    record = match.refresh(server, lane, replace(known, ids=None), index.releases())
    if record.ids is None:
        installed = ", ".join(astuple(known.state))
        raise Failure(f"HONOR has no full firmware for a phone with {installed}")
    packages = catalog.Packages(Client(), {})
    with _explained(record.build):
        [place] = stock.newest({lane: record})
        build = catalog.describe(place, stock.offered(record), packages)
    if record.state == known.state:
        _note(f"{'the phone has' if options.adb else 'the catalog lists'} this build already")
    if index:
        _show(build)
    else:  # without a list of packages there is no telling whether it was ever released
        _show(build, "HONOR leaves out the preload")
    for number, (name, _, _) in packages.files(build["files"]).items():
        print(cdn.file_url(number, name))


def _update_server() -> UpdateServer:
    """The update server, asked with the keys of a phone and no more than twice a second."""
    credentials = pki.load()
    if credentials is None:
        raise Failure(
            "this needs the keys of a phone, either device_certificate.txt, key_attestation.txt "
            f"and device_id.txt in ./pki (see extract-pki), or {KEYS} in the environment"
        )
    return UpdateServer(Client(rate=2.0), credentials)


def _local_catalog() -> Catalog:
    """The catalog of the clone in the current directory."""
    if not Path(update.LANES).exists():
        raise Failure(f"this needs a clone of {REPOSITORY}. Only check --adb works without one")
    with _explained(catalog.CATALOG):
        return catalog.load()


def _known_phone(options: argparse.Namespace) -> tuple[Lane, Record]:
    """A phone as the data in this clone knows it."""
    published = _local_catalog()
    _, region, build = choose(published, options.model, options.region, options.variant)
    place = build["model"], region["code"], build["variant"]
    if known := stock.newest(match.load(update.LANES)).get(place):
        return known
    # HONOR offers nothing for a variant that another one has replaced, but it knows older builds
    for lane, builds in _history().lanes.items():
        for state in builds.known if (lane.model, lane.tag, lane.variant) == place else ():
            if versions.compose(state) == (build["version"], build["build"]):
                return lane, Record(state=state)
    raise Failure(f"{update.LANES} and {catalog.CATALOG} do not match. Run the update again")


def _history() -> History:
    return History(update.BUILDS, Gone(Client(), update.GONE))


def _connected_phone() -> tuple[Lane, Record]:
    """The phone at the end of the USB cable, with the versions it has installed."""
    output = _adb("shell", "cat /data/custom.bin 2>/dev/null; echo; getprop")
    properties = dict(re.findall(r"^\[(.+?)\]: \[(.*)\]\r?$", output, re.MULTILINE))

    def first(*names: str) -> str:
        return next((properties[name] for name in names if properties.get(name)), "")

    installed = [
        first(f"ro.comp.hl.product_{part}_version.real", f"ro.comp.hl.product_{part}_version")
        for part in catalog.ROLES
    ]
    preload = versions.parse(installed[2])
    seller = re.match(r"\w+/\w+", output) or re.fullmatch(
        r"\w+/\w+", first("ro.boot.vendorcountry", "ro.product.VendorCountry")
    )
    if not isinstance(preload, Preload) or not seller:
        raise Failure("the connected device does not tell its versions the way HONOR phones do")
    lane = Lane(preload.model, preload.tag, seller[0], preload.variant)
    return lane, Record(state=State(*installed))


def _inspect(options: argparse.Namespace) -> None:
    with _firmware(options.source) as (payload, facts):
        names = {partition.name for partition in payload.partitions}
        if facts["Type"] == FULL and "vbmeta_system" in names:
            facts["Android"] = "{}, security patch {}".format(*android_release(payload))
        for name, fact in facts.items():
            print(f"{name}: {fact}")
        for partition in payload.partitions:
            print(f"{partition.name:<24}{_size(partition.size):>10}")


def _extract(options: argparse.Namespace) -> None:
    with _firmware(options.source) as (payload, _):
        names = [partition.name for partition in payload.partitions]
        wanted = options.parts.split(",") if options.parts else names
        if missing := sorted(set(wanted) - set(names)):
            raise Failure(f"no partition {', '.join(missing)}. There are: {', '.join(names)}")
        folder = Path(options.output)
        folder.mkdir(parents=True, exist_ok=True)
        for name in wanted:
            path = folder / f"{Path(name).name}.img"  # a ZIP does not get to choose the folder
            payload.extract(name, str(path))
            print(path, flush=True)


@contextmanager
def _firmware(source: str) -> Iterator[tuple[Payload, dict[str, str]]]:
    """The images in a ZIP on disk or on the server, and some facts about that ZIP."""
    path = Path(source)
    if path.is_file():
        file, facts = path.open("rb"), {"Size": _size(path.stat().st_size)}
    elif re.fullmatch(r"v?\d+", source):
        client = Client()
        package = cdn.fetch_package(client, int(source.removeprefix("v")))
        if package is None or not package.name:
            raise Failure(f"there is no firmware package {source}")
        file = cdn.open_package(client, package)
        facts = {
            "Link": cdn.file_url(package.id, package.name),
            "Size": _size(package.size),
            "SHA-256": package.sha256,
        }
    else:
        raise Failure(f"{source} is neither a file nor a package id")
    with _explained(source), file, zipfile.ZipFile(file) as archive:
        payload = Payload(file)
        starts_from = b"pre-build=" in archive.read("META-INF/com/android/metadata")
        facts["Type"] = "changes to an older version" if starts_from else FULL
        if "VERSION.mbn" in archive.namelist():
            facts["Version"] = archive.read("VERSION.mbn").decode().strip()
        yield payload, facts


@contextmanager
def _explained(source: str) -> Iterator[None]:
    """Whatever turns out to be wrong with a package becomes one message about it."""
    try:
        yield
    except (Failure, Unanswered, OSError):
        raise
    except Exception as problem:
        reason = repr(problem) if isinstance(problem, KeyError) else problem
        raise Failure(f"{source} cannot be read: {reason}") from problem


def _extract_pki(options: argparse.Namespace) -> None:
    if options.adb:
        command = "dd if=/dev/block/by-name/oeminfo bs=1048576 2>/dev/null"
        image = _run_adb("exec-out", "su", "-c", command)
    else:
        image = Path(options.image).read_bytes()
    files = pki.extract(image)
    if len(files) < 2:
        source = "that phone. It has to be rooted" if options.adb else options.image
        raise Failure(f"found no complete set of keys in {source}")
    if options.adb:
        files["device_id.txt"] = _adb("shell", "getprop", "ro.serialno")
    else:
        _note("pki/device_id.txt has to hold the serial number of the same phone")
    folder = Path("pki")
    folder.mkdir(mode=0o700, exist_ok=True)
    for name, content in files.items():
        path = folder / name
        path.touch(mode=0o600)
        path.chmod(0o600)
        path.write_text(content, "utf-8")
        print(path)


def _adb(*arguments: str) -> str:
    return _run_adb(*arguments).decode("utf-8", "replace")


def _run_adb(*arguments: str) -> bytes:
    try:
        result = subprocess.run(["adb", *arguments], capture_output=True, timeout=120)
    except FileNotFoundError:
        raise Failure("adb is not installed") from None
    except subprocess.TimeoutExpired:
        raise Failure("the phone does not answer adb") from None
    if result.returncode:
        problem = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise Failure(f"adb: {problem or 'the command failed'}")
    return result.stdout


def _update(options: argparse.Namespace) -> None:
    until = time.monotonic() + 60 * options.minutes
    # However the run is stopped, even by closing its terminal, it saves its finds
    for stop in signal.SIGINT, signal.SIGTERM, signal.SIGHUP:
        signal.signal(stop, signal.default_int_handler)
    past = _history()
    try:
        summary = update.update(
            Client(), _update_server(), past, _local_catalog(), until, options.older
        )
    except GaveUp as problem:
        raise GaveUp(f"the connection was lost, the next run will go on; {problem}") from None
    print(summary)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"{summary}\n")
    if past.trouble:  # all is published, but whoever has started the run should know
        raise past.trouble
