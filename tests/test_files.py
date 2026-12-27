import tempfile
import unittest
from pathlib import Path

from honorfw import files


class WriteTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name, "lanes.json")

    def test_the_new_text_replaces_the_old_file(self):
        self.path.write_text("a much longer text from before")
        files.write(str(self.path), "né\n")
        self.assertEqual(self.path.read_bytes(), "né\n".encode())
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_a_failure_leaves_the_old_file_and_no_draft(self):
        self.path.write_text("old")
        with self.assertRaises(UnicodeEncodeError):
            files.write(self.path, "good start, then \ud800")
        self.assertEqual(self.path.read_text(), "old")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
