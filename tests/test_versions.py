import unittest

from honorfw.api import State
from honorfw.versions import (
    COMPANY,
    DEMO,
    RETAIL,
    Base,
    Cust,
    Preload,
    Whole,
    compose,
    edition,
    parse,
    prefix,
    region,
    split_build,
)


class ParseTest(unittest.TestCase):
    def test_base(self):
        text = "MTN-LGRP7-CHN 10.0.0.175"
        self.assertEqual(parse(text), Base("MTN", "LGRP7", "CHN", (10, 0, 0, 175), text))

    def test_base_with_service_pack_orders_after_the_plain_build(self):
        plain, patched = parse("HEY2-LGRP12-OVS 9.0.0.133"), parse("HEY2-LGRP12-OVS 9.0.0.133(SP2)")
        self.assertEqual(patched.number, (9, 0, 0, 133, 2))
        self.assertLess(plain.number, patched.number)

    def test_base_groups_with_letters_and_enterprise_market(self):
        self.assertEqual(parse("PGT20-LGRPG1-CHN 10.0.0.175").group, "LGRPG1")
        self.assertEqual(parse("ALP-LGRPH1-CHN 8.0.0.218").group, "LGRPH1")
        self.assertEqual(parse("BVL-LGRP1-ENT 8.0.0.230(SP24)").market, "ENT")

    def test_test_bases_are_marked_and_count_like_others(self):
        for name, number in {
            "BKQ-LGRP1-CHN 11.0.0.107BETA(SP6)": (11, 0, 0, 107, 6),
            "VER-LGRPG1-CHN 9.0.0.122BETA": (9, 0, 0, 122),
            "BKQ-LGRP1-CHN 11.0.0.109(SP3log)": (11, 0, 0, 109, 3),
            "ELI-LGRP1-CHN 9.0.0.157(log)": (9, 0, 0, 157),
            "VES-LGRPG1-CHN 9.0.0.122BETA(SP1log)": (9, 0, 0, 122, 1),
            "FNE-LGRP1-CHN 6.1.0.120M(log)": (6, 1, 0, 120),
            "TNA-LGRP1-CHN 6.0.1.50M(SP10)": (6, 0, 1, 50, 10),
        }.items():
            with self.subTest(name=name):
                family, group, market = name.partition(" ")[0].split("-")
                self.assertEqual(parse(name), Base(family, group, market, number, name, test=True))
        for name in "BKQ-LGRP1-CHN 11.0.0.109", "BKQ-LGRP1-CHN 11.0.0.109(SP3)":
            with self.subTest(name=name):
                self.assertFalse(parse(name).test)

    def test_cust(self):
        text = "LGE-AN00-CUST 9.0.0.230(CHNC00)"
        self.assertEqual(parse(text), Cust("LGE-AN00", (9, 0, 0, 230), "CHNC00", text))

    def test_preload(self):
        text = "ALI-N21-PRELOAD 9.0.0.1(C430R2)"
        self.assertEqual(parse(text), Preload("ALI-N21", (9, 0, 0, 1), "C430", "R2", text))

    def test_a_whole_package_has_the_names_of_its_parts(self):
        cust, preload = "REA-AN00-CUST 7.1.0.185(C00)", "REA-AN00-PRELOAD 7.1.0.2(C00R4)"
        for base in "REA-LGRP1-CHN 7.1.0.196", "VER-LGRP1-CHN 7.2.0.125(SP30log)":
            with self.subTest(base=base):
                both = f"{base} + {cust}"
                self.assertEqual(parse(both), Whole(parse(base), parse(cust), None, both))
                text = f"{both} + {preload}"
                self.assertEqual(parse(text), Whole(parse(base), parse(cust), parse(preload), text))

    def test_cust_number_compares_with_base_number(self):
        cust = parse("MTN-AN80-CUST 10.0.0.175(C00)")
        self.assertLessEqual(cust.number, parse("MTN-LGRP7-CHN 10.0.0.175(SP1)").number)
        self.assertGreater(cust.number, parse("MTN-LGRP7-CHN 10.0.0.170").number)

    def test_other_names_are_no_firmware(self):
        base, cust = "MTN-LGRP7-CHN 10.0.0.175", "MTN-AN80-CUST 10.0.0.175(C00)"
        preload = "MTN-AN80-PRELOAD 10.0.0.1(C00R103)"
        for text in (
            "",
            "MAGICVL-SM8650-NPU-1B-CM-RSC 2.0.0.4",
            "LightUpdate-OTA 26.8.0.116",
            f"{base}\n",
            f"{base}()",
            f"{base} + ",
            f"{base} + {base}",
            f"{cust} + {base}",
            f"{base} + {preload}",
            f"{base} + {cust} + ",
            f"{base} + {cust} + {cust}",
            f"{base} + {cust} + {preload} + {preload}",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse(text))


class RegionTest(unittest.TestCase):
    def test_market_prefix_is_dropped(self):
        for tag, code in {"C431": "C431", "CHNC00": "C00", "CNC00": "C00", "LAMC25": "C25"}.items():
            with self.subTest(tag=tag):
                self.assertEqual(region(tag), code)
                self.assertEqual(prefix(tag) + code, tag)

    def test_the_tag_tells_whom_a_firmware_is_for(self):
        for kind, tags in {
            RETAIL: ("C00", "C431", "CHNC00", "CNC01", "LAMC25"),
            DEMO: ("C735", "CNC735", "DEMC819", "DEMC891", "DEMC999"),
            COMPANY: ("ENTC217", "ENTC185", "GDAC01", "JSFC01"),
        }.items():
            for tag in tags:
                with self.subTest(tag=tag):
                    self.assertEqual(edition(tag), kind)


class SplitBuildTest(unittest.TestCase):
    def test_plain_build(self):
        self.assertEqual(
            split_build("PTP-N49 11.0.0.129(C431E5R1P2)"), ("11.0.0.129", "C431E5R1P2")
        )

    def test_service_pack_belongs_to_the_version(self):
        self.assertEqual(
            split_build("LGE-AN00 9.0.0.220(SP3CHNC00E220R7P9)"),
            ("9.0.0.220(SP3)", "CHNC00E220R7P9"),
        )

    def test_the_marks_of_a_test_build_belong_to_the_version(self):
        for target, parts in {
            "BKQ-AN00 11.0.0.107BETA(SP6C00E107R101P1)": ("11.0.0.107BETA(SP6)", "C00E107R101P1"),
            "BKQ-AN00 11.0.0.109(SP3C00E109R101P1log)": ("11.0.0.109(SP3log)", "C00E109R101P1"),
            "ELI-AN00 9.0.0.157(C00E157R103P4log)": ("9.0.0.157(log)", "C00E157R103P4"),
            "VER-AN10 9.0.0.122BETA(CHNC00E122R3P2)": ("9.0.0.122BETA", "CHNC00E122R3P2"),
        }.items():
            with self.subTest(target=target):
                self.assertEqual(split_build(target), parts)

    def test_anything_else_is_an_error(self):
        with self.assertRaises(ValueError):
            split_build("PTP-N49")


class ComposeTest(unittest.TestCase):
    def test_the_parts_count_with_their_last_number(self):
        state = State(
            "PTP-LGRP2-OVS 10.0.0.166",
            "PTP-N49-CUST 10.0.0.7(C185)",
            "PTP-N49-PRELOAD 10.0.0.3(C185R3)",
        )
        self.assertEqual(compose(state), ("10.0.0.166", "C185E7R3P3"))

    def test_the_result_is_what_the_build_name_of_honor_splits_into(self):
        for base, build in {
            "11.0.0.112(SP6)": "MTN-AN80 11.0.0.112(SP6CHNC00E109R103P1)",
            "11.0.0.107BETA(SP6)": "MTN-AN80 11.0.0.107BETA(SP6CHNC00E109R103P1)",
            "11.0.0.109(SP3log)": "MTN-AN80 11.0.0.109(SP3CHNC00E109R103P1log)",
            "11.0.0.109(log)": "MTN-AN80 11.0.0.109(CHNC00E109R103P1log)",
        }.items():
            with self.subTest(base=base):
                cust, preload = "11.0.0.109(CHNC00)", "11.0.0.1(CHNC00R103)"
                state = State(
                    f"MTN-LGRP7-CHN {base}", f"MTN-AN80-CUST {cust}", f"MTN-AN80-PRELOAD {preload}"
                )
                self.assertEqual(compose(state), split_build(build))


if __name__ == "__main__":
    unittest.main()
