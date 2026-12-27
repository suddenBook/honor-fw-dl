"""Version names of firmware packages, and the build name the update server composes from them."""

import re
from dataclasses import dataclass

_NUMBER = r"(\d+(?:\.\d+){3})"
_BASE = re.compile(rf"([A-Z0-9]+)-([A-Z]GRP[A-Z]*\d+)-([A-Z]+) {_NUMBER}(?:\(SP(\d+)\))?")
_CUST = re.compile(rf"([A-Z0-9]+-[A-Z0-9]+)-CUST {_NUMBER}\(([A-Z]*C\d+)\)")
_PRELOAD = re.compile(rf"([A-Z0-9]+-[A-Z0-9]+)-PRELOAD {_NUMBER}\(([A-Z]*C\d+)(R\d+)\)")
_BUILD = re.compile(rf"\S+ {_NUMBER}\((SP\d+)?([A-Z]*C\d+\w*)\)")

RETAIL, DEMO, COMPANY = "retail", "demo", "company"
DEMO_REGIONS = {"C735", "C819", "C891"}
_RETAIL_PREFIXES = {"", "CHN", "CN", "LAM"}


@dataclass(frozen=True)
class Base:
    """The system of a hardware family in one market. Each group runs on some of its models.

    The number of a service pack follows as a fifth part, so it counts as a little newer.
    """

    family: str
    group: str
    market: str
    number: tuple[int, ...]
    text: str


@dataclass(frozen=True)
class Cust:
    """The regional customisation of one model."""

    model: str
    number: tuple[int, ...]
    tag: str
    text: str


@dataclass(frozen=True)
class Preload:
    """The preinstalled apps of one model, region and variant."""

    model: str
    number: tuple[int, ...]
    tag: str
    variant: str
    text: str


def parse(text: str) -> Base | Cust | Preload | None:
    """Read a package version name; None for anything that is not a release, such as log builds."""
    if match := _BASE.fullmatch(text):
        family, group, market, number, service_pack = match.groups()
        numbers = _numbers(number) + ((int(service_pack),) if service_pack else ())
        return Base(family, group, market, numbers, text)
    if match := _CUST.fullmatch(text):
        model, number, tag = match.groups()
        return Cust(model, _numbers(number), tag, text)
    if match := _PRELOAD.fullmatch(text):
        model, number, tag, variant = match.groups()
        return Preload(model, _numbers(number), tag, variant, text)
    return None


def region(tag: str) -> str:
    """The bare region code inside a tag: CHNC00 -> C00."""
    return tag[tag.rindex("C") :]


def prefix(tag: str) -> str:
    """What stands before the region code: CHNC00 -> CHN."""
    return tag.removesuffix(region(tag))


def edition(tag: str) -> str:
    """Whom a firmware is made for: everybody, the units on display in shops, or one company.

    The region code of a company edition only counts the companies. ENTC185 is not for the region
    C185.
    """
    if region(tag) in DEMO_REGIONS or prefix(tag) == "DEM":
        return DEMO
    return RETAIL if prefix(tag) in _RETAIL_PREFIXES else COMPANY


def split_build(target: str) -> tuple[str, str]:
    """Split "MTN-AN80 11.0.0.112(SP6C00E112R103P1)" into "11.0.0.112(SP6)" and "C00E112R103P1"."""
    match = _BUILD.fullmatch(target)
    if not match:
        raise ValueError(f"not a build name: {target!r}")
    number, service_pack, build = match.groups()
    return (f"{number}({service_pack})" if service_pack else number), build


def _numbers(number: str) -> tuple[int, ...]:
    return tuple(int(part) for part in number.split("."))
