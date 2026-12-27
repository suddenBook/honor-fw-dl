"""Names of phones and regions: the device list, HONOR's own names, and their English form."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from os import PathLike
from pathlib import Path

from honorfw import files
from honorfw.cdn import Package, open_package
from honorfw.erofs import Erofs
from honorfw.http import Client
from honorfw.payload import Payload

OTHER = "Other"
SERIES = (
    "Magic",
    "Magic V",
    "Number",
    "X",
    "Play",
    "WIN",
    "GT",
    "Power",
    "Robot Phone",
    "Pad",
    OTHER,
)

# How a name shows its series. The first match counts, and OTHER takes what matches nothing.
_SERIES_PATTERNS = (
    (r".*(Pad|Tablet)|Note", "Pad"),
    (r"Magic V|V Purse", "Magic V"),
    (r"Magic", "Magic"),
    (r"\d", "Number"),
    (r"X\d", "X"),
    (r"Play", "Play"),
    (r"WIN", "WIN"),
    (r"GT", "GT"),
    (r"Power", "Power"),
    (r"Robot Phone", "Robot Phone"),
)

# In the order to offer them: neighbours together, and phones sold freely before those of carriers.
REGIONS = {
    "C00": "China",
    "C01": "China, China Mobile",
    "C431": "Europe",
    "C430": "Europe, carrier",
    "C433": "Wider Europe, carrier",
    "C94": "Türkiye",
    "C10": "Russia",
    "C461": "Central Asia and Caucasus",
    "C185": "Middle East and Africa",
    "C186": "Middle East and Africa, carrier",
    "C187": "Morocco",
    "C675": "India",
    "C636": "Asia Pacific",
    "C637": "Asia Pacific, carrier",
    "C301": "Indonesia",
    "C363": "Taiwan",
    "C605": "Latin America",
    "C604": "Latin America",
    "C25": "Latin America, Claro",
    "C69": "Mexico, Telcel",
    "C212": "Mexico, AT&T",
    "C901": "Outside China and Europe",
    "C900": "Worldwide",
    "C892": "Europe, Porsche Design",
    "C721": "Worldwide, Porsche Design",
}

# HONOR's words and their English form, replaced from top to bottom, so a phrase comes before the
# words inside it. A space marks where the English needs one.
VOCABULARY = (
    ("荣耀", ""),
    ("HONOR", ""),
    ("平板MagicPad", "MagicPad"),
    ("WIN平板", "WIN Pad"),
    ("平板", "Pad "),
    ("Pad View", "Pad V"),
    ("畅玩", "Play "),
    ("Magic3 至臻版", "Magic3 Pro+"),
    ("至臻版", " Ultimate"),
    ("RSR 保时捷设计", "RSR"),
    ("保时捷设计", " RSR"),
    ("Molly", "MOLLY"),
    ("三角洲行动", " Delta Force"),
    ("职业赛事联名款", " Esports Edition"),
    ("限定版", " Limited Edition"),
    ("高定款", " Limited Edition"),
    ("柔光版", " Paperlike Edition"),
    ("第二代焕新版", " (2nd gen, Refresh)"),
    ("第二代", " (2nd gen)"),
    ("第三代", " (3rd gen)"),
    ("焕新版", " Refresh"),
    ("双卫星版", " Dual-Satellite Edition"),
    ("卫星通信版", " Satellite Edition"),
    ("卫星版", " Satellite Edition"),
    ("超能版", " Super"),
    ("超级版", ""),
    ("元气版", " Genki Edition"),
    ("竞速版", " Racing Edition"),
    ("直屏版", " Flat"),
    ("活力版", " Youth"),
    ("青春版", " Youth"),
    ("轻奢版", " Lite"),
    ("畅学版", " Study Edition"),
    ("护眼学习机", "Eye-Care Learning Tablet"),
    ("火火兔版", "(Huohuotu Edition)"),
    ("5G版", " 5G"),
    ("英寸", ""),
)

# Folders of the firmware that can hold a regional name, and the regions that use them. Türkiye
# builds on the European folder, so its own one comes later and wins.
_REGION_FOLDERS = (
    ("eu", ("C430", "C431", "C433", "C94")),
    ("tr", ("C94",)),
    ("ru", ("C10",)),
    ("cea", ("C461",)),
    ("in", ("C675",)),
    ("la", ("C25", "C69", "C212", "C605")),
    ("meafnaf", ("C185", "C186", "C187")),
    ("spcseas", ("C301", "C363", "C636", "C637")),
)
_NAME = "ro.config.marketing_name"
_LABEL = "ro.product.model"
_NAME_PARTS = re.compile(r"(\D*)(\d*)((?<!\d\d)[a-h])?(.*)")


@dataclass(frozen=True)
class Device:
    """One phone or tablet as its owner knows it, with the model number printed on it."""

    name: str
    series: str
    label: str


@dataclass(frozen=True)
class FirmwareName:
    """What the firmware calls a model. The name is empty where it only has a codename."""

    label: str
    default: str
    regional: dict[str, str]  # by region code, for regions that set their own

    def name(self, region: str) -> str:
        return self.regional.get(region, self.default)


class Devices:
    """The device list, kept in picker order: by series, then by name.

    A key like "ALI-N21@C430,C431" counts only in those regions, "ALI-N21" in all that no other
    key of the model mentions.
    """

    def __init__(self, entries: list[dict]) -> None:
        self._entries = entries
        self._index = _index(entries)

    @classmethod
    def load(cls, path: str | PathLike[str]) -> "Devices":
        return cls(json.loads(Path(path).read_text("utf-8")))

    def save(self, path: str | PathLike[str]) -> None:
        """Write one device per line."""
        lines = ",\n".join(json.dumps(entry, ensure_ascii=False) for entry in self._entries)
        files.write(path, f"[\n{lines}\n]\n")

    def find(self, model: str, region: str) -> Device | None:
        """The phone that a model is in a region; None when the list cannot tell."""
        return self._index.get((model, region)) or self._index.get((model, ""))

    def add(self, model: str, region_names: dict[str, str], label: str) -> None:
        """Record what a model is called in regions that the list does not cover yet.

        Only these regions are recorded, since the same model can have another name elsewhere.
        """
        for region, name in region_names.items():
            entry = self._entry(name)
            models = entry["models"]
            known = next((key for key in models if key.startswith(f"{model}@")), f"{model}@")
            regions = {region, *known.partition("@")[2].split(",")} - {""}
            models.pop(known, None)
            ordered = sorted(regions, key=lambda code: int(code[1:]))
            models[f"{model}@{','.join(ordered)}"] = label
            entry["models"] = dict(sorted(models.items()))
        self._entries.sort(key=_place)
        self._index = _index(self._entries)

    def _entry(self, name: str) -> dict:
        for entry in self._entries:
            if entry["name"] == name:
                return entry
        self._entries.append({"name": name, "series": series(name), "models": {}})
        return self._entries[-1]


def _index(entries: Iterable[dict]) -> dict[tuple[str, str], Device]:
    """Devices by model and region; the region is empty where a key has none."""
    index = {}
    for entry in entries:
        for key, label in entry["models"].items():
            model, _, regions = key.partition("@")
            for region in regions.split(","):
                index[model, region] = Device(entry["name"], entry["series"], label)
    return index


def _place(entry: dict) -> tuple:
    return SERIES.index(entry["series"]), sort_key(entry["series"], entry["name"])


def series(name: str) -> str:
    """The series that a name belongs to."""
    return next((found for start, found in _SERIES_PATTERNS if re.match(start, name)), OTHER)


def sort_key(series: str, name: str) -> tuple[bool, str, int, int, str]:
    """Order the names of a series by line, then newest first: "X80i", "X70", "X9e s", "X9d".

    The line is what comes before the first number, and a name without a number is the first of
    its line. After a single digit the letters a to h count generations. Names that do not show
    their series come last.
    """
    line, number, letter, rest = _NAME_PARTS.fullmatch(name).groups()
    return series not in name, line, -int(number or 1), -ord(letter) if letter else 0, rest


def english(name: str) -> str | None:
    """The short English name, or None when there is no name or a Chinese word is unknown."""
    name = _translated(name)
    return name if name and name.isascii() else None


def stand_in(name: str, model: str) -> str:
    """What to call a phone while a word in its name is unknown: the known part, and the model."""
    known = " ".join(re.sub(r"[^ -~]+", " ", _translated(name)).split())
    return f"{known} ({model})" if known else model


def _translated(name: str) -> str:
    for word, meaning in VOCABULARY:
        name = name.replace(word, meaning)
    name = " ".join(name.split())
    return re.sub(r"^PORSCHE DESIGN (.+?)(?: RSR)?$", r"\1 RSR", name)


def read_names(client: Client, base: Package, models: set[str]) -> dict[str, FirmwareName]:
    """Official names from a base package. Models that the package does not serve are left out."""
    payload = Payload(open_package(client, base))
    present = {partition.name for partition in payload.partitions}
    product = "product_h" if "product_h" in present else "hw_product"
    return names_in(Erofs(payload.reader(product)), models)


def names_in(product: Erofs, models: Iterable[str]) -> dict[str, FirmwareName]:
    """Official names from the product image, which has a folder for every model it serves."""
    served = [model for model in models if product.read(f"hn_oem/{model}/prop/local.prop")]
    return {model: _firmware_name(product, model) for model in served}


def _firmware_name(product: Erofs, model: str) -> FirmwareName:
    """A model's own properties count first, then those of its market, then the general ones."""
    folders = [f"hn_oem/{model}", *_market_folder(product, model), "etc"]
    regional = {}
    for folder, regions in _REGION_FOLDERS:
        if name := _official_name(product, [f"special_cust/{model}/def/{folder}"]):
            regional |= dict.fromkeys(regions, name)
    label = _property(product, _LABEL, folders) or model
    return FirmwareName(label, _official_name(product, folders), regional)


def _market_folder(product: Erofs, model: str) -> list[str]:
    """The folder that a model shares with the others sold in China, or outside it."""
    parents = _text(product, f"hn_oem/{model}/parent_cust.cfg")
    return re.findall(r"^parent_cust_path=/\w+/(region_comm/\w+)", parents, re.MULTILINE)


def _official_name(product: Erofs, folders: Iterable[str]) -> str:
    """The name in the first folder that sets one. Without the brand it is only a codename."""
    name = _property(product, _NAME, folders)
    return name if "HONOR" in name or "荣耀" in name else ""


def _property(product: Erofs, key: str, folders: Iterable[str]) -> str:
    for folder in folders:
        text = _text(product, f"{folder}/prop/local.prop")
        if value := re.search(rf"^{re.escape(key)}=(.*\S)", text, re.MULTILINE):
            return value[1]
    return ""


def _text(product: Erofs, path: str) -> str:
    return (product.read(path) or b"").decode("utf-8", "replace")
