import hashlib
import io
import json
import math
import os
import re
import signal
import stat
import subprocess
import tempfile
import unittest
import zipfile
from collections import Counter, defaultdict
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import astuple, replace
from pathlib import Path
from unittest import mock

from honorfw import catalog, cli, match, stock, update
from honorfw.api import KeysRefused, Offer, Refusal, State
from honorfw.catalog import Known
from honorfw.cdn import file_url
from honorfw.history import History
from honorfw.http import GaveUp, Reply, Unanswered
from honorfw.match import Lane, Record
from tests.helpers import FakeServer
from tests.test_payload import RAW, Firmware, image, properties


def build(model: str, label: str, variant: str) -> dict:
    return {"model": model, "label": label, "variant": variant}


def phone(name: str, *regions: tuple[str, str, list[dict]]) -> dict:
    return {
        "name": name,
        "regions": [
            {"code": code, "name": place, "builds": found} for code, place, found in regions
        ],
    }


CATALOG = {
    "series": [
        {
            "name": "Magic",
            "models": [
                phone(
                    "Magic7 Pro",
                    ("C431", "Europe", [build("PTP-N49", "PTP-N49", v) for v in ("R2", "R103")]),
                    ("C69", "Mexico, Telcel", [build("PTP-N19", "PTP-N49", "R1")]),
                ),
                phone(
                    "Magic4 Pro",
                    ("C185", "Africa", [build(m, "LGE-NX9", "R2") for m in ("LGE-N49", "LGE-N19")]),
                ),
                phone(
                    "Magic3 Pro",
                    ("CHNC00", "China", [build("ELZ-AN10", "ELZ-AN10", "R6")]),
                    ("C00", "China", [build("ELZ-AN10", "ELZ-AN10", "R7")]),
                    ("CHNC01", "China Mobile", [build("ELZ-AN10", "ELZ-AN10", "R6")]),
                    ("CNC01", "China Mobile", [build("ELZ-AN10", "ELZ-AN10", "R6")]),
                    ("LAMC25", "Claro", [build("ELZ-AN10", "ELZ-AN10", "R8")]),
                ),
            ],
        },
        {
            "name": "X",
            "models": [
                phone("X70 Refresh", ("C00", "China", [build("MTN-AN00X", "MTN-AN00", "R103")])),
                phone("X70", ("C00", "China", [build("MTN-AN00", "MTN-AN00", "R103")])),
                phone(
                    "X80",
                    ("C00", "China", [build("XEA-AN00", "XEA-AN00", "R101")]),
                    ("DEMC819", "Worldwide, demo unit", [build("XEA-AN00", "XEA-AN00", "R101")]),
                    ("GDAC01", "China, GoTone", [build("XEA-AN00", "XEA-AN00", "R201")]),
                ),
            ],
        },
    ]
}


class ChooseTest(unittest.TestCase):
    def choose(self, model: str, region: str, variant: str | None = None) -> tuple[str, str, str]:
        self.notes = io.StringIO()
        with redirect_stderr(self.notes):
            name, place, found = cli.choose(CATALOG, model, region, variant)
        return name, place["code"], found["model"], found["variant"]

    def test_the_first_build_is_the_usual_one_and_the_others_are_named(self):
        self.assertEqual(self.choose("ptp-n49", "c431"), ("Magic7 Pro", "C431", "PTP-N49", "R2"))
        self.assertIn("--variant R103", self.notes.getvalue())

    def test_a_variant_can_be_chosen(self):
        chosen = self.choose("PTP-N49", "C431", "r103")
        self.assertEqual(chosen, ("Magic7 Pro", "C431", "PTP-N49", "R103"))
        self.assertEqual(self.notes.getvalue(), "")

    def test_the_printed_number_finds_the_firmware_model(self):
        self.assertEqual(self.choose("PTP-N49", "C69"), ("Magic7 Pro", "C69", "PTP-N19", "R1"))

    def test_a_full_tag_or_an_unambiguous_code_finds_the_region(self):
        for typed, tag in {
            "chnc00": "CHNC00",
            "CNC01": "CNC01",
            "lamc25": "LAMC25",
            "C25": "LAMC25",
        }.items():
            with self.subTest(typed):
                self.assertEqual(self.choose("ELZ-AN10", typed)[1], tag)
                self.assertEqual(self.notes.getvalue(), "")

    def test_the_number_in_a_company_code_is_no_region(self):
        self.assertEqual(self.choose("XEA-AN00", "gdac01")[1], "GDAC01")
        with self.assertRaisesRegex(cli.Failure, "does not come with C01"):
            self.choose("XEA-AN00", "C01")

    def test_a_demo_unit_goes_by_its_bare_code_too(self):
        self.assertEqual(self.choose("XEA-AN00", "C819")[1], "DEMC819")

    def test_an_ambiguous_code_is_answered_with_the_choices(self):
        with self.assertRaisesRegex(
            cli.Failure, r"CHNC01 \(China Mobile\), CNC01 \(China Mobile\)"
        ):
            self.choose("ELZ-AN10", "C01")

    def test_a_tag_that_others_contain_comes_with_a_warning(self):
        self.assertEqual(self.choose("ELZ-AN10", "C00"), ("Magic3 Pro", "C00", "ELZ-AN10", "R7"))
        self.assertIn("also exists with CHNC00, which needs other firmware", self.notes.getvalue())

    def test_a_printed_number_with_several_firmware_models_is_not_guessed(self):
        with self.assertRaisesRegex(cli.Failure, r"LGE-N49 \(Magic4 Pro\), LGE-N19 \(Magic4 Pro\)"):
            self.choose("LGE-NX9", "C185")

    def test_a_firmware_model_wins_but_other_phones_with_that_number_are_named(self):
        self.assertEqual(self.choose("MTN-AN00", "C00"), ("X70", "C00", "MTN-AN00", "R103"))
        self.assertIn("MTN-AN00X (X70 Refresh)", self.notes.getvalue())

    def test_what_does_not_exist_is_answered_with_what_does(self):
        for arguments, answer in {
            ("PTP-N49", "C185"): r"not come with C185, only with these regions: C431 \(Europe\), ",
            ("PTP-N49", "CNC431"): r"not come with CNC431, only with these regions: C431 \(Europe",
            ("PTP-N49", ""): r"PTP-N49 comes with these regions: C431 \(Europe\), C69 \(Mexico, ",
            ("PTP-N49", "C431", "R9"): "variants: R2, R103",
            ("PTP", "C431"): "no firmware for PTP. All phones are listed at https://",
        }.items():
            with self.subTest(arguments), self.assertRaisesRegex(cli.Failure, answer):
                self.choose(*arguments)


class ChooseVersionTest(unittest.TestCase):
    """The same with a list that has several versions, the newest first."""

    LIST = {
        "series": [
            {
                "name": "Magic",
                "models": [
                    phone(
                        "Magic7 Pro",
                        (
                            "C431",
                            "Europe",
                            [
                                build("PTP-N49", "PTP-N49", variant) | {"version": version}
                                for version, variants in (
                                    ("11.0.0.129", ("R2", "R103")),
                                    ("11.0.0.107BETA(SP6)", ("R103",)),
                                    ("10.0.0.162(SP5)", ("R2",)),
                                    ("10.0.0.162(SP2)", ("R103", "R2")),
                                    ("10.0.0.160(SP1)", ("R2",)),
                                    ("10.0.0.160", ("R2",)),
                                )
                                for variant in variants
                            ],
                        ),
                    )
                ],
            }
        ]
    }

    def choose(self, version: str | None, variant: str | None = None) -> tuple[str, str]:
        self.notes = io.StringIO()
        with redirect_stderr(self.notes):
            _, _, found = cli.choose(self.LIST, "PTP-N49", "C431", variant, version)
        return found["version"], found["variant"]

    def test_the_newest_version_of_a_variant_counts(self):
        self.assertEqual(self.choose(None), ("11.0.0.129", "R2"))
        self.assertEqual(self.choose(None, "R103"), ("11.0.0.129", "R103"))

    def test_a_version_is_found_in_every_spelling(self):
        for typed, version in {
            "11.0.0.129": "11.0.0.129",
            "10.0.0.162(SP2)": "10.0.0.162(SP2)",
            "10.0.0.162SP2": "10.0.0.162(SP2)",
            "10.0.0.162(sp5)": "10.0.0.162(SP5)",
            "11.0.0.107betasp6": "11.0.0.107BETA(SP6)",
        }.items():
            with self.subTest(typed):
                self.assertEqual(self.choose(typed)[0], version)

    def test_the_version_without_a_service_pack_wins(self):
        self.assertEqual(self.choose("10.0.0.160")[0], "10.0.0.160")

    def test_a_number_that_only_exists_with_service_packs_is_not_guessed(self):
        for typed, names in {
            "10.0.0.162": r"10.0.0.162\(SP5\), 10.0.0.162\(SP2\)",
            "11.0.0.107": r"11.0.0.107BETA\(SP6\)",
        }.items():
            with self.subTest(typed), self.assertRaisesRegex(cli.Failure, f"only comes as {names}"):
                self.choose(typed)

    def test_a_version_that_does_not_exist_is_answered_with_how_to_list_them(self):
        for typed in "10.0.0.16", "11.0.0.129SP1", "R103":
            answer = f"no {typed} for PTP-N49 C431. .*honorfw versions PTP-N49 C431"
            with self.subTest(typed), self.assertRaisesRegex(cli.Failure, answer):
                self.choose(typed)

    def test_builds_that_only_differ_in_the_cust_go_by_their_whole_code(self):
        entries = [
            build("PTP-N49", "PTP-N49", code[-4:-2]) | {"version": "9.0.0.1", "build": code}
            for code in ("C431E3R2P1", "C431E2R2P1", "C431E3R1P1")
        ]
        lists = {
            "series": [
                {"name": "Magic", "models": [phone("Magic7 Pro", ("C431", "Europe", entries))]}
            ]
        }
        with mock.patch.object(self, "LIST", lists):
            for variant, code in (None, "C431E3R2P1"), ("c431e2r2p1", "C431E2R2P1"):
                with redirect_stderr(io.StringIO()) as notes:
                    _, _, found = cli.choose(lists, "PTP-N49", "C431", variant, "9.0.0.1")
                self.assertEqual(found["build"], code)
                self.assertEqual("add --variant C431E2R2P1 or" in notes.getvalue(), not variant)
            with self.assertRaisesRegex(cli.Failure, "variants: C431E3R2P1, C431E2R2P1, C431E3"):
                self.choose("9.0.0.1", "R2")
            # Among all versions the first build of a variant is meant
            self.assertEqual(self.choose(None, "R2"), ("9.0.0.1", "R2"))

    def test_version_and_variant_can_both_be_chosen(self):
        self.assertEqual(self.choose("10.0.0.162SP2"), ("10.0.0.162(SP2)", "R103"))
        self.assertIn("this is preload R103. For another, add --variant R2", self.notes.getvalue())
        self.assertEqual(self.choose("10.0.0.162SP2", "r2"), ("10.0.0.162(SP2)", "R2"))
        self.assertEqual(self.notes.getvalue(), "")
        with self.assertRaisesRegex(cli.Failure, "10.0.0.162SP5 comes with .* variants: R2$"):
            self.choose("10.0.0.162SP5", "R103")


class MainTest(unittest.TestCase):
    def run_cli(self, *arguments: str, problem: Exception | None = None) -> tuple[int, str]:
        output = io.StringIO()
        with (
            mock.patch.object(cli, "_inspect", side_effect=problem),
            redirect_stderr(output),
            redirect_stdout(output),
        ):
            try:
                code = cli.main(list(arguments))
            except SystemExit as stop:
                code = stop.code
        return code, output.getvalue()

    def test_exit_codes(self):
        for problem, code in {
            None: 0,
            cli.Failure("no such thing"): 1,
            FileNotFoundError(2, "No such file", "x.zip"): 1,
            KeysRefused(): 1,
            Unanswered("timeout"): 3,
            KeyboardInterrupt(): 130,
        }.items():
            with self.subTest(problem=problem):
                self.assertEqual(self.run_cli("inspect", "1", problem=problem)[0], code)

    def test_a_failure_is_one_line(self):
        _, output = self.run_cli("inspect", "1", problem=cli.Failure("no such thing"))
        self.assertEqual(output, "honorfw: no such thing\n")

    def test_refused_keys_name_the_secrets_as_an_error_of_the_workflow(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            _, output = self.run_cli("inspect", "1", problem=KeysRefused())
        self.assertTrue(output.startswith("::error::"))
        self.assertEqual(output.count("\n"), 1)
        for secret in "HONOR_DEVICE_CERTIFICATE", "HONOR_KEY_ATTESTATION", "HONOR_DEVICE_ID":
            self.assertIn(secret, output)

    def test_wrong_usage(self):
        for arguments in (
            [],
            ["download"],
            ["versions"],
            ["check"],
            ["check", "PTP-N49", "C431", "--adb"],
            ["check", "--adb", "--variant", "R103"],
            ["extract-pki"],
            ["extract-pki", "oeminfo.img", "--adb"],
        ):
            with self.subTest(arguments):
                code, output = self.run_cli(*arguments)
                self.assertEqual(code, 2)
                self.assertIn("usage: honorfw", output)


class InTemporaryFolder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(folder.name)


class CommandTest(InTemporaryFolder):
    """Each command from its arguments to its output, with HONOR's side replaced."""

    STATE = State(
        "PTP-LGRP2-OVS 11.0.0.129",
        "PTP-N49-CUST 11.0.0.5(C431)",
        "PTP-N49-PRELOAD 11.0.0.2(C431R2)",
    )
    OFFER = Offer(STATE, (1, 2, 3), "PTP-N49 11.0.0.129(C431E5R2P1)")

    def setUp(self):
        super().setUp()
        release = properties(os_version="17", security_patch="2026-11-01")
        self.boot = image(2)
        self.firmware = (
            Firmware()
            .add("boot", self.boot, (RAW, [(0, 2)]))
            .add("vbmeta_system", release, (RAW, [(0, 1)]))
            .zip()
        )
        self.server = FakeServer({})
        contents = zip((1, 2, 3), catalog.ROLES, (self.firmware, b"cust", b"preload"))
        self.files = {str(n): self.server.add_package(n, role, data) for n, role, data in contents}
        for target, replacement in {
            "honorfw.cli.Client": lambda rate=6.0: self.server if rate > 2 else "slow client",
            "honorfw.cli.UpdateServer": self.update_server,
            "honorfw.pki.load": lambda: "keys",
            "shutil.which": lambda name: None,
        }.items():
            patch = mock.patch(target, replacement)
            patch.start()
            self.addCleanup(patch.stop)
        for stop in signal.SIGINT, signal.SIGTERM, signal.SIGHUP:
            self.addCleanup(signal.signal, stop, signal.getsignal(stop))

    def update_server(self, client: object, keys: str) -> "CommandTest":
        self.assertEqual((client, keys), ("slow client", "keys"))
        return self

    def recovery(self, model: str, vendor_country: str, state: State) -> Offer | Refusal:
        return self.answer

    def publish(
        self,
        ids: tuple[int, int, int | None] = OFFER.ids,
        older: dict[catalog.Place, list[Known]] | None = None,
    ) -> dict:
        """Put a page online the way the weekly run makes it, with the build on offer and older
        ones. Returns its catalog."""
        phones = catalog.Devices(
            [
                {"name": "Magic7 Pro", "series": "Magic", "models": {"PTP-N49": "PTP-N49"}},
                {"name": "Magic7 RSR", "series": "Magic", "models": {"PTP-N49P": "PTP-N49"}},
            ]
        )
        record = Record(self.OFFER.build, ids, self.OFFER.state)
        known = {("PTP-N49", "C431", "R2"): [stock.offered(record)]} | (older or {})
        packages = catalog.Packages(self.server, {})
        with redirect_stdout(io.StringIO()):
            made, _ = catalog.publish(known, phones, packages, Counter(), defaultdict(list))
        for path in Path("docs/data").rglob("*.json"):
            address = f"{cli.PAGE}data/{path.relative_to('docs/data')}"
            self.server.files[address] = path.read_bytes()
        return made

    def run_cli(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = cli.main(list(arguments))
        return code, output.getvalue()

    def test_download(self):
        published = self.publish()
        self.assertEqual(published["files"], self.files)
        code, output = self.run_cli("download", "PTP-N49", "C431", "-o", "here")
        self.assertEqual(code, 0, output)
        self.assertIn("HONOR Magic7 Pro (Europe)", output)
        self.assertIn("Android 17, security patch 2026-11-01", output)
        folder = Path("here/PTP-N49_11.0.0.129_C431E5R2P1")
        self.assertEqual(
            {path.name: path.read_bytes() for path in folder.iterdir()},
            {
                "update_full_base.zip": self.firmware,
                "update_full_cust.zip": b"cust",
                "update_full_preload.zip": b"preload",
            },
        )

    def test_download_for_a_phone_without_a_released_preload(self):
        self.publish(ids=(1, 2, None))
        code, output = self.run_cli("download", "PTP-N49", "C431", "-o", "here")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count("HONOR has not released a preload for this phone"), 1)
        [folder] = Path("here").iterdir()
        names = sorted(path.name for path in folder.iterdir())
        self.assertEqual(names, ["update_full_base.zip", "update_full_cust.zip"])

    # Older builds, all in the same packages
    OLDER = {
        ("PTP-N49", "C431", "R103"): [
            Known("10.0.0.162(SP2)", "C431E10R103P3", [[1], [2], [3]]),
        ],
        ("PTP-N49", "C431", "R2"): [
            Known("11.0.0.129", "C431E5R2P1", [[1], [2], [3]], offered=True),
            Known("10.0.0.162(SP2)", "C431E10R2P3", [[1], [2], [3]]),
            Known("7.1.0.196", "C431E185R2P2", [[1]]),
        ],
        ("PTP-N49", "C185", "R3"): [Known("11.0.0.140", "C185E3R3P2", [[1], [2], [3]])],
    }

    def test_versions(self):
        self.publish(older=self.OLDER)
        code, output = self.run_cli("versions", "ptp-n49", "c431")
        self.assertEqual(code, 0, output)
        self.assertEqual(
            output,
            "HONOR Magic7 Pro (Europe)\n"
            "11.0.0.129       C431E5R2P1     2026-11-27  Android 17, security patch 2026-11-01\n"
            "10.0.0.162(SP2)  C431E10R2P3    2026-11-27  Android 17, security patch 2026-11-01\n"
            "10.0.0.162(SP2)  C431E10R103P3  2026-11-27  Android 17, security patch 2026-11-01\n"
            "7.1.0.196        C431E185R2P2   2026-11-27  Android 17, security patch 2026-11-01\n",
        )

    def test_versions_without_a_region_names_the_regions(self):
        self.publish(older=self.OLDER)
        code, output = self.run_cli("versions", "PTP-N49")
        self.assertEqual(code, 1)
        self.assertIn("comes with these regions: C431 (Europe), C185 (Middle East", output)

    def test_a_number_on_several_phones_finds_the_lists_of_all(self):
        other = {("PTP-N49P", "C721", "R2"): [Known("11.0.0.1", "C721E1R2P1", [[1], [2], [3]])]}
        self.publish(older=other)
        for region, name in ("C431", "Magic7 Pro (Europe)"), ("C721", "Magic7 RSR (Worldwide"):
            code, output = self.run_cli("versions", "PTP-N49", region)
            self.assertEqual(code, 0, output)
            self.assertTrue(output.startswith(f"HONOR {name}"), output)

    # A phone with a firmware of its own and the number of the first one printed on it
    ANOTHER = {("PTP-N49P", "C431", "R2"): [Known("11.0.0.140", "C431E6R2P1", [[1], [2], [3]])]}

    def test_only_the_lists_of_the_phone_are_loaded(self):
        self.publish(older=self.ANOTHER)
        del self.server.files[f"{cli.PAGE}data/phones/magic7-pro.json"]
        code, output = self.run_cli("versions", "PTP-N49P", "C431")
        self.assertEqual(code, 0, output)
        self.assertTrue(output.startswith("HONOR Magic7 RSR (Europe)\n11.0.0.140"), output)

    def test_a_firmware_model_only_comes_with_its_own_versions(self):
        self.publish(older=self.ANOTHER)
        code, output = self.run_cli("versions", "PTP-N49", "C431")
        self.assertEqual(code, 0, output)
        self.assertIn("printed on phones with other firmware: PTP-N49P (Magic7 RSR)", output)
        self.assertEqual(re.findall(r"^[\d.]+", output, re.MULTILINE), ["11.0.0.129"])

    def test_versions_of_an_unknown_phone(self):
        self.publish()
        code, output = self.run_cli("versions", "ABC-N49", "C431")
        self.assertEqual(code, 1)
        self.assertIn("no firmware for ABC-N49. All phones are listed at https://", output)

    def test_download_an_older_version(self):
        self.publish(older=self.OLDER)
        arguments = "download", "PTP-N49", "C431", "-o", "here", "--version"
        code, output = self.run_cli(*arguments, "10.0.0.162sp2", "--variant", "R103")
        self.assertEqual(code, 0, output)
        self.assertIn("PTP-N49 10.0.0.162(SP2) C431E10R103P3, Android 17", output)
        folder = Path("here/PTP-N49_10.0.0.162_SP2__C431E10R103P3")
        self.assertEqual(len(list(folder.iterdir())), 3)
        code, output = self.run_cli(*arguments, "10.0.0.162")
        self.assertEqual(code, 1)
        self.assertIn("10.0.0.162 only comes as 10.0.0.162(SP2). Brackets can", output)

    def test_a_test_build_is_only_downloaded_by_its_version(self):
        test = Known("11.0.0.107BETA(SP6)", "C185E5R2P1", [[1], [2], [3]])
        self.publish(older={("PTP-N49", "C185", "R2"): [test]})
        arguments = "download", "PTP-N49", "C185", "-o", "here"
        code, output = self.run_cli(*arguments)
        self.assertEqual(code, 1)
        self.assertIn("does not come with C185, only with these regions: C431 (Europe)", output)
        code, output = self.run_cli(*arguments, "--version", "11.0.0.107BETASP6")
        self.assertEqual(code, 0, output)

    def test_download_a_whole_package(self):
        self.publish(older=self.OLDER)
        code, output = self.run_cli(
            "download", "PTP-N49", "C431", "--version", "7.1.0.196", "-o", "here"
        )
        self.assertEqual(code, 0, output)
        self.assertNotIn("Note", output)
        [folder] = Path("here").iterdir()
        self.assertEqual([path.name for path in folder.iterdir()], ["update_full_base.zip"])

    def test_only_a_version_needs_the_lists(self):
        self.publish()
        for address in [address for address in self.server.files if "data/phones" in address]:
            del self.server.files[address]
        arguments = "download", "PTP-N49", "C431", "-o", "here"
        self.assertEqual(self.run_cli(*arguments)[0], 0)
        for command in [*arguments, "--version", "11.0.0.129"], ["versions", "PTP-N49", "C431"]:
            code, output = self.run_cli(*command)
            self.assertEqual(code, 1)
            self.assertRegex(output, r"list of firmware is missing from .+/data/phones.json\n$")

    def test_download_keeps_to_its_folder_and_names_removed_files(self):
        published = self.publish()
        published["files"]["2"][0] = "../../update_full_cust.zip"
        self.server.files[file_url(2, "../../update_full_cust.zip")] = b"cust"
        self.server.files[f"{cli.PAGE}data/catalog.json"] = json.dumps(published).encode()
        del self.server.files[file_url(3, "update_full_preload.zip")]
        code, output = self.run_cli("download", "PTP-N49", "C431", "-o", "here/there")
        self.assertEqual(code, 1)
        self.assertIn("HONOR has removed https://", output)
        self.assertEqual({path.name for path in Path().iterdir()}, {"docs", "here"})
        self.assertEqual([path.name for path in Path("here").iterdir()], ["there"])

    def test_inspect_a_file_and_a_package(self):
        Path("base.zip").write_bytes(self.firmware)
        for source in "base.zip", "1", "v1":
            with self.subTest(source):
                code, output = self.run_cli("inspect", source)
                self.assertEqual(code, 0, output)
                self.assertIn("Android: 17, security patch 2026-11-01", output)
                self.assertRegex(output, r"boot +8\.2 KB")

    def test_inspect_an_incremental_package(self):
        with (
            zipfile.ZipFile(io.BytesIO(self.firmware)) as full,
            zipfile.ZipFile("update.zip", "w") as archive,
        ):
            archive.writestr("META-INF/com/android/metadata", "ota-type=AB\npre-build=older\n")
            archive.writestr("payload.bin", full.read("payload.bin"))
        with mock.patch.object(cli, "android_release", side_effect=ValueError("only changes")):
            code, output = self.run_cli("inspect", "update.zip")
        self.assertEqual(code, 0, output)
        self.assertIn("Type: changes to an older version", output)
        self.assertRegex(output, "boot +8")

    def test_extract_all_or_some_partitions(self):
        Path("base.zip").write_bytes(self.firmware)
        self.assertEqual(self.run_cli("extract", "1", "--parts", "boot", "-o", "some")[0], 0)
        self.assertEqual(Path("some/boot.img").read_bytes(), self.boot)
        self.assertEqual(self.run_cli("extract", "base.zip")[0], 0)
        names = sorted(path.name for path in Path("extracted").iterdir())
        self.assertEqual(names, ["boot.img", "vbmeta_system.img"])
        code, output = self.run_cli("extract", "base.zip", "--parts", "boot,nope")
        self.assertEqual(code, 1)
        self.assertIn("no partition nope. There are: boot, vbmeta_system", output)

    def test_a_partition_name_cannot_lead_out_of_the_folder(self):
        hostile = Firmware().add("../../vm", self.boot, (RAW, [(0, 2)])).zip()
        Path("base.zip").write_bytes(hostile)
        self.assertEqual(self.run_cli("extract", "base.zip", "-o", "here/there")[0], 0)
        found = [str(path) for path in Path().rglob("*.img")]
        self.assertEqual(found, ["here/there/vm.img"])

    def test_what_is_not_firmware_is_one_message(self):
        damaged = bytearray(self.firmware)
        damaged[damaged.index(self.boot)] ^= 1
        for name, content in {
            "cut.zip": self.firmware[:300],
            "damaged.zip": bytes(damaged),
            "text.zip": b"hello",
        }.items():
            with self.subTest(name):
                Path(name).write_bytes(content)
                code, output = self.run_cli("extract", name)
                self.assertEqual(code, 1)
                self.assertRegex(output, f"honorfw: {name} cannot be read: .+\n$")
        self.assertEqual(self.run_cli("extract", "nothing.zip")[0], 1)
        self.assertEqual(self.run_cli("extract", "99")[0], 1)

    def prepare_clone(self, older: dict[catalog.Place, list[Known]] | None = None) -> None:
        Path("data").mkdir()
        Path(update.PACKAGES).write_text("9\tXYZ-LGRP1-CHN 1.0.0.1\t\n")
        self.publish(older=older)
        lane = Lane("PTP-N49", "C431", "def/eea", "R2")
        record = Record(self.OFFER.build, self.OFFER.ids, self.OFFER.state)
        match.save(update.LANES, {lane: record})

    def test_check_prints_what_honor_offers_now(self):
        self.prepare_clone()
        self.answer = self.OFFER
        code, output = self.run_cli("check", "PTP-N49", "C431")
        self.assertEqual(code, 0, output)
        self.assertIn("the catalog lists this build already", output)
        self.assertIn("PTP-N49 11.0.0.129 C431E5R2P1, Android 17", output)
        self.assertEqual(output.count("https://update.hihonorcdn.com/"), 3)

    def test_check_for_a_phone_without_a_released_preload(self):
        self.prepare_clone()
        with mock.patch.object(match, "refresh") as refresh:
            refresh.return_value = Record(self.OFFER.build, (1, 2, None), self.OFFER.state)
            code, output = self.run_cli("check", "PTP-N49", "C431")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count("https://update.hihonorcdn.com/"), 2)
        self.assertIn("so the one on the phone stays", output)

    def test_check_does_not_pass_off_the_known_build_as_an_answer(self):
        self.prepare_clone()
        for self.answer in Refusal:
            with self.subTest(self.answer):
                code, output = self.run_cli("check", "PTP-N49", "C431")
                self.assertEqual(code, 1)
                self.assertIn("HONOR has no full firmware for a phone with PTP-LGRP2", output)

    def test_check_wants_data_of_one_and_the_same_run(self):
        self.prepare_clone()
        match.save(update.LANES, {})
        code, output = self.run_cli("check", "PTP-N49", "C431")
        self.assertEqual(code, 1)
        self.assertIn("do not match", output)

    def test_check_starts_from_an_older_build_if_the_variant_has_no_other(self):
        name = "10.0.0.162", "C431E10R1P3"
        self.prepare_clone(older={("PTP-N49", "C431", "R1"): [Known(*name, [[1], [2], [3]])]})
        self.answer = self.OFFER
        command = "check", "PTP-N49", "C431", "--variant", "R1"
        code, output = self.run_cli(*command)
        self.assertEqual(code, 1)
        self.assertIn("do not match", output)
        # Another phone can have a build with the same name
        lanes = {
            f"{family}-N49 C431 def/eea R1": {
                "known": [[f"{family}-LGRP2-OVS 10.0.0.162", "10.0.0.10", "10.0.0.3"]]
            }
            for family in ("BKQ", "PTP")
        }
        Path(update.BUILDS).write_text(json.dumps(lanes))
        with mock.patch.object(self, "recovery", side_effect=self.recovery) as recovery:
            code, output = self.run_cli(*command)
        self.assertEqual(code, 0, output)
        state = State(
            "PTP-LGRP2-OVS 10.0.0.162",
            "PTP-N49-CUST 10.0.0.10(C431)",
            "PTP-N49-PRELOAD 10.0.0.3(C431R1)",
        )
        self.assertEqual(recovery.call_args_list[0].args, ("PTP-N49", "def/eea", state))
        self.assertIn("PTP-N49 11.0.0.129 C431E5R2P1, Android 17", output)

    def test_check_asks_for_the_connected_phone_without_a_clone(self):
        older = replace(self.STATE, base="PTP-LGRP2-OVS 11.0.0.100")
        self.answer = self.OFFER
        for state, known in (self.STATE, True), (older, False):
            properties = "def/eea\n\n" + "".join(
                f"[ro.comp.hl.product_{part}_version]: [{version}]\n"
                for part, version in zip(catalog.ROLES, astuple(state))
            )
            with (
                self.subTest(state),
                mock.patch.object(cli, "_run_adb", return_value=properties.encode()),
            ):
                code, output = self.run_cli("check", "--adb")
                self.assertEqual(code, 0, output)
                self.assertEqual("the phone has this build already" in output, known)
                self.assertIn("PTP-N49 11.0.0.129 C431E5R2P1, Android 17", output)
                self.assertEqual(output.count("https://update.hihonorcdn.com/"), 3)

    def test_check_finds_a_package_that_honor_leaves_out_in_the_index_of_a_clone(self):
        self.answer = replace(self.OFFER, ids=(1, 2, None))
        lane = Lane("PTP-N49", "C431", "def/eea", "R2")
        phone = mock.patch.object(
            cli, "_connected_phone", return_value=(lane, Record(state=self.STATE))
        )
        with phone:
            code, output = self.run_cli("check", "--adb")
        self.assertEqual(code, 0, output)
        self.assertEqual(output.count("https://update.hihonorcdn.com/"), 2)
        self.assertIn("HONOR leaves out the preload, so the one on the phone stays", output)
        Path("data").mkdir()
        Path(update.PACKAGES).write_text(f"3\t{self.STATE.preload}\tdef/eea\n")
        with phone:
            code, output = self.run_cli("check", "--adb")
        self.assertEqual(code, 0, output)
        self.assertIn("/v3/f1/full/update_full_preload.zip", output)

    def test_check_does_not_ask_about_test_builds(self):
        self.prepare_clone()
        self.answer = self.OFFER
        newer = replace(self.STATE, cust="PTP-N49-CUST 11.0.0.6(C431)")
        names = (
            *astuple(self.STATE),
            "PTP-LGRP2-OVS 11.0.0.140(log)",
            newer.cust,
            f"PTP-LGRP2-OVS 11.0.0.140 + {newer.cust}",
        )
        lines = (f"{number}\t{name}\tdef/eea\n" for number, name in enumerate(names, 1))
        Path(update.PACKAGES).write_text("".join(lines))
        with mock.patch.object(self, "recovery", side_effect=self.recovery) as recovery:
            code, output = self.run_cli("check", "PTP-N49", "C431")
        self.assertEqual(code, 0, output)
        self.assertEqual({call.args[2] for call in recovery.call_args_list}, {self.STATE, newer})

    def test_a_catalog_that_is_not_json_is_one_message(self):
        self.prepare_clone()
        Path(catalog.CATALOG).write_text("<html>")
        self.server.files[f"{cli.PAGE}data/catalog.json"] = b"<html>"
        for arguments in ["download", "PTP-N49", "C431"], ["check", "PTP-N49", "C431"], ["update"]:
            with self.subTest(arguments):
                code, output = self.run_cli(*arguments)
                self.assertEqual(code, 1)
                self.assertRegex(output, r"^honorfw: .*data/catalog.json cannot be read: .+\n$")

    def test_check_and_update_need_a_clone(self):
        for arguments in ["check", "PTP-N49", "C431"], ["update"]:
            code, output = self.run_cli(*arguments)
            self.assertEqual(code, 1)
            self.assertIn("needs a clone", output)

    def test_update_prints_its_summary_and_adds_it_to_the_page_of_the_run(self):
        self.prepare_clone()
        Path("summary.md").write_text("before\n")
        with (
            mock.patch("honorfw.update.update", return_value="- 3 new packages"),
            mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "summary.md"}),
        ):
            self.assertEqual(self.run_cli("update"), (0, "- 3 new packages\n"))
        self.assertEqual(Path("summary.md").read_text(), "before\n- 3 new packages\n")

    def test_update_fails_after_its_summary_when_trouble_has_ended_the_search(self):
        """All is published, but no other run must start at once, and somebody should hear of it."""
        self.prepare_clone()
        for trouble, code, message in (
            (KeysRefused("expired"), 1, "HONOR refuses these keys"),
            (GaveUp("no answer to 500 questions in a row"), 3, "no answer to 500 questions"),
        ):

            def run(client: object, server: object, history: History, *others: object) -> str:
                history.trouble = trouble
                return "- 3 new packages"

            with self.subTest(trouble), mock.patch("honorfw.update.update", side_effect=run):
                found, output = self.run_cli("update")
                self.assertEqual((found, output.splitlines()[0]), (code, "- 3 new packages"))
                self.assertIn(message, output)

    def test_update_has_a_time_limit_for_older_builds_and_can_do_only_those(self):
        self.prepare_clone()
        for arguments, expected in (
            ([], (math.inf, False)),
            (["--minutes", "7", "--older"], (1000 + 7 * 60, True)),
        ):
            clock = mock.patch("time.monotonic", return_value=1000)
            with clock, mock.patch("honorfw.update.update", return_value="") as weekly:
                self.assertEqual(self.run_cli("update", *arguments), (0, "\n"))
            self.assertEqual(weekly.call_args.args[4:], expected)

    def test_update_reacts_to_every_way_of_being_stopped(self):
        self.prepare_clone()

        def stopped(*arguments: object) -> None:
            for stop in signal.SIGINT, signal.SIGTERM, signal.SIGHUP:
                self.assertIs(signal.getsignal(stop), signal.default_int_handler)
            raise KeyboardInterrupt

        signal.signal(signal.SIGINT, signal.SIG_IGN)
        with mock.patch("honorfw.update.update", side_effect=stopped):
            self.assertEqual(self.run_cli("update"), (130, "honorfw: stopped\n"))

    def test_update_fails_with_one_line_when_the_connection_is_lost(self):
        self.prepare_clone()
        with mock.patch("honorfw.update.update", side_effect=GaveUp("gave up after 20 attempts")):
            code, output = self.run_cli("update")
        self.assertEqual((code, output.count("\n")), (3, 1))
        self.assertIn("the connection was lost, the next run will go on; gave up", output)


class FetchTest(InTemporaryFolder):
    """The download without aria2c."""

    CONTENT = bytes(range(256)) * 8

    def setUp(self):
        super().setUp()
        self.client = mock.Mock()
        self.client.get.side_effect = lambda url, first, last: Reply(
            206, {}, self.CONTENT[first : last + 1]
        )
        for patch in (
            mock.patch("shutil.which", return_value=None),
            mock.patch.object(cli, "CHUNK", 1000),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.path, self.part = Path("base.zip"), Path("base.zip.part")

    def fetch(self) -> None:
        checksum = hashlib.sha256(self.CONTENT).hexdigest()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            cli.fetch(self.client, "https://host/base.zip", self.path, len(self.CONTENT), checksum)

    def test_a_download_continues_where_it_stopped(self):
        self.part.write_bytes(self.CONTENT[:1500])
        self.fetch()
        self.assertEqual(self.path.read_bytes(), self.CONTENT)
        self.assertFalse(self.part.exists())
        self.client.get.assert_called_once_with("https://host/base.zip", 1500, 2047)

    def test_a_complete_file_is_not_downloaded_again(self):
        self.path.write_bytes(self.CONTENT)
        self.fetch()
        self.client.get.assert_not_called()

    def test_aria2c_gets_folder_name_and_address(self):
        def aria2c(command: list[str]) -> mock.MagicMock:
            options = dict(part[2:].split("=", 1) for part in command if "=" in part)
            self.assertEqual((options["dir"], options["out"]), ("here", "base.zip.part"))
            self.assertEqual((command[0], command[-1]), ("aria2c", "https://host/base.zip"))
            self.assertIn("--continue", command)
            Path("here/base.zip.part").write_bytes(self.CONTENT)
            process = mock.MagicMock()
            process.__enter__.return_value.wait.return_value = 0
            return process

        Path("here").mkdir()
        self.path = Path("here/base.zip")
        with (
            mock.patch("shutil.which", return_value="/usr/bin/aria2c"),
            mock.patch("subprocess.Popen", side_effect=aria2c),
        ):
            self.fetch()
        self.assertEqual(self.path.read_bytes(), self.CONTENT)
        self.client.get.assert_not_called()

    def test_aria2c_trouble_is_explained(self):
        for code, message in {
            3: "HONOR has removed https://host/",
            7: "Run the command again",
        }.items():
            with (
                self.subTest(code),
                mock.patch("shutil.which", return_value="/usr/bin/aria2c"),
                mock.patch("subprocess.Popen") as popen,
                self.assertRaisesRegex(cli.Failure, message),
            ):
                popen.return_value.__enter__.return_value.wait.return_value = code
                self.fetch()

    def test_a_damaged_download_does_not_get_the_real_name(self):
        self.part.write_bytes(b"x" * 1500)
        with self.assertRaisesRegex(cli.Failure, "damaged"):
            self.fetch()
        self.assertEqual(list(Path().iterdir()), [])


class PhoneTest(InTemporaryFolder):
    GETPROP = (
        "[ro.product.model]: [PTP-N49]\r\n"
        "[ro.comp.hl.product_base_version]: [PTP-LGRP2-OVS 11.0.0.129]\r\n"
        "[ro.comp.hl.product_cust_version]: [PTP-N19-CUST 11.0.0.4(C69)]\r\n"
        "[ro.comp.hl.product_cust_version.real]: [PTP-N19-CUST 11.0.0.5(C69)]\r\n"
        "[ro.comp.hl.product_preload_version]: [PTP-N19-PRELOAD 11.0.0.2(C69R1)]\r\n"
    )

    def connected(self, output: str) -> tuple[Lane, Record]:
        with mock.patch.object(cli, "_adb", return_value=output):
            return cli._connected_phone()

    def test_lane_and_versions_of_the_connected_phone(self):
        lane = Lane("PTP-N19", "C69", "telcel/mx", "R1")
        state = State(
            "PTP-LGRP2-OVS 11.0.0.129",
            "PTP-N19-CUST 11.0.0.5(C69)",
            "PTP-N19-PRELOAD 11.0.0.2(C69R1)",
        )
        for output in (
            f"telcel/mx\r\n\r\n{self.GETPROP}",
            f"\r\n{self.GETPROP}[ro.boot.vendorcountry]: [telcel/mx]\r\n",
        ):
            with self.subTest(output):
                self.assertEqual(self.connected(output), (lane, Record(state=state)))

    def test_other_phones_are_turned_down(self):
        for output in "\n[ro.product.model]: [Pixel 9]\n", f"\n{self.GETPROP}":
            with self.subTest(output), self.assertRaises(cli.Failure):
                self.connected(output)

    def test_adb_trouble_is_explained(self):
        for outcome, message in {
            FileNotFoundError(): "adb is not installed",
            subprocess.TimeoutExpired("adb", 1): "does not answer",
            subprocess.CompletedProcess("adb", 1, b"", b"no devices found\n"): "no devices found$",
        }.items():
            with (
                self.subTest(message),
                mock.patch("subprocess.run", side_effect=[outcome]),
                self.assertRaisesRegex(cli.Failure, message),
            ):
                cli._adb("shell", "getprop")

    def test_an_incomplete_set_of_keys_is_refused(self):
        Path("oeminfo.img").write_bytes(b"")
        for source in "oeminfo.img", "--adb":
            with (
                self.subTest(source),
                mock.patch("honorfw.pki.extract", return_value={"key_attestation.txt": "two\n"}),
                mock.patch.object(cli, "_run_adb", return_value=b"SERIAL\n"),
                redirect_stderr(io.StringIO()) as output,
            ):
                self.assertEqual(cli.main(["extract-pki", source]), 1)
                self.assertIn("no complete set of keys", output.getvalue())
                self.assertFalse(Path("pki").exists())

    def test_keys_are_saved_for_the_owner_only(self):
        keys = {"device_certificate.txt": "one\n", "key_attestation.txt": "two\n"}
        Path("oeminfo.img").write_bytes(b"")
        Path("pki").mkdir()
        Path("pki/device_certificate.txt").write_text("old")
        Path("pki/device_certificate.txt").chmod(0o644)
        for source, saved in {
            "oeminfo.img": keys,
            "--adb": keys | {"device_id.txt": "SERIAL\n"},
        }.items():
            with (
                self.subTest(source),
                mock.patch("honorfw.pki.extract", side_effect=lambda image: dict(keys)),
                mock.patch.object(cli, "_run_adb", return_value=b"SERIAL\n"),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as notes,
            ):
                self.assertEqual(cli.main(["extract-pki", source]), 0)
                found = {path.name: path.read_text() for path in Path("pki").iterdir()}
                self.assertEqual(found, saved)
                for path in Path("pki").iterdir():
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual("device_id.txt" in notes.getvalue(), source != "--adb")


if __name__ == "__main__":
    unittest.main()
