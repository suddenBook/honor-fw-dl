import unittest

from honorfw.versions import (
    COMPANY,
    DEMO,
    RETAIL,
    Base,
    Cust,
    Preload,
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

    def test_cust(self):
        text = "LGE-AN00-CUST 9.0.0.230(CHNC00)"
        self.assertEqual(parse(text), Cust("LGE-AN00", (9, 0, 0, 230), "CHNC00", text))

    def test_preload(self):
        text = "ALI-N21-PRELOAD 9.0.0.1(C430R2)"
        self.assertEqual(parse(text), Preload("ALI-N21", (9, 0, 0, 1), "C430", "R2", text))

    def test_cust_number_compares_with_base_number(self):
        cust = parse("MTN-AN80-CUST 10.0.0.175(C00)")
        self.assertLessEqual(cust.number, parse("MTN-LGRP7-CHN 10.0.0.175(SP1)").number)
        self.assertGreater(cust.number, parse("MTN-LGRP7-CHN 10.0.0.170").number)

    def test_test_builds_and_other_packages_are_not_releases(self):
        for text in (
            "",
            "MTN-LGRP7-CHN 10.0.0.135(log)",
            "MTN-LGRP7-CHN 10.0.0.150(SP1log)",
            "BKQ-LGRP1-CHN 11.0.0.107BETA(SP6)",
            "PGT20-LGRPG1-CHN 9.0.0.118BETA",
            "TNA-LGRP1-CHN 6.0.1.50M(SP10)",
            "MAGICVL-SM8650-NPU-1B-CM-RSC 2.0.0.4",
            "LightUpdate-OTA 26.8.0.116",
            "MTN-LGRP7-CHN 10.0.0.175\n",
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

    def test_anything_else_is_an_error(self):
        with self.assertRaises(ValueError):
            split_build("PTP-N49")


if __name__ == "__main__":
    unittest.main()
