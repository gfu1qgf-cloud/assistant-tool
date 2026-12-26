"""Offline marking must use the same counting rules as reconciliation."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from model import DailyQuantityStats as stats


DAY = "2026-09-26"


class ManualQuantityReviewTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "state.json"
        self.config = {"daily_quantity_sheet_url": "test-sheet", "task_submission_creator": "本人",
                       "daily_quantity_auto_write": True}
        self.scope = stats._scope_key(self.config, self.root)
        self.ledger = []
        self.history = {"items": {"google:main": {"status": "needs_changes"}}}
        self.addCleanup(patch.stopall)
        patch.object(stats, "all_video_upload_records", side_effect=lambda *a, **kw: list(self.ledger)).start()
        patch.object(stats, "read_review_history", return_value=self.history).start()
        patch.object(stats.CategoryStore, "load", return_value=({"统计": ["甲"]}, None)).start()
        patch.object(stats, "load_sheets_service", side_effect=AssertionError("unused Sheets")).start()
        patch("model.GoogleDriveHelper.load_drive_service", side_effect=AssertionError("unused Drive")).start()

    def row(self, ident, **fields):
        return {"id": ident, "drive_file_id": ident, "file_name": ident + ".mp4",
                "batch_date": DAY, "batch_slot": "02", "sheet": "统计", "category": "甲",
                "included": True, "review_path": True} | fields

    def write(self, rows):
        template = {"schema": 1, "date": DAY, "cached_at": "old", "daily_counts": [], "tables": [{
            "sheet": "统计", "day": DAY, "template_day": DAY, "slots": ["02", "01", "03"],
            "source_columns": [5, 6, 8], "headers": ["18点", "12点", "24点"], "rows": [{
                "source_row": 21, "labels": ["", "本人", "甲"], "values": [9, 0, 0], "copyable": True,
            }],
        }]}
        stats._save_state(self.path, {self.scope: {
            "external_videos": rows, "cells": {"untouched": {"written": 9}},
            "local_previews": {"本人": {DAY: template}, "他人": {"old": {"unchanged": True}}},
        }})

    def mark(self, ids, status):
        return stats.set_daily_quantity_manual_review(self.config, self.root, ids, status, self.path)

    def queue(self, include_manual=False):
        return stats.pending_review_quantity_records(self.config, self.root, self.path, include_manual=include_manual)

    def test_approval_recalculates_cache_retains_identity_and_is_reversible(self):
        self.write([self.row("main")])
        result = self.mark(["main"], "passed")
        self.assertEqual(result["counted"], 1)
        cache = stats.cached_daily_quantity_preview(self.config, self.root, DAY, self.path)
        template = cache["preview_days"][DAY]["tables"][0]
        self.assertEqual(template["source_columns"], [5, 6, 8])
        self.assertEqual(template["rows"][0]["values"], [1, 0, 0])
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.queue(True)[0]["manual_review_status"], "passed")
        state = stats._load_state(self.path)[self.scope]
        self.assertEqual(state["cells"]["untouched"]["written"], 9)
        self.assertEqual(state["local_previews"]["他人"], {"old": {"unchanged": True}})
        self.assertEqual(self.history["items"]["google:main"]["status"], "needs_changes")
        rows = stats.external_video_records(self.config, self.root, self.path)
        self.assertEqual(stats.preview_external_day(rows, DAY)["counted"], 1)
        self.assertEqual(self.mark(["main"], None)["counted"], 0)
        self.assertNotIn("manual_review_status", self.queue()[0])
        self.assertEqual(self.queue()[0]["status"], "needs_changes")

    def test_manual_pending_overrides_automatic_pass_and_exemption(self):
        self.history["items"]["google:main"]["status"] = "passed"
        self.write([self.row("main", review_path=False)])
        stats.set_daily_quantity_review_required(self.config, self.root, ["main"], False, self.path)
        self.assertEqual(self.mark(["main"], "pending")["counted"], 0)
        self.assertEqual(self.queue()[0]["status"], "pending")
        self.assertEqual(self.mark(["main"], "needs_changes")["counted"], 0)
        self.assertEqual(self.mark(["main"], None)["counted"], 1)

    def test_rebuilds_other_cached_day_when_earlier_approval_displaces_a_duplicate(self):
        from copy import deepcopy
        next_day = "2026-09-27"
        content = {"content_md5": "b" * 32, "content_size": "1024"}
        self.write([self.row("main", **content), self.row("duplicate", batch_date=next_day,
                                                        review_path=False, **content)])
        state = stats._load_state(self.path)
        previews = state[self.scope]["local_previews"]["本人"]
        other = deepcopy(previews[DAY])
        other["date"] = other["tables"][0]["day"] = next_day
        previews[next_day] = other
        stats._save_state(self.path, state)
        approved = self.mark(["main"], "passed")["preview_days"]
        self.assertEqual([approved[d]["counted"] for d in (DAY, next_day)], [1, 0])
        reverted = self.mark(["main"], None)["preview_days"]
        self.assertEqual([reverted[d]["counted"] for d in (DAY, next_day)], [0, 1])

    def test_approval_preserves_exclusions_and_rejects_unknown_selections_atomically(self):
        self.write([self.row("main", included=False), self.row("ignored", quantity_ignored=True),
                    self.row("uncategorized", category=""), self.row("gone", missing_from_daily=True)])
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "当前统计范围"):
            self.mark(["main", "unrelated"], "passed")
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(self.mark(["main", "ignored", "uncategorized", "gone"], "passed")["counted"], 0)

    def test_upload_history_without_saved_folder_is_counted(self):
        from types import SimpleNamespace
        project = self.root / "project"
        project.mkdir()
        (project / "任务登记表格.ods").touch()
        self.ledger.append({"source": "upload", "logical_key": "video-1", "drive_file_id": "main",
                            "file_name": "video.mp4", "local_file": str(project / "result" / "video.mp4"),
                            "batch_date": DAY, "batch_slot": "01", "task": {"id": "1", "row": 2}})
        task = SimpleNamespace(task_id="1", source_row=2, daily_stat_sheet="统计", daily_stat_category="甲")
        report = {"matched_headers": {"daily_stat_sheet": ["统计分页"], "daily_stat_category": ["统计类别"]}}
        with patch.object(stats, "ReadTaskOds2", return_value=([task], report)), \
                patch.object(stats, "load_task_table_schema", return_value={}) as schema:
            result = self.mark(["main"], "passed")
        self.assertEqual(result["counted"], 1)
        self.assertEqual(result["daily_counts"][0]["01"], 1)
        self.assertEqual(result["preview_days"][DAY]["tables"], [])
        schema.assert_called_with(migrate_legacy=False)

    def test_dialog_action_updates_local_summary_without_cloud_even_if_auto_write_enabled(self):
        from types import SimpleNamespace
        from qt_compat import QtCore, QtTest, QtWidgets
        from app_plugins.builtin.task_delivery import TaskDeliveryPlugin
        from app_plugins.builtin.task_delivery_daily_quantity import DailyQuantityDialog

        self.write([self.row("main")])
        parent = QtWidgets.QWidget()
        parent.task_path_edit = QtWidgets.QLineEdit(str(self.root), parent)
        plugin = TaskDeliveryPlugin()
        plugin.context = SimpleNamespace(parent_widget=parent, load_config=lambda: self.config, log=lambda *_: None)
        dialog = plugin.daily_quantity_dialog = DailyQuantityDialog(parent)
        dialog.folder_day.setDate(QtCore.QDate.fromString(DAY, "yyyy-MM-dd"))
        dialog.tabs.setCurrentIndex(dialog.review_tab_index)
        dialog.manual_review_requested.connect(plugin.set_daily_quantity_manual_review)
        with patch.object(stats, "STATE_FILE", self.path), \
                patch("app_plugins.builtin.task_delivery_daily_quantity.read_review_history",
                      side_effect=AssertionError("approval must not read review history on GUI")):
            plugin.refresh_daily_quantity_review_queue()
            for _ in range(200):
                if plugin.daily_quantity_view_thread is None:
                    break
                QtTest.QTest.qWait(10)
            self.assertIsNone(plugin.daily_quantity_view_thread)
            dialog.review_queue.selectRow(0)
            menu = dialog._manual_review_menu(QtWidgets.QMenu(dialog), dialog._selected_review_ids())
            menu.actions()[0].trigger()
            for _ in range(200):
                if plugin.daily_quantity_thread is None and plugin.daily_quantity_view_thread is None:
                    break
                QtTest.QTest.qWait(10)
            self.assertIsNone(plugin.daily_quantity_thread)
            self.assertIn("未联网、未写入云端", dialog.status.text())
            self.assertEqual(dialog.review_queue.item(0, 2).text(), "已通过（人工）")
            self.assertEqual(dialog._daily_counts[0]["02"], 1)
            self.assertTrue(self.config["daily_quantity_auto_write"])
        dialog.close()
        parent.deleteLater()
