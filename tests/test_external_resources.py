import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from model.AppDataStorage import ApplicationStorage
from model import ExternalResources as resources
from app_plugins.builtin.batch_text_video import matting_models


class ExternalResourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.private = ApplicationStorage(self.folder / "private")
        self.default = self.folder / "default-externals"
        self.addCleanup(patch.stopall)
        patch.object(resources, "application_storage", return_value=self.private).start()
        patch.object(resources, "default_resource_root", return_value=self.default).start()
        patch.object(matting_models, "application_storage", return_value=self.private).start()
        self.payload = b"small synthetic, public pinned model"
        self.spec = {"filename": "rvm.onnx", "size": len(self.payload),
                     "sha256": hashlib.sha256(self.payload).hexdigest(), "url": "https://example.com/rvm.onnx"}
        patch.dict(matting_models.MODELS, rvm=self.spec).start()
        self.network = patch.object(matting_models.urllib.request, "urlopen", side_effect=AssertionError("no download")).start()

    def old_model(self):
        path = self.private.root / "BatchTextVideo" / "Matting" / "models" / self.spec["filename"]
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_custom_path_and_private_state_are_separate(self):
        custom = self.folder / "resource-disk"
        self.private.file_at(self.private.root / "config.json").write_json({resources.CONFIG_KEY: str(custom)})
        first = resources.application_resources()
        self.assertFalse(custom.exists())
        folder = first.for_plugin("batch_text_video").directory("test-models")
        folder.file("public.onnx").write_bytes(self.payload)
        self.assertEqual(folder.path, custom / "batch_text_video" / "test-models")
        self.assertEqual(self.private.for_plugin("batch_text_video").path,
                         self.private.root / "PluginData" / "batch_text_video")
        self.private.file_at(self.private.root / "config.json").write_json({resources.CONFIG_KEY: str(self.default)})
        self.assertIs(resources.application_resources(), first)
        self.assertEqual(first.for_plugin("batch_text_video").path.parent, custom)

    def test_rejects_vc_volume_private_redirect_and_directory_traversal(self):
        disk = self.folder / "mounted_vc"
        legacy = self.folder / "old-config-dir"
        guarded = ApplicationStorage(disk / "AssistantToolData",
            guard=SimpleNamespace(volume=SimpleNamespace(root=disk)),
            redirects=[(legacy, disk / "AssistantToolData" / "redirected")])
        for value in (disk / "out", legacy / "item", "relative", self.private.root / "nested"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resources.validate_resource_root(value, private=guarded if value != self.private.root / "nested" else self.private)
        folder = resources.application_resources().for_plugin("public_plugin")
        with self.assertRaises(ValueError):
            folder.file("a/../../state.json")
        with self.assertRaises(ValueError):
            folder.file(self.folder / "escaped.bin")
        with self.assertRaises(ValueError):
            resources.application_resources().for_plugin("../another_plugin")
        self.assertFalse(self.default.exists())

    def test_reparse_and_unavailable_custom_directory_do_not_fall_back(self):
        custom = self.folder / "obstructed"
        custom.write_bytes(b"not a directory")
        with self.assertRaises(ValueError):
            resources.ExternalResources(str(custom)).for_plugin("batch_text_video")
        with patch.object(resources, "no_reparse", side_effect=ValueError("reparse point")):
            with self.assertRaisesRegex(ValueError, "目录联接"):
                resources.ExternalResources(str(self.folder / "alias")).for_plugin("batch_text_video")
        self.assertFalse(self.default.exists())

    def test_reuses_verified_encrypted_copy_without_changes_to_source_or_network(self):
        legacy = self.old_model()
        legacy.write_bytes(self.payload)
        before = self.private.root / "BatchTextVideo" / "Matting" / "catalogue.json"
        before.write_bytes(b"private")
        with patch.object(matting_models, "require_online", side_effect=AssertionError("no network")):
            copied = matting_models.ensure_model("rvm")
        self.assertEqual(copied, self.default / "batch_text_video" / "matting-models" / "rvm.onnx")
        self.assertEqual(copied.read_bytes(), self.payload)
        self.assertEqual(legacy.read_bytes(), self.payload)
        self.assertEqual(before.read_bytes(), b"private")
        self.network.assert_not_called()

    def test_custom_directory_reuses_existing_default_copy_even_without_legacy(self):
        default_copy = resources.ExternalResources(private=self.private).for_plugin("batch_text_video").directory(
            "matting-models").file(self.spec["filename"])
        default_copy.write_bytes(self.payload)
        custom = self.folder / "new-resource-root"
        self.private.file_at(self.private.root / "config.json").write_json({resources.CONFIG_KEY: str(custom)})
        copied = matting_models.ensure_model("rvm")
        self.assertEqual(copied, custom / "batch_text_video" / "matting-models" / self.spec["filename"])
        self.assertEqual(copied.read_bytes(), self.payload)
        self.assertEqual(default_copy.read_bytes(), self.payload)
        self.network.assert_not_called()

    def test_insufficient_space_leaves_old_copy_untouched(self):
        legacy = self.old_model()
        legacy.write_bytes(self.payload)
        with patch.object(resources.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(OSError, "空间不足"):
                matting_models.ensure_model("rvm")
        self.assertEqual(legacy.read_bytes(), self.payload)
        self.assertFalse(self.default.exists())

    def test_corrupt_or_canceled_legacy_is_not_published(self):
        legacy = self.old_model()
        damaged = b"x" * len(self.payload)
        legacy.write_bytes(damaged)
        with self.assertRaisesRegex(ValueError, "模型校验失败"):
            matting_models.ensure_model("rvm")
        self.assertEqual(legacy.read_bytes(), damaged)
        self.assertEqual(list(matting_models.model_directory().iterdir()), [])
        legacy.write_bytes(self.payload)
        stop = threading.Event()
        def report(message):
            if message.startswith("复制模型"):
                stop.set()
        with self.assertRaises(matting_models.MattingCancelled):
            matting_models.ensure_model("rvm", cancel=stop, report=report)
        self.assertEqual(list(matting_models.model_directory().iterdir()), [])
        self.assertEqual(legacy.read_bytes(), self.payload)
        self.network.assert_not_called()

    def test_invalid_config_is_never_read_as_permission_to_use_default(self):
        config = self.private.file_at(self.private.root / "config.json")
        config.write_text("{broken")
        with self.assertRaisesRegex(OSError, "无法读取"):
            matting_models.ensure_model("rvm")
        self.assertFalse(self.default.exists())

    def test_settings_form_shows_and_validates_the_resource_directory(self):
        from PYUI.main_setting_pyui import MainSettingDialog
        from qt_compat import QtWidgets
        config = self.private.root / "config.json"
        self.private.file_at(config).write_json({})
        with patch("PYUI.main_setting_pyui.CONFIG_PATH", str(config)), \
                patch("PYUI.main_setting_pyui.migrate_legacy_task_result_config"):
            dialog = MainSettingDialog()
        try:
            self.assertEqual(dialog.settingTabWidget.tabText(dialog.settingTabWidget.indexOf(
                dialog.resource_storage_tab)), "存储与资源")
            self.assertEqual(dialog.get_config()[resources.CONFIG_KEY], "")
            dialog.external_resource_edit.setText(str(self.private.root / "models"))
            with patch("PYUI.main_setting_pyui.QMessageBox.warning") as warning:
                self.assertFalse(dialog._validate_resource_storage())
                warning.assert_called_once()
            custom = self.folder / "custom-dir"
            dialog.external_resource_edit.setText(str(custom))
            self.assertTrue(dialog._validate_resource_storage())
            self.assertFalse(custom.exists())
        finally:
            dialog.close()
