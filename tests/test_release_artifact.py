import hashlib
import json
import tempfile
import unittest
import stat
from unittest.mock import patch
from pathlib import Path
from runpy import run_path
from zipfile import ZipFile, ZipInfo

release_guard = run_path(
    str(Path(__file__).resolve().parents[1] / "packaging" / "check_release_artifact.py")
)
validate_release_archive = release_guard["validate_release_archive"]
should_prune_qt = run_path(
    str(Path(__file__).resolve().parents[1] / "packaging" / "prune_qt.py")
)["should_prune"]


REQUIRED = (
    "AssistantTool.exe",
    "README.md",
    "CHANGELOG.md",
    "BUILD_INFO.json",
    "NOTICE.md",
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
    "_internal/cv2/opencv_videoio_ffmpeg4140_64.dll",
    "_internal/av/_assistant_ffmpeg/avcodec-62.dll",
    "_internal/av/_assistant_ffmpeg/avdevice-62.dll",
    "_internal/av/_assistant_ffmpeg/avfilter-11.dll",
    "_internal/av/_assistant_ffmpeg/avformat-62.dll",
    "_internal/av/_assistant_ffmpeg/avutil-60.dll",
    "_internal/av/_assistant_ffmpeg/swresample-6.dll",
    "_internal/av/_assistant_ffmpeg/swscale-9.dll",
    "_internal/av-17.1.0.dist-info/licenses/FFmpeg-LICENSE.txt",
    "_internal/av-17.1.0.dist-info/licenses/AssistantTool-source-media.txt",
    "_internal/PYUI/lex_assets/index.html",
    "_internal/PYUI/lex_assets/schema.js",
    "_internal/PYUI/lex_assets/studio.css",
    "_internal/PYUI/lex_assets/studio.js",
    "_internal/PYUI/lex_assets/vendor/LICENSE",
    "_internal/PYUI/lex_assets/vendor/ThirdPartyNotices.txt",
    "_internal/PYUI/lex_assets/vendor/VERSION",
    "_internal/PYUI/lex_assets/vendor/vs/loader.js",
    "_internal/PYUI/lex_assets/vendor/vs/editor/editor.main.js",
)


class ReleaseArtifactTests(unittest.TestCase):
    def test_public_preflight_fails_before_build_while_holds_remain(self):
        with self.assertRaisesRegex(ValueError, "Unresolved public distribution holds"):
            release_guard["check_public_preflight"]()

    def test_qt_pruning_targets_only_unused_modules(self):
        for path in (
            "Qt6Charts.dll", "Qt6Quick3D.dll", "Qt6VirtualKeyboardQml.dll",
            "PySide6/Qt6Charts.dll",
            "pyside6\\Qt6Quick3DParticleEffects.dll",
            "PySide6/qml/QtQuick/Timeline/BlendTrees/qmldir",
            "PySide6/qml/QtQuick/VirtualKeyboard/Layouts/qtvkblayoutsplugin.dll",
            "PySide6/plugins/qmltooling/qmldbg_quick3dprofiler.dll",
        ):
            with self.subTest(path=path):
                self.assertTrue(should_prune_qt(path))
        for path in (
            "PySide6/Qt6Quick.dll",
            "PySide6/Qt6WebEngineCore.dll",
            "PySide6/qml/QtQuick/Controls/qmldir",
            "PySide6/qml/QtMultimedia/qmldir",
            "PySide6/plugins/multimedia/ffmpegmediaplugin.dll",
            "OtherPackage/Qt6Charts.dll",
        ):
            with self.subTest(path=path):
                self.assertFalse(should_prune_qt(path))

    def make_archive(self, names):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        archive_path = Path(temporary.name) / "release.zip"
        with ZipFile(archive_path, "w") as archive:
            for name in names:
                archive.writestr(name, "test")
        return archive_path

    def test_external_cli_package_requires_marker_and_rejects_bundled_tools(self):
        names = [name for name in REQUIRED if not name.startswith("_internal/runtime/ffmpeg/")]
        with self.assertRaises(ValueError):
            validate_release_archive(self.make_archive(names))
        names += ["EXTERNAL-FFMPEG.txt"]
        self.assertEqual(validate_release_archive(self.make_archive(names)), len(names))
        for leaked in ("_internal/runtime/ffmpeg/ffmpeg.exe", "somewhere/ffprobe.exe", "runtime/ffmpeg/ffplay.exe"):
            with self.assertRaises(ValueError):
                validate_release_archive(self.make_archive(names+[leaked]))
        self.assertEqual(len(release_guard["public_release_blockers"]({"external-ffmpeg.txt"})),3)

    def test_exact_distribution_evidence_never_waives_general_public_checks(self):
        names = [name for name in REQUIRED if not name.startswith("_internal/runtime/ffmpeg/")]
        names += ["EXTERNAL-FFMPEG.txt"]
        with patch.dict(validate_release_archive.__globals__, verify_archive_media=lambda *_a, **_k: [],
                        require_reviewed_distribution=lambda _archive: None):
            self.assertEqual(validate_release_archive(self.make_archive(names), public=True), len(names))
            for extra in ("_internal/Qt6Graphs.dll", "LOCAL-TEST-ONLY.txt", "config2.json"):
                with self.subTest(file=extra), self.assertRaises(ValueError):
                    validate_release_archive(self.make_archive([*names, extra]), public=True)
        with self.assertRaisesRegex(ValueError, "Unresolved public distribution holds"):
            release_guard["check_public_preflight"](external_cli=True)

    def test_reviewed_evidence_pins_exact_notices_identity_and_payload(self):
        lib = run_path(str(Path(__file__).resolve().parents[1] / "packaging" / "release_evidence.py"))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "sample.zip"
            manifest_path = root / "manifest.json"
            files = {
                "AssistantTool.exe": b"runtime",
                "BUILD_INFO.json": b'{"source_commit":"reviewed","version":"v1.0.0"}',
                "EXTERNAL-FFMPEG.txt": b"external",
                "ThirdPartyQt/README.md": b"https://example.invalid/source valid-digest",
                lib["FINAL_NOTICES"]: b"notice",
            }

            def write_zip(items):
                with ZipFile(path, "w") as archive:
                    for name, data in items.items():
                        archive.writestr(name, data)

            write_zip(files)
            with ZipFile(path) as archive:
                evidence = {"build_commit": "reviewed", "version": "v1.0.0",
                            "payload_sha256": lib["payload_sha256"](archive),
                            "notices": {"bytes": 6, "sha256": hashlib.sha256(b"notice").hexdigest()},
                            "source_assets": {"source": {"url": "https://example.invalid/source",
                                                        "sha256": "valid-digest"}}}
            manifest_path.write_text(json.dumps(evidence), encoding="utf-8")
            check = lib["require_reviewed_distribution"]
            with patch.dict(check.__globals__, MANIFEST=manifest_path):
                with ZipFile(path) as archive:
                    check(archive)
                for name, data, reason in (
                    (lib["FINAL_NOTICES"], None, "missing"),
                    (lib["FINAL_NOTICES"], b"alter!", "SHA-256"),
                    ("AssistantTool.exe", b"changed", "runtime"),
                    ("BUILD_INFO.json", b'{"source_commit":"elsewhere","version":"v1.0.0"}', "source commit"),
                    ("ThirdPartyQt/README.md", b"source removed", "link or digest"),
                    ("PACKAGING_QA.json", b"{}", "Private QA"),
                ):
                    variant = dict(files)
                    if data is None:
                        del variant[name]
                    else:
                        variant[name] = data
                    write_zip(variant)
                    with self.subTest(file=name), ZipFile(path) as archive, self.assertRaisesRegex(ValueError, reason):
                        check(archive)

    def test_clean_package_passes(self):
        archive = self.make_archive(REQUIRED)
        self.assertEqual(validate_release_archive(archive), len(REQUIRED))

    def test_lex_without_offline_runtime_or_notices_cannot_ship(self):
        for missing in ("vs/loader.js", "ThirdPartyNotices.txt"):
            archive = self.make_archive([name for name in REQUIRED
                                         if not name.endswith("/vendor/" + missing)])
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "lex_assets"):
                validate_release_archive(archive)

    def test_release_requires_the_verified_pyav_layout_and_license(self):
        for missing in ("_assistant_ffmpeg/avcodec-62.dll", "/licenses/FFmpeg-LICENSE.txt"):
            archive = self.make_archive([name for name in REQUIRED if not name.endswith(missing)])
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "av"):
                validate_release_archive(archive)

    def test_modern_qt_root_layout_is_accepted_only_as_a_complete_pair(self):
        moved = tuple(name.replace("_internal/PySide6/Qt6", "_internal/Qt6")
                      if name in ("_internal/PySide6/Qt6Core.dll", "_internal/PySide6/Qt6Multimedia.dll") else name
                      for name in REQUIRED)
        validate_release_archive(self.make_archive(moved))
        mixed = tuple(name.replace("_internal/Qt6Multimedia.dll", "_internal/PySide6/Qt6Multimedia.dll") for name in moved)
        with self.assertRaises(ValueError):
            validate_release_archive(self.make_archive(mixed))

    def test_media_guard_rejects_uncategorized_isolation_and_qt_hash_failures(self):
        from unittest.mock import patch
        for entry in ("GPL CLI dependency outside runtime/ffmpeg: _internal/libx264.dll", "swscale-10.dll", "licenses/qt-ffmpeg/LICENSE.md"):
            with self.subTest(entry=entry), patch.dict(validate_release_archive.__globals__, verify_archive_media=lambda _:[entry]):
                with self.assertRaisesRegex(ValueError, "Qt/media isolation"):
                    validate_release_archive(self.make_archive(REQUIRED), verify_media=True)

    def test_media_guard_rejects_replaced_binary_even_when_names_are_present(self):
        archive = self.make_archive(REQUIRED)
        with self.assertRaisesRegex(ValueError, "PyAV 固定媒体文件字节校验失败"):
            validate_release_archive(archive,verify_media=True)
        with self.assertRaisesRegex(ValueError, "OpenCV 固定视频后端字节校验失败"):
            validate_release_archive(archive,verify_media=True)
        with self.assertRaisesRegex(ValueError, "opencv_videoio_ffmpeg"):
            validate_release_archive(self.make_archive([name for name in REQUIRED if "opencv_videoio_ffmpeg" not in name]))
        media=run_path(str(Path(__file__).resolve().parents[1]/"packaging/media_provenance.py"))
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"media.zip"
            expected={"av/x.dll":(4,hashlib.sha256(b"good").hexdigest())}
            with ZipFile(path,"w") as z: z.writestr("_internal/av/x.dll",b"good")
            with ZipFile(path) as z: self.assertEqual(media["archive_mismatches"](z,expected),[])
            with ZipFile(path,"w") as z: z.writestr("_internal/av/x.dll",b"evil")
            with ZipFile(path) as z: self.assertEqual(media["archive_mismatches"](z,expected),["av/x.dll"])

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

    def test_windows_path_aliases_and_file_directory_collisions_fail(self):
        for names in (("README.MD",), ("_internal/data:file",), ("_internal/config.json.",),
                      ("extra", "extra/child"), ("extra/child", "EXTRA")):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "不安全路径"):
                validate_release_archive(self.make_archive((*REQUIRED, *names)))

    def test_symlink_fails_and_directory_cannot_stand_in_for_required_file(self):
        linked = self.make_archive(REQUIRED)
        info = ZipInfo("link.txt")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with ZipFile(linked, "a") as archive:
            archive.writestr(info, "other.txt")
        with self.assertRaisesRegex(ValueError, "link.txt"):
            validate_release_archive(linked)
        with self.assertRaisesRegex(ValueError, "assistanttool.exe"):
            validate_release_archive(self.make_archive(("AssistantTool.exe/", *REQUIRED[1:])))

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
