import tempfile
import unittest
from pathlib import Path
from runpy import run_path
from zipfile import ZipFile

release_guard = run_path(
    str(Path(__file__).resolve().parents[1] / "packaging" / "check_release_artifact.py")
)
validate_release_archive = release_guard["validate_release_archive"]


REQUIRED = (
    "AssistantTool.exe",
    "README.md",
    "CHANGELOG.md",
    "BUILD_INFO.json",
    "app_icon.png",
    "app_icon.ico",
    "_internal/任务登记表格.ods",
    "config.example.json",
    "_internal/PySide6/Qt6Core.dll",
    "_internal/PySide6/Qt6Multimedia.dll",
    "_internal/PySide6/plugins/multimedia/ffmpegmediaplugin.dll",
    "_internal/shiboken6/Shiboken.pyd",
    "_internal/runtime/ffmpeg/ffmpeg.exe",
    "_internal/runtime/ffmpeg/ffprobe.exe",
    "_internal/runtime/ffmpeg/ffplay.exe",
    "_internal/runtime/ffmpeg/LICENSE",
    "_internal/runtime/ffmpeg/README.txt",
    "_internal/runtime/ffmpeg/BUILD_INFO.txt",
)


class ReleaseArtifactTests(unittest.TestCase):
    def make_archive(self, names):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        archive_path = Path(temporary.name) / "release.zip"
        with ZipFile(archive_path, "w") as archive:
            for name in names:
                archive.writestr(name, "test")
        return archive_path

    def test_clean_package_passes(self):
        archive = self.make_archive(REQUIRED)
        self.assertEqual(validate_release_archive(archive), len(REQUIRED))

    def test_retired_flow_extension_cannot_leak_into_release(self):
        archive = self.make_archive((*REQUIRED, "browser_extensions/flow_bridge/manifest.json"))
        with self.assertRaisesRegex(ValueError, "flow_bridge"):
            validate_release_archive(archive)

    def test_pyqt_cannot_leak_into_pyside_bundle(self):
        archive = self.make_archive((*REQUIRED, '_internal/PyQt6/QtCore.pyd'))
        with self.assertRaisesRegex(ValueError, 'PyQt6/QtCore'):
            validate_release_archive(archive)

    def test_known_license_gaps_block_public_release_not_local_validation(self):
        archive = self.make_archive((*REQUIRED,
            '_internal/av.libs/libx264-165-abcdef.dll',
            '_internal/PySide6/Qt6GraphsWidgets.dll'))
        self.assertEqual(validate_release_archive(archive), len(REQUIRED) + 2)
        with self.assertRaises(ValueError) as error:
            validate_release_archive(archive, public=True)
        for text in ('此包仅供本机测试', 'x264/x265', 'qt6graphswidgets.dll', '对应源码'):
            self.assertIn(text, str(error.exception))

    def test_private_runtime_config_fails(self):
        archive = self.make_archive((*REQUIRED, "config.json"))
        with self.assertRaisesRegex(ValueError, "config.json"):
            validate_release_archive(archive)

    def test_nested_credentials_fail(self):
        archive = self.make_archive((*REQUIRED, "_internal/GoogleDriveToken.json"))
        with self.assertRaisesRegex(ValueError, "GoogleDriveToken.json"):
            validate_release_archive(archive)

    def test_path_traversal_fails(self):
        archive = self.make_archive((*REQUIRED, "../private.txt"))
        with self.assertRaisesRegex(ValueError, "private.txt"):
            validate_release_archive(archive)

    def test_missing_executable_fails(self):
        archive = self.make_archive(REQUIRED[1:])
        with self.assertRaisesRegex(ValueError, "assistanttool.exe"):
            validate_release_archive(archive)

    def test_missing_changelog_or_task_template_fails(self):
        for name in ("CHANGELOG.md", "_internal/任务登记表格.ods"):
            with self.subTest(name=name):
                archive = self.make_archive([entry for entry in REQUIRED if entry != name])
                with self.assertRaises(ValueError):
                    validate_release_archive(archive)

    def test_env_variants_and_runtime_cache_are_not_publishable(self):
        for name in ('.env.local', '_internal/.env.production',
                     'SmartMusicSearch/index.sqlite3', 'config/waste_reminder/state.json',
                     'BatchTextVideo/state.json', 'config2.json', 'config12.json',
                     'DailyQuantityCategories.json', '.~lock.任务登记表格.ods#',
                     'DeliveryTodos.sqlite3-wal', 'DailyQuantityStats.sqlite3',
                     '_internal/DailyQuantityStats.sqlite3-wal', 'DailyQuantityStats.sqlite3-shm',
                     'DailyQuantityStats.sqlite3-journal', '.venv/pyvenv.cfg'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    validate_release_archive(self.make_archive((*REQUIRED, name)))

    def test_language_environment_and_all_plugin_runtime_data_are_private(self):
        for name in ('PluginData/chrome_launcher/language_environments/id/User Data/Default/Cookies',
                     '_internal/PluginData/chrome_launcher/language_environments/id/environment.json'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_release_archive(self.make_archive((*REQUIRED, name)))

    def test_both_icon_formats_are_required(self):
        for name in ('app_icon.png', 'app_icon.ico'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    validate_release_archive(self.make_archive([entry for entry in REQUIRED if entry != name]))

    def test_empty_env_example_and_builtin_calendar_are_publishable(self):
        archive = self.make_archive((*REQUIRED, '.env.example',
            '_internal/app_plugins/builtin/waste_reminder/data/schedule_2026.json'))
        self.assertEqual(validate_release_archive(archive), len(REQUIRED) + 2)


if __name__ == "__main__":
    unittest.main()
