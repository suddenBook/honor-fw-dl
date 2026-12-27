import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from honorfw.cdn import Package
from honorfw.devices import (
    COMPANIES,
    DEMOS,
    REGIONS,
    SERIES,
    UNKNOWN_COMPANIES,
    VOCABULARY,
    Device,
    Devices,
    FirmwareName,
    english,
    home,
    names_in,
    read_names,
    region_name,
    series,
    sort_key,
    stand_in,
)
from honorfw.versions import COMPANY, DEMO_REGIONS, edition

DATA = Path(__file__).parent.parent / "data" / "devices.json"

# Names as the firmware spells them. Together they use every word of the vocabulary.
OFFICIAL = {
    "HONOR X9d": "X9d",
    "HONOR 600 Smart 5G": "600 Smart 5G",
    "HONOR 200": "200",
    "荣耀 X30i": "X30i",
    "荣耀X50i+": "X50i+",
    "荣耀Play9T Pro": "Play9T Pro",
    "荣耀畅玩60 Plus": "Play 60 Plus",
    "荣耀畅玩80m": "Play 80m",
    "荣耀智慧屏5": "Vision 5",
    "荣耀平板X10 Pro": "Pad X10 Pro",
    "荣耀平板MagicPad3": "MagicPad3",
    "荣耀平板MagicPad 13": "MagicPad 13",
    "荣耀MagicPad3 Pro 12.3": "MagicPad3 Pro 12.3",
    "荣耀平板V8 Pro 12.1英寸": "Pad V8 Pro 12.1",
    "荣耀WIN平板": "WIN Pad",
    "HONOR Pad View7 Pro 5G": "Pad V7 Pro 5G",
    "荣耀平板20 5G版": "Pad 20 5G",
    "荣耀 Magic3 至臻版": "Magic3 Pro+",
    "荣耀Magic V2 至臻版": "Magic V2 Ultimate",
    "荣耀Magic6 保时捷设计": "Magic6 RSR",
    "荣耀Magic8 RSR 保时捷设计": "Magic8 RSR",
    "PORSCHE DESIGN HONOR Magic V2": "Magic V2 RSR",
    "PORSCHE DESIGN HONOR Magic7 RSR": "Magic7 RSR",
    "HONOR 500 Pro Molly限定版": "500 Pro MOLLY Limited Edition",
    "荣耀Magic V Flip2 高定款": "Magic V Flip2 Limited Edition",
    "荣耀平板9 Pro柔光版": "Pad 9 Pro Paperlike Edition",
    "荣耀平板Z7 第二代": "Pad Z7 (2nd gen)",
    "荣耀平板Z6 第三代": "Pad Z6 (3rd gen)",
    "荣耀平板Z5第二代焕新版": "Pad Z5 (2nd gen, Refresh)",
    "荣耀X70 焕新版": "X70 Refresh",
    "荣耀Magic V3 双卫星版": "Magic V3 Dual-Satellite Edition",
    "荣耀Magic7 Pro 卫星通信版": "Magic7 Pro Satellite Edition",
    "荣耀Power 卫星版": "Power Satellite Edition",
    "荣耀Magic9 超能版": "Magic9 Super",
    "荣耀600 超级版": "600",
    "荣耀600 元气版": "600 Genki Edition",
    "荣耀X40 GT竞速版": "X40 GT Racing Edition",
    "HONOR 80 Pro 直屏版": "80 Pro Flat",
    "荣耀Play5活力版": "Play5 Youth",
    "荣耀30 青春版": "30 Youth",
    "荣耀V40 轻奢版": "V40 Lite",
    "荣耀平板X10 Pro Max畅学版": "Pad X10 Pro Max Study Edition",
    "荣耀护眼学习机 火火兔版": "Eye-Care Learning Tablet (Huohuotu Edition)",
    "荣耀WIN2 三角洲行动职业赛事联名款": "WIN2 Delta Force Esports Edition",
}


class EnglishTest(unittest.TestCase):
    def test_official_names(self):
        for official, expected in OFFICIAL.items():
            self.assertEqual(english(official), expected, official)

    def test_every_word_of_the_vocabulary_is_covered(self):
        for word, _ in VOCABULARY:
            self.assertTrue(any(word in official for official in OFFICIAL), word)

    def test_no_name_without_a_known_meaning(self):
        self.assertIsNone(english("荣耀X90 未来版"))
        self.assertIsNone(english(""))

    def test_a_stand_in_keeps_what_is_known(self):
        self.assertEqual(stand_in("荣耀X90 未来版", "XYZ-AN00"), "X90 (XYZ-AN00)")
        self.assertEqual(stand_in("荣耀平板X20未来Pro", "XYZ-W09"), "Pad X20 Pro (XYZ-W09)")
        self.assertEqual(stand_in("荣耀未来版", "XYZ-AN00"), "XYZ-AN00")


class SeriesTest(unittest.TestCase):
    def test_series_from_the_name(self):
        examples = {
            "Magic8 Pro Air": "Magic",
            "Magic Vs3": "Magic V",
            "V Purse": "Magic V",
            "90 GT": "Number",
            "X60 GT": "X",
            "Play 60 Plus": "Play",
            "WIN Turbo2": "WIN",
            "GT Pro": "GT",
            "Power2": "Power",
            "Robot Phone": "Robot Phone",
            "MagicPad3 Pro 12.3": "Pad",
            "WIN Pad": "Pad",
            "Note 20": "Pad",
            "Vision 5": "TV",
            "XYZ-NX1": "Other",
        }
        self.assertEqual({name: series(name) for name in examples}, examples)
        self.assertEqual(set(examples.values()), set(SERIES))


class SortKeyTest(unittest.TestCase):
    def assert_order(self, series_name: str, *names: str) -> None:
        ordered = sorted(reversed(names), key=lambda name: sort_key(series_name, name))
        self.assertEqual(ordered, list(names))

    def test_newest_number_then_letter_then_plain_model_first(self):
        self.assert_order(
            "X",
            *("X80 Pro Max", "X80i", "X70", "X70 Pro Max", "X70 Refresh", "X70i"),
            *("X9e Pro", "X9e s", "X9d", "X9c", "X9c Smart", "X9b 5G", "X9", "X8e"),
        )
        self.assert_order(
            "Magic",
            *("Magic8", "Magic8 Lite", "Magic8 Pro", "Magic8 Pro Air", "Magic8 RSR", "Magic7"),
        )

    def test_letters_are_no_generation_after_longer_numbers(self):
        self.assert_order("Number", "600", "600 Elite", "600 Smart 5G", "600S", "600e", "500")
        self.assert_order("Play", "Play 30", "Play 20", "Play 20a")

    def test_a_name_without_a_number_is_the_first_of_its_line(self):
        self.assert_order(
            "Magic V",
            *("Magic V6", "Magic V5", "Magic V", "Magic V Flip2", "Magic V Flip"),
            *("Magic Vs3", "Magic Vs"),
        )
        self.assertEqual(sort_key("Magic V", "Magic V"), sort_key("Magic V", "Magic V1"))

    def test_a_space_before_the_number_makes_another_line(self):
        self.assert_order("Play", "Play11", "Play9T", "Play 80", "Play 60 Plus")
        self.assert_order("Pad", "MagicPad4", "MagicPad2", "MagicPad 13")

    def test_names_that_do_not_show_their_series_come_last(self):
        self.assert_order("Pad", "MagicPad4", "Pad X7b", "Eye-Care Learning Tablet", "Note 20")
        self.assert_order("Magic V", "Magic V6", "Magic Vs", "V Purse")


class RegionNameTest(unittest.TestCase):
    def test_demo_units_and_companies_are_no_regions(self):
        for tag, model, name in (
            ("C185", "PTP-N49", "Middle East and Africa"),
            ("CHNC00", "LGE-AN00", "China"),
            ("C735", "PTP-AN10", "China, demo unit"),
            ("CNC735", "ALP-AN00", "China, demo unit"),
            ("DEMC819", "PTP-N49", "Worldwide, demo unit"),
            ("ENTC185", "PTP-AN10", "China, company edition"),
            ("ENTC227", "SER-AN00", "China, SF Express"),
            ("ENTC215", "ELN-L09", "Iraq, census"),
            ("C999", "PTP-N49", None),
            ("DEMC999", "PTP-N49", None),
        ):
            with self.subTest(tag=tag):
                self.assertEqual(region_name(tag, model), name)

    def test_one_code_can_have_a_name_for_each_phone(self):
        names = [region_name("ENTC269", model) for model in ("DVD-AN80", "SER-AN00")]
        self.assertEqual(names, ["China, XPLUS", "China, Xinshenghui"])

    def test_a_phone_is_called_what_it_is_called_in_the_shops(self):
        homes = {"C431": "C431", "CNC00": "C00", "C735": "C00", "ENTC217": "C00"}
        homes |= {"DEMC819": "C431", "DEMC999": "C431"}
        self.assertEqual({tag: home(tag) for tag in homes}, homes)
        for _, region in DEMOS.values():
            self.assertIn(region, REGIONS)

    def test_every_kind_of_demo_unit_has_a_name(self):
        self.assertEqual(DEMOS.keys(), DEMO_REGIONS)

    def test_the_lists_of_companies_hold_only_companies_and_each_of_them_once(self):
        named = {code.partition("@")[0] for code in COMPANIES}
        self.assertLessEqual(named, COMPANIES.keys())
        self.assertEqual({edition(tag) for tag in named | UNKNOWN_COMPANIES}, {COMPANY})
        self.assertFalse(named & UNKNOWN_COMPANIES)


class DevicesTest(unittest.TestCase):
    def setUp(self):
        self.devices = Devices(
            [
                {
                    "name": "Magic6 Lite 5G",
                    "series": "Magic",
                    "models": {"ALI-N03": "ALI-NX3", "ALI-N21@C430,C431": "ALI-NX1"},
                },
                {"name": "X9b 5G", "series": "X", "models": {"ALI-N21": "ALI-NX1"}},
            ]
        )

    def entries(self) -> list[dict]:
        with tempfile.TemporaryDirectory() as folder:
            self.devices.save(Path(folder, "devices.json"))
            return json.loads(Path(folder, "devices.json").read_text("utf-8"))

    def test_the_region_decides_the_name(self):
        european = Device("Magic6 Lite 5G", "Magic", "ALI-NX1")
        self.assertEqual(self.devices.find("ALI-N21", "C431"), european)
        self.assertEqual(self.devices.find("ALI-N21", "C185").name, "X9b 5G")
        self.assertIsNone(self.devices.find("ALI-N99", "C431"))

    def test_new_phones_go_to_their_place_in_the_list(self):
        self.devices.add("ZZZ-AN00", {"C00": "X90"}, "ZZZ-AN00")
        self.devices.add("ZZY-N49", {"C431": "Magic10"}, "ZZY-N49")
        self.devices.add("ZZX-AN00", {"C00": "Pad 30"}, "ZZX-AN00")
        names = [entry["name"] for entry in self.entries()]
        self.assertEqual(names, ["Magic10", "Magic6 Lite 5G", "X90", "X9b 5G", "Pad 30"])

    def test_a_new_name_is_recorded_only_for_the_regions_given(self):
        self.devices.add("ZZZ-N21", {"C636": "X10b", "C431": "Magic10 Lite"}, "ZZZ-NX1")
        self.assertEqual(self.devices.find("ZZZ-N21", "C636"), Device("X10b", "X", "ZZZ-NX1"))
        self.assertEqual(self.devices.find("ZZZ-N21", "C431").name, "Magic10 Lite")
        self.assertIsNone(self.devices.find("ZZZ-N21", "C185"))

    def test_more_regions_join_the_ones_already_recorded(self):
        for region in ("C636", "C94", "C185"):
            self.devices.add("ZZZ-N21", {region: "X9b 5G"}, "ZZZ-NX1")
        self.assertEqual(
            self.entries()[1]["models"],
            {"ALI-N21": "ALI-NX1", "ZZZ-N21@C94,C185,C636": "ZZZ-NX1"},
        )


OVERSEA = b"parent_cust_path=/product_h/region_comm/oversea\nparent_cust_path=/preas/oversea\n"
PRODUCT = {
    "hn_oem/ALI-N21/prop/local.prop": b"# note\nro.product.model=ALI-NX1\n",
    "hn_oem/ALI-N21/parent_cust.cfg": OVERSEA,
    "hn_oem/ALI-N23P/prop/local.prop": b"ro.config.marketing_name=HONOR X9b Plus\n",
    "hn_oem/ALI-N23P/parent_cust.cfg": OVERSEA,
    "hn_oem/ALI-AN00/prop/local.prop": b"ro.product.model=ALI-AN00\n",
    "region_comm/oversea/prop/local.prop": (
        b"ro.config.marketing_name=HONOR X9b 5G\nro.product.model=ALI-NX3P\n"
    ),
    "etc/prop/local.prop": b"ro.config.marketing_name=ALI\n",
    "special_cust/ALI-N21/def/eu/prop/local.prop": (
        b"ro.config.marketing_name=HONOR Magic6 Lite 5G\n"
    ),
    "special_cust/ALI-N21/def/tr/prop/local.prop": b"ro.config.marketing_name=HONOR X9b\n",
}


class FirmwareNamesTest(unittest.TestCase):
    def setUp(self):
        product = SimpleNamespace(read=PRODUCT.get)
        self.names = names_in(product, {"ALI-N21", "ALI-N23P", "ALI-AN00", "ALI-N99"})

    def test_market_default_with_names_of_single_regions(self):
        found = self.names["ALI-N21"]
        self.assertEqual((found.label, found.default), ("ALI-NX1", "HONOR X9b 5G"))
        regions = ("C185", "C430", "C431", "C433", "C94")
        self.assertEqual(
            [found.name(region) for region in regions],
            ["HONOR X9b 5G", *["HONOR Magic6 Lite 5G"] * 3, "HONOR X9b"],
        )

    def test_own_name_and_label_of_the_market(self):
        self.assertEqual(self.names["ALI-N23P"], FirmwareName("ALI-NX3P", "HONOR X9b Plus", {}))

    def test_codename_counts_as_no_name(self):
        self.assertEqual(self.names["ALI-AN00"], FirmwareName("ALI-AN00", "", {}))

    def test_models_of_other_packages_are_left_out(self):
        self.assertNotIn("ALI-N99", self.names)

    def test_both_names_of_the_product_partition(self):
        for partition in ("product_h", "hw_product"):
            opened = []
            payload = SimpleNamespace(
                partitions=[SimpleNamespace(name=name) for name in ("system", partition)],
                reader=opened.append,
            )
            with (
                patch("honorfw.devices.open_package"),
                patch("honorfw.devices.Payload", return_value=payload),
                patch("honorfw.devices.Erofs", return_value=SimpleNamespace(read=PRODUCT.get)),
            ):
                base = Package(1, "base", True, "update_full_base.zip", 1, "")
                names = read_names(None, base, {"ALI-N21"})
            self.assertEqual((opened, names["ALI-N21"].label), ([partition], "ALI-NX1"))


class DataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DATA.read_text("utf-8")
        cls.entries = json.loads(cls.text)
        cls.keys = [
            (key.partition("@")[0], region)
            for entry in cls.entries
            for key in entry["models"]
            for region in key.partition("@")[2].split(",")
        ]

    def test_names_are_english_and_unique(self):
        self.assertTrue(self.text.isascii())
        names = [entry["name"] for entry in self.entries]
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertNotRegex(name, r"HONOR|PORSCHE|China|Global|^\s|\s$")

    def test_every_series_is_known(self):
        self.assertLessEqual({entry["series"] for entry in self.entries}, set(SERIES))

    def test_each_model_has_one_name_per_region(self):
        self.assertEqual(len(self.keys), len(set(self.keys)))

    def test_models_and_labels_look_right(self):
        for entry in self.entries:
            for key, label in entry["models"].items():
                self.assertRegex(key, r"^[A-Z0-9]+-[A-Z0-9]+(@C\d+(,C\d+)*)?$")
                self.assertRegex(label, r"^[A-Z0-9]+(-[A-Z0-9]+)?$")

    def test_the_list_is_in_picker_order(self):
        places = [
            (SERIES.index(entry["series"]), sort_key(entry["series"], entry["name"]))
            for entry in self.entries
        ]
        self.assertEqual(places, sorted(places))

    def test_saving_leaves_the_file_as_it_is(self):
        with tempfile.TemporaryDirectory() as folder:
            Devices.load(DATA).save(Path(folder, "devices.json"))
            self.assertEqual(Path(folder, "devices.json").read_text("utf-8"), self.text)

    def test_well_known_phones(self):
        devices = Devices.load(DATA)
        for model, region, name, label in (
            ("MTN-AN00", "C00", "X70", "MTN-AN00"),
            ("MTN-N21", "C185", "X9d", "MTN-NX1"),
            ("PTP-N19", "C69", "Magic7 Pro", "PTP-N49"),
            ("DNN-AN00", "C00", "400", "DNN-AN00"),
            ("DNY-N39", "C431", "400", "DNY-NX9"),
            ("ALI-N21", "C431", "Magic6 Lite 5G", "ALI-NX1"),
            ("ALI-N21", "C636", "X9b 5G", "ALI-NX1"),
            ("ELN-W09", "C00", "Pad X8 Pro", "ELN-W09"),
            ("ELN-W09", "C431", "Pad X9", "ELN-W09"),
            ("BVL-N59", "C892", "Magic6 RSR", "BVL-N59"),
        ):
            device = devices.find(model, region)
            self.assertEqual((device.name, device.label), (name, label), (model, region))


if __name__ == "__main__":
    unittest.main()
