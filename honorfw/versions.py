"""Version names of firmware packages, and the build name the update server composes from them."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from honorfw.api import State

_NUMBER = r"\d+(?:\.\d+){3}"
_RELEASE = re.compile(rf"{_NUMBER}(?:\(SP\d+\))?")
_BASE = re.compile(
    r"([A-Z0-9]+)-([A-Z]GRP[A-Z]*\d+)-([A-Z]+) "
    rf"({_NUMBER}[A-Z]*(?:\((?!\))(?:SP\d+)?(?:log)?\))?)"
)
_CUST = re.compile(rf"([A-Z0-9]+-[A-Z0-9]+)-CUST ({_NUMBER})\(([A-Z]*C\d+)\)")
_PRELOAD = re.compile(rf"([A-Z0-9]+-[A-Z0-9]+)-PRELOAD ({_NUMBER})\(([A-Z]*C\d+)(R\d+)\)")
_BUILD = re.compile(rf"\S+ ({_NUMBER})([A-Z]*)\((SP\d+)?([A-Z]*C\d+\w*?)(log)?\)")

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
    test: bool = False  # what is_test() says about its version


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


@dataclass(frozen=True)
class Whole:
    """Base, cust and the preload of one variant in a single package, which goes by all three names.
    The preload is None if its name is not known."""

    base: Base
    cust: Cust
    preload: Preload | None
    text: str


def parse(text: str) -> Base | Cust | Preload | Whole | None:
    """Read a package version name; None for anything but firmware, such as an AI model."""
    if match := _BASE.fullmatch(text):
        family, group, market, version = match.groups()
        return Base(family, group, market, numbers(version), text, is_test(version))
    if match := _CUST.fullmatch(text):
        model, number, tag = match.groups()
        return Cust(model, numbers(number), tag, text)
    if match := _PRELOAD.fullmatch(text):
        model, number, tag, variant = match.groups()
        return Preload(model, numbers(number), tag, variant, text)
    if " + " in text:
        parts = [parse(name) for name in text.split(" + ")]
        if [type(part) for part in parts] in ([Base, Cust], [Base, Cust, Preload]):
            base, cust, preload = [*parts, None][:3]
            return Whole(base, cust, preload, text)
    return None


def is_test(version: str) -> bool:
    """Whether a version is one of HONOR's own for testing. These have letters behind the number or
    "log" in the brackets, such as 11.0.0.107BETA(SP6) and 11.0.0.109(SP3log)."""
    return not _RELEASE.fullmatch(version)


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
    """Split "MTN-AN80 11.0.0.112(SP6C00E112R103P1)" into "11.0.0.112(SP6)" and "C00E112R103P1".

    The name of a log build ends in its mark: 11.0.0.109(SP3C00E109R101P1log) has the version
    11.0.0.109(SP3log).
    """
    match = _BUILD.fullmatch(target)
    if not match:
        raise ValueError(f"not a build name: {target!r}")
    number, letters, service_pack, build, log = match.groups(default="")
    marks = service_pack + log
    return number + letters + (f"({marks})" if marks else ""), build


def compose(state: "State") -> tuple[str, str]:
    """The version and build code of three packages, as split_build reads them from HONOR's name.

    The build code holds the last numbers of cust and preload: 10.0.0.7(C185) and 10.0.0.3(C185R3)
    make C185E7R3P3. An older preload can have the same last number.
    """
    cust, preload = parse(state.cust), parse(state.preload)
    build = f"{cust.tag}E{cust.number[-1]}{preload.variant}P{preload.number[-1]}"
    return state.base.partition(" ")[2], build


def numbers(text: str) -> tuple[int, ...]:
    """The numbers in a name. By these 9.0.0.5 comes before 10.0.0.1, and R2 before R103."""
    return tuple(map(int, re.findall(r"\d+", text)))
