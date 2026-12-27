import hashlib
import tempfile
import unittest
from pathlib import Path
from runpy import run_path

API=run_path(str(Path(__file__).resolve().parents[1]/"packaging/check_source_environment.py"))

class SourceEnvironmentTests(unittest.TestCase):
    def test_cpu_overrides_public_pin_and_pip_is_pinned(self):
        pins=API["collect_pins"]()
        self.assertEqual(pins["torch"],"2.13.0+cpu")
        self.assertEqual(pins["torchaudio"],"2.11.0+cpu")
        self.assertEqual(pins["pip"],"26.2.1")

    def test_byte_manifest_is_stable_and_detects_modified_file(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/"a").write_bytes(b"one");(root/"b").write_bytes(b"two")
            manifest=API["tree_manifest"](root)
            self.assertEqual(manifest[:2],(2,6))
            (root/"a").write_bytes(b"xxx")
            self.assertNotEqual(API["tree_manifest"](root),manifest)

    def test_candidate_ci_runs_exact_check_and_installs_cpu_first(self):
        workflow=(API["ROOT"]/".github/workflows/release.yml").read_text(encoding="utf8")
        self.assertLess(workflow.index("requirements-cpu.txt"),workflow.index("pip install -r requirements.txt"))
        self.assertLess(workflow.index("python tools/fetch_lex_editor.py"),workflow.index("python packaging/check_source_environment.py"))
        self.assertLess(workflow.index("python packaging/check_source_environment.py"),workflow.index("pyinstaller --noconfirm"))

if __name__=="__main__":unittest.main()
