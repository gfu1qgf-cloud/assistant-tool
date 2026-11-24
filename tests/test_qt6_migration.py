import re
import unittest
from pathlib import Path

import qt_compat


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Qt6MigrationTests(unittest.TestCase):
    def test_runtime_is_pyside6(self):
        self.assertEqual(qt_compat.QtCore.__name__, "PySide6.QtCore")
        self.assertTrue(qt_compat.QtCore.qVersion().startswith("6."))

    def test_production_source_has_no_pyqt_imports(self):
        import_pattern = re.compile(r"^\s*(?:from|import)\s+PyQt[56]\b", re.MULTILINE)
        roots = ("main.py", "PYUI", "QTUI", "QtPlus", "model", "app_plugins")
        offenders = []
        for root_name in roots:
            root = PROJECT_ROOT / root_name
            paths = [root] if root.is_file() else root.rglob("*.py")
            for path in paths:
                if import_pattern.search(path.read_text(encoding="utf-8-sig")):
                    offenders.append(str(path.relative_to(PROJECT_ROOT)))
        self.assertEqual([], offenders)

    def test_requirements_select_only_pyside6(self):
        requirements = (PROJECT_ROOT / "requirements.txt").read_text(
            encoding="utf-8-sig"
        ).lower()
        self.assertIn("pyside6==", requirements)
        self.assertNotIn("pyqt", requirements)

    def test_smart_player_uses_qt6_multimedia_api(self):
        source = (
            PROJECT_ROOT
            / "model"
            / "MediaPlayback.py"
        ).read_text(encoding="utf-8-sig")
        self.assertIn("QAudioOutput", source)
        self.assertIn("QVideoSink", source)
        self.assertIn("setVideoSink(", source)
        self.assertIn("setSource(", source)
        self.assertNotIn("QMediaContent", source)
        self.assertNotIn("QMediaPlayer.VideoSurface", source)

    def test_production_code_does_not_use_removed_exec_spelling(self):
        offenders = []
        for root_name in ("main.py", "PYUI", "QTUI", "QtPlus", "model", "app_plugins"):
            root = PROJECT_ROOT / root_name
            paths = [root] if root.is_file() else root.rglob("*.py")
            for path in paths:
                if ".exec_(" in path.read_text(encoding="utf-8-sig"):
                    offenders.append(str(path.relative_to(PROJECT_ROOT)))
        self.assertEqual([], offenders)

    def test_production_qt_constants_exist_at_runtime(self):
        """Catch Qt5-style enum references that qt_compat forgot to expose."""
        pattern = re.compile(r"(?<![A-Za-z0-9_])Qt\.([A-Za-z_][A-Za-z0-9_]*)")
        missing = []
        roots = ("main.py", "PYUI", "QTUI", "QtPlus", "model", "app_plugins")
        for root_name in roots:
            root = PROJECT_ROOT / root_name
            paths = [root] if root.is_file() else root.rglob("*.py")
            for path in paths:
                source = path.read_text(encoding="utf-8-sig")
                for name in sorted(set(pattern.findall(source))):
                    if not hasattr(qt_compat.Qt, name):
                        missing.append(
                            f"{path.relative_to(PROJECT_ROOT)}: Qt.{name}"
                        )
        self.assertEqual([], missing)


if __name__ == "__main__":
    unittest.main()
