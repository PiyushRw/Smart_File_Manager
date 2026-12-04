import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from Smart_File_Manager import AppConfig
from Smart_File_Manager.gui import App


class GuiTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.source = root / "source"
        self.source.mkdir()
        config = AppConfig(scan_folders=[str(self.source)], output_folder=str(root / "output"),
                           preserve_structure=True, db_path=str(root / "registry.pkl"))
        try:
            self.app = App(config)
        except tk.TclError as exc:
            if "display" in str(exc).lower():
                self.skipTest(str(exc))
            raise
        self.addCleanup(self.app.destroy)
        self.app.withdraw()

    def test_preview_displays_nested_destination_path(self):
        (self.source / "sub").mkdir()
        (self.source / "sub" / "note.txt").write_text("fixture")
        self.app._generate_preview()
        tree = self.app._preview_tree
        (category,) = tree.get_children()
        (child,) = tree.get_children(category)
        self.assertEqual(tree.item(child, "values"), ((Path("sub") / "note.txt").as_posix(),))

    def test_empty_run_leaves_controls_in_a_finished_state(self):
        self.app._run_organizer()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.update()
            if self.app._status_label.cget("text") == "Completed.":
                break
            time.sleep(0.02)
        self.assertEqual(self.app._status_label.cget("text"), "Completed.")
        self.assertEqual(self.app._active_tab, "organiser")
        self.assertTrue(self.app._btn_pause.instate(["disabled"]))
        self.assertTrue(self.app._btn_cancel.instate(["disabled"]))
