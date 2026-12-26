import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from model.TaskIdentity import default_task_creator, migrate_task_identity, review_sheet_creator, task_sheet_creator


class SharedIdentityTests(unittest.TestCase):
    def test_legacy_name_is_lifted_and_distinct_review_alias_is_retained(self):
        config = {"task_submission_creator": " 制作人 ", "review_sheet_submitter": "审核别名"}
        migrated = migrate_task_identity(config)
        self.assertEqual(migrated["default_task_creator"], "制作人")
        self.assertEqual(migrated["task_submission_creator"], "")
        self.assertEqual(config["task_submission_creator"], " 制作人 ")
        self.assertEqual(default_task_creator(migrated), default_task_creator(config))
        self.assertEqual(task_sheet_creator(migrated), "制作人")
        self.assertEqual(review_sheet_creator(migrated), "审核别名")
        self.assertEqual(migrate_task_identity(migrated), migrated)

    def test_blank_overrides_follow_common_name_but_named_override_does_not(self):
        config = {"default_task_creator": "公共姓名", "task_submission_creator": "",
                  "review_sheet_submitter": "审核别名"}
        self.assertEqual(task_sheet_creator(config), "公共姓名")
        self.assertEqual(review_sheet_creator(config), "审核别名")
        config["default_task_creator"] = ""
        self.assertEqual(task_sheet_creator(config), "")
        self.assertEqual(default_task_creator(config), "")
        self.assertEqual(review_sheet_creator(config), "审核别名")

    def test_settings_form_shows_legacy_default_and_saves_new_shared_name(self):
        import json
        from qt_compat import QtCore, QtWidgets
        from PYUI import main_setting_pyui as ui

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({
                "run_upload": True, "task_submission_creator": "原制作人",
                "review_sheet_submitter": "原审核名", "unrelated": {"keep": 1},
            }), encoding="utf-8")
            with (patch.object(ui, "CONFIG_PATH", path),
                  patch.object(ui, "migrate_legacy_task_result_config"),
                  patch.object(ui, "_write_config_with_rolling_backups") as save,
                  patch.object(ui.QMessageBox, "warning", side_effect=AssertionError("unexpected settings warning"))):
                dialog = ui.MainSettingDialog()
                try:
                    self.assertEqual(dialog.default_task_creator_edit.text(), "原制作人")
                    self.assertEqual(dialog.task_result_submission_creator_edit.text(), "")
                    self.assertEqual(dialog.task_result_review_submitter_edit.text(), "原审核名")
                    dialog.default_task_creator_edit.setText("新姓名")
                    self.assertIn("新姓名", dialog.task_result_submission_creator_edit.placeholderText())
                    dialog.accept()
                    self.assertEqual(dialog.result(), QtWidgets.QDialog.DialogCode.Accepted)
                    saved = save.call_args.args[1]
                    self.assertEqual(task_sheet_creator(saved), "新姓名")
                    self.assertEqual(review_sheet_creator(saved), "原审核名")
                    self.assertEqual(saved["unrelated"], {"keep": 1})
                finally:
                    dialog.deleteLater()
                    app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
