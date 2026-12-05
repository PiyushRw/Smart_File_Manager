import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from Smart_File_Manager import AppConfig, FileOrganizer


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Windows temp paths can use an 8.3 alias; the organizer resolves its paths.
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "input"
        self.output = self.source / "output"
        self.source.mkdir()
        self.config = AppConfig(scan_folders=[str(self.source)], output_folder=str(self.output),
                                db_path=str(self.root / "registry.pkl"), max_workers=1)

    def fixture(self, name, payload):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def test_preview_matches_run_for_filters_structure_and_collisions(self):
        self.config.preserve_structure = True
        self.config.enable_categorization = False
        self.config.selected_categories = ["Documents", "Other"]
        self.config.excluded_extensions = [".tmp"]
        self.config.scan_folders.append(str(self.source / "sub"))
        self.fixture("sub/report.txt", b"new")
        self.fixture("sub/opaque.bin", b"other")
        excluded = self.fixture("skip.tmp", b"excluded")
        unselected = self.fixture("photo.png", b"unselected")
        existing = self.fixture("output/Unsorted/sub/report.txt", b"existing")
        organizer = FileOrganizer(self.config)
        preview = organizer.preview()
        expected = {"Unsorted": [str(self.output / "Unsorted/sub/report_1.txt")],
                    "Other": [str(self.output / "Other/sub/opaque.bin")]}
        self.assertEqual(preview, expected)
        self.assertFalse((self.output / "Other").exists())
        self.assertFalse((self.root / "registry.pkl").exists())
        organizer.run()
        self.assertEqual(Path(preview["Unsorted"][0]).read_bytes(), b"new")
        self.assertEqual(Path(preview["Other"][0]).read_bytes(), b"other")
        self.assertEqual(existing.read_bytes(), b"existing")
        self.assertEqual(excluded.read_bytes(), b"excluded")
        self.assertEqual(unselected.read_bytes(), b"unselected")
        self.assertFalse((self.source / "sub/report.txt").exists())
        self.assertTrue((self.source / "sub").is_dir(), "an explicitly configured scan root was removed")
        self.assertEqual(sorted(p for p in self.output.rglob("*") if p.is_file()),
                         sorted([existing, *(Path(entries[0]) for entries in expected.values())]))

    def test_pausing_before_a_move_blocks_it_until_resumed(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            self.fixture(name, name.encode())
        organizer = FileOrganizer(self.config)
        paused = threading.Event()
        finished = threading.Event()
        moved = threading.Event()

        def log(level, message):
            if message.startswith("Processing:") and not paused.is_set():
                organizer.pause()
                paused.set()
            elif "✓ →" in message:
                moved.set()

        def run():
            try:
                organizer.run(log_cb=log)
            finally:
                finished.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            self.assertTrue(paused.wait(5))
            self.assertFalse(moved.wait(0.25), "worker moved a file while paused")
            organizer.resume()
            self.assertTrue(finished.wait(5))
        finally:
            organizer.cancel()
            thread.join(5)
        self.assertEqual(len(list(self.output.rglob("*.txt"))), 3)

    def test_cancelling_while_paused_prevents_any_move(self):
        files = [self.fixture(name, name.encode()) for name in ("a.txt", "b.txt")]
        organizer = FileOrganizer(self.config)
        organizer.pause()
        scanned = threading.Event()
        finished = threading.Event()

        def log(level, message):
            if message == "2 total files to process.":
                scanned.set()

        def run():
            try:
                organizer.run(log_cb=log)
            finally:
                finished.set()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            self.assertTrue(scanned.wait(5))
            self.assertFalse(finished.wait(0.25))
        finally:
            organizer.cancel()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual([file.read_bytes() for file in files], [b"a.txt", b"b.txt"])
        self.assertFalse(self.output.exists())

    def test_cancelling_allows_inflight_copy_to_finish_but_keeps_next_source(self):
        first = self.fixture("a.txt", b"first")
        second = self.fixture("b.txt", b"second")
        organizer = FileOrganizer(self.config)
        copying = threading.Event()
        release_copy = threading.Event()
        copy2 = shutil.copy2
        result = []

        def wait_during_copy(src, dest):
            copying.set()
            if not release_copy.wait(5):
                raise TimeoutError("fixture did not release the copy")
            return copy2(src, dest)

        thread = threading.Thread(target=lambda: result.append(organizer.run()), daemon=True)
        with patch("shutil.copy2", side_effect=wait_during_copy):
            thread.start()
            try:
                self.assertTrue(copying.wait(5))
                self.assertFalse((self.output / "Documents/a.txt").exists())
                organizer.cancel()
            finally:
                release_copy.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, [False])
        self.assertEqual((self.output / "Documents/a.txt").read_bytes(), b"first")
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), b"second")
