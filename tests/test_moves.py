import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from Smart_File_Manager.logic import safe_copy_then_delete


class MoveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "output"
        self.output.mkdir()

    def source(self, folder, content):
        source = self.root / folder / "report.txt"
        source.parent.mkdir()
        source.write_bytes(content)
        return source

    def test_concurrent_same_name_copies_keep_every_payload(self):
        original = self.output / "report.txt"
        original.write_bytes(b"keep")
        sources = [self.source(f"input-{i}", bytes([i]) * 4) for i in range(4)]
        rendezvous = threading.Barrier(len(sources), timeout=5)
        copy2 = shutil.copy2

        def synchronized_copy(src, dest):
            rendezvous.wait()
            return copy2(src, dest)

        # Force concurrent copies after the old code has chosen its destination.
        with patch("shutil.copy2", side_effect=synchronized_copy):
            with ThreadPoolExecutor(max_workers=len(sources)) as executor:
                outputs = list(executor.map(lambda src: safe_copy_then_delete(src, self.output), sources))

        self.assertEqual(original.read_bytes(), b"keep")
        self.assertEqual({path.name for path in self.output.iterdir()},
                         {"report.txt", "report_1.txt", "report_2.txt", "report_3.txt", "report_4.txt"})
        for i, (source, output) in enumerate(zip(sources, outputs)):
            self.assertEqual(output.read_bytes(), bytes([i]) * 4)
            self.assertFalse(source.exists())

    def test_failed_copy_leaves_source_and_no_partial_destination(self):
        source = self.source("input", b"full payload")

        def fail_after_writing(src, dest):
            Path(dest).write_bytes(b"partial")
            raise OSError("copy interrupted")

        with patch("shutil.copy2", side_effect=fail_after_writing):
            with self.assertRaisesRegex(OSError, "copy interrupted"):
                safe_copy_then_delete(source, self.output)
        self.assertEqual(source.read_bytes(), b"full payload")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_directory_at_destination_name_is_not_used_as_copy_target(self):
        source = self.source("input", b"payload")
        occupied = self.output / "report.txt"
        occupied.mkdir()
        dest = safe_copy_then_delete(source, self.output)
        self.assertEqual(dest.name, "report_1.txt")
        self.assertEqual(dest.read_bytes(), b"payload")
        self.assertEqual(list(occupied.iterdir()), [])

    def test_size_mismatch_is_never_published(self):
        source = self.source("input", b"full payload")
        with patch("shutil.copy2", side_effect=lambda src, dest: Path(dest).write_bytes(b"short")):
            with self.assertRaisesRegex(RuntimeError, "Copy verification failed"):
                safe_copy_then_delete(source, self.output)
        self.assertEqual(source.read_bytes(), b"full payload")
        self.assertEqual(list(self.output.iterdir()), [])
