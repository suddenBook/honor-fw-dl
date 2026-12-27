import base64
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from honorfw import pki

ENVIRONMENT = {
    "HONOR_DEVICE_CERTIFICATE": "env-certificate",
    "HONOR_KEY_ATTESTATION": "env-attestation",
    "HONOR_DEVICE_ID": "env-id",
}


def certificate(content: bytes) -> str:
    return base64.b64encode(b"\xac\xed\x00\x05" + content).decode()


def record(number: int, text: str, age: int, header: int = 512) -> bytes:
    data = f"{len(text):04X}{text}".encode() + b"\0" * 8
    head = struct.pack("<8sIIIII", b"OEM_INFO", 8, number, 0, len(data), age)
    return head.ljust(header, b"\0") + data


def image(*blocks: bytes) -> bytes:
    return b"".join(block.ljust(8192, b"\0") for block in blocks)


class ExtractTest(unittest.TestCase):
    def test_both_records_become_files(self):
        first, second = certificate(b"certificate"), certificate(b"attestation")
        self.assertEqual(
            pki.extract(image(record(2601, first, 1), record(2603, second, 1))),
            {"device_certificate.txt": first + "\n", "key_attestation.txt": second + "\n"},
        )

    def test_the_record_with_the_highest_age_is_current(self):
        blocks = [record(2601, certificate(b"new"), 5), record(2601, certificate(b"old"), 3)]
        expected = {"device_certificate.txt": certificate(b"new") + "\n"}
        self.assertEqual(pki.extract(image(*blocks)), expected)
        self.assertEqual(pki.extract(image(*reversed(blocks))), expected)

    def test_record_in_a_shared_block_has_a_short_header(self):
        shared = b"\0" * 1024 + record(2601, certificate(b"x"), 1, header=64)
        self.assertEqual(list(pki.extract(shared)), ["device_certificate.txt"])

    def test_foreign_damaged_and_cut_off_records_are_ignored(self):
        good = record(2601, certificate(b"x"), 1)
        self.assertEqual(pki.extract(record(2602, certificate(b"x"), 1)), {})
        self.assertEqual(pki.extract(record(2601, "not Base64 at all", 1)), {})
        self.assertEqual(pki.extract(record(2601, base64.b64encode(b"other").decode(), 1)), {})
        self.assertEqual(pki.extract(good[:-20]), {})
        self.assertEqual(pki.extract(b"OEM_INFO"), {})


class LoadTest(unittest.TestCase):
    """Runs in an empty directory, so that no real credentials can get into a test."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        self.environment = mock.patch.dict(os.environ, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def write(self, *names: str) -> None:
        Path("pki").mkdir()
        for name in names:
            Path("pki", name).write_text(f"file-{name}\n")

    def test_files(self):
        self.write("device_certificate.txt", "key_attestation.txt", "device_id.txt")
        loaded = pki.load()
        self.assertEqual(loaded.device_certificate, "file-device_certificate.txt")
        self.assertEqual(loaded.key_attestation, "file-key_attestation.txt")
        self.assertEqual(loaded.device_id, "file-device_id.txt")

    def test_the_environment_comes_before_the_files(self):
        self.write("device_certificate.txt", "key_attestation.txt", "device_id.txt")
        os.environ.update(ENVIRONMENT)
        self.assertEqual(
            pki.load(), pki.Credentials("env-certificate", "env-attestation", "env-id")
        )

    def test_an_incomplete_set_is_never_completed_from_another_source(self):
        self.write("device_certificate.txt", "key_attestation.txt")
        os.environ["HONOR_DEVICE_ID"] = "env-id"
        self.assertIsNone(pki.load())

    def test_nothing_configured(self):
        self.assertIsNone(pki.load())

    def test_values_stay_out_of_the_repr(self):
        text = repr(pki.Credentials("secret-a", "secret-b", "secret-c"))
        self.assertNotIn("secret", text)


if __name__ == "__main__":
    unittest.main()
