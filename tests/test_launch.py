import os
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class LaunchTests(unittest.TestCase):
    def test_script_and_module_cli_work_outside_project_with_redirected_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for entry, cwd in [([str(ROOT / "run.py")], root),
                               (["-m", f"{ROOT.name}.run"], ROOT.parent)]:
                with self.subTest(entry=entry):
                    source = root / "input"
                    source.mkdir(exist_ok=True)
                    (source / "fixture.txt").write_text("example", encoding="utf-8")
                    output = root / "output"
                    config = root / "config.json"
                    config.write_text(json.dumps({"db_path": str(root / "registry.pkl")}), encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, *entry, "--cli", "--config", str(config),
                         "--source", str(source), "--output", str(output)],
                        cwd=cwd, env={**os.environ, "PYTHONIOENCODING": "ascii"},
                        capture_output=True, text=True, timeout=45,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("Done.", result.stdout)
                    expected_name = "fixture.txt" if entry[0] != "-m" else "fixture_1.txt"
                    self.assertEqual((output / "Documents" / expected_name).read_text(), "example")
                    self.assertFalse((source / "fixture.txt").exists())
