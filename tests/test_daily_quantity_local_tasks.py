import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from odf.opendocument import OpenDocumentSpreadsheet
from odf.table import Table, TableCell, TableRow
from odf.text import P

from model import DailyQuantityStats as stats
from model.DailyQuantityLocalTasks import LOADED_TASK_TABLE_KEY, LocalTaskClassifications
from model.TaskTableSchema import normalize_task_table_schema


DAY = "2025-12-19"
SHEET = "（口播视频组）"
CATEGORY = "Heygen 短口播"
TITLE = "这是本地登记表里面的任务标题"
FOLDER_MIME = "application/vnd.google-apps.folder"
PARENT = "parentFolderId1234"
FOLDER = "dateFolderId123456"
FIELDS = {
    "task_id": "任务编号", "task_name": "任务标题", "admin": "提交人员",
    "task_type": "任务类型", "task_date": "任务日期",
    "daily_stat_sheet": "每日统计分页", "daily_stat_category": "每日统计类别",
}


class LocalClassificationTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.state = self.root / "statistics.sqlite3"
        self.config = {"task_table_file_name": "tasks.ods", "drive_parent_folder_id": PARENT,
                       "video_filename_creator_marker": "XYZ",
                       "daily_quantity_categories_file": self.root / "empty-catalog.json"}
        schema = normalize_task_table_schema({"fields": {key: {"aliases": [header]}
                                                        for key, header in FIELDS.items()}})
        for target, value in {
            "model.DailyQuantityLocalTasks.load_task_table_schema": schema,
            "model.DailyQuantityStats.read_review_history": {"items": {}},
            "model.DailyQuantityStats.all_video_upload_records": [],
            "model.GoogleDriveHelper.load_drive_service": AssertionError("no live Drive"),
            "model.DailyQuantityStats.load_sheets_service": AssertionError("no live Sheets"),
        }.items():
            manager = patch(target, side_effect=value) if isinstance(value, Exception) else patch(target, return_value=value)
            manager.start()
            self.addCleanup(manager.stop)

    def write_tasks(self, folder, *rows):
        directory = self.root / folder
        directory.mkdir(exist_ok=True)
        doc = OpenDocumentSpreadsheet()
        table = Table(name="tasks")
        for values in (FIELDS.values(), *rows):
            row = TableRow()
            for value in values:
                cell = TableCell()
                cell.addElement(P(text=value))
                row.addElement(cell)
            table.addElement(row)
        doc.spreadsheet.addElement(table)
        doc.save(str(directory / "tasks.ods"))

    def row(self, task_id="171", kind="口播", title=TITLE, day="12/04", sheet=SHEET, category=CATEGORY):
        return (task_id, title, "张三", kind, day, sheet, category)

    @staticmethod
    def video(name, key="video1"):
        return {"id": key, "name": name, "mimeType": "video/mp4"}

    def scan_day(self, *videos):
        with patch("model.MaterialDriveSync._folder_children", side_effect=[
            [{"id": FOLDER, "name": "1219", "mimeType": FOLDER_MIME}], list(videos),
        ]):
            return stats.scan_daily_drive_date(
                self.config, self.root, DAY, service=Mock(), state_path=self.state, records=[])

    def test_daily_scan_finds_manual_upload_in_original_task_date_without_upload_history(self):
        self.write_tasks("1204", self.row(), self.row(task_id="172", title="另一项不同的任务"))
        result = self.scan_day(
            self.video(f"张三XYZ-1204-171-{TITLE}.mp4"),
            self.video("张三XYZ-1204-172-错误标题.mp4", "wrong-title"),
            self.video(f"张三别人的-1204-171-{TITLE}.mp4", "wrong-owner"),
        )
        rows = {row["drive_file_id"]: row for row in result["records"]}
        self.assertEqual(result["local_classified"], 1)
        self.assertEqual(result["pending"], 2)
        self.assertEqual((rows["video1"]["sheet"], rows["video1"]["category"]), (SHEET, CATEGORY))
        self.assertFalse(rows["wrong-title"]["category"])
        self.assertFalse(rows["wrong-owner"]["category"])
        result = stats.reconcile_daily_quantity(
            self.config, self.root, state_path=self.state, records=[], only_dates=[DAY], write_cloud=False)
        self.assertEqual(result["counted"], 1)

    def test_folder_scan_uses_exact_catalog_type_and_reuses_ods_with_no_guessing(self):
        self.write_tasks("1219",
                         self.row(kind=CATEGORY, sheet="", category=""),
                         self.row(task_id="172", kind="口播", sheet="", category=""))
        videos = [self.video(f"171-{TITLE}.mp4"), self.video(f"171-{TITLE}-2.mp4", "video2"),
                  self.video(f"172-{TITLE}.mp4", "broad-type")]
        from model.DailyQuantityLocalTasks import ReadTaskOds2
        sdk = Mock()
        sdk.files().get().execute.return_value = {"name": "手工上传", "mimeType": FOLDER_MIME}
        with (patch("model.MaterialDriveSync._collect_remote_files", return_value=videos),
              patch("model.DailyQuantityLocalTasks.ReadTaskOds2", wraps=ReadTaskOds2) as read):
            result = stats.scan_external_video_folder(
                self.config, self.root, FOLDER, DAY, "03", service=sdk, state_path=self.state)
        read.assert_called_once()
        self.assertEqual(result["local_classified"], 2)
        rows = {row["drive_file_id"]: row for row in result["records"]}
        self.assertEqual(rows["video2"]["category"], CATEGORY)
        self.assertFalse(rows["broad-type"]["category"])
        self.assertIn("没有明确", rows["broad-type"]["local_classification_issue"])

    def test_ambiguous_rows_are_not_auto_classified(self):
        self.write_tasks("1204", self.row(), self.row(category="Heygen 长口播"))
        pair, reason = LocalTaskClassifications(self.config, self.root).match(
            f"张三XYZ-1204-171-{TITLE}.mp4", DAY)
        self.assertIsNone(pair)
        self.assertIn("不止一行", reason)

    def test_uses_main_window_default_table_when_no_name_is_configured(self):
        self.write_tasks("1219", self.row())
        self.config.pop("task_table_file_name")
        pair, _ = LocalTaskClassifications(self.config, self.root).match(f"171-{TITLE}.mp4", DAY)
        self.assertEqual(pair, (SHEET, CATEGORY))

    def test_current_loaded_book_can_be_in_a_different_project_than_delivery_and_task_dates(self):
        title = TITLE * 4
        self.write_tasks("1102", self.row(title=title))
        self.config[LOADED_TASK_TABLE_KEY] = str(self.root / "1102" / "tasks.ods")
        basename = f"张三XYZ-1204-171-{title}"[:46] + ".mp4"
        videos = [self.video("[节点处理]" + basename), self.video("[SHANA][节点处理]" + basename, "compressed")]
        result = self.scan_day(*videos)
        self.assertEqual((result["local_classified"], result["pending"]), (2, 0))
        self.assertEqual({item["category"] for item in result["records"]}, {CATEGORY})

    def test_showing_previously_scanned_list_uses_current_table_without_rescanning_drive(self):
        filename = f"张三XYZ-1204-171-{TITLE}.mp4"
        self.assertEqual(self.scan_day(self.video(filename))["pending"], 1)
        self.write_tasks("1102", self.row())
        self.config[LOADED_TASK_TABLE_KEY] = str(self.root / "1102" / "tasks.ods")
        result = stats.daily_quantity_panel_snapshot(self.config, self.root, DAY, {"videos"}, self.state)
        self.assertEqual(result["videos"][0]["category"], CATEGORY)
        self.write_tasks("1102", self.row(category="Heygen 长口播"))
        refreshed = stats.daily_quantity_panel_snapshot(self.config, self.root, DAY, {"videos"}, self.state)
        self.assertEqual(refreshed["videos"][0]["category"], "Heygen 长口播")

    def test_loaded_table_is_checked_once_when_it_is_also_the_named_date_table(self):
        self.write_tasks("1204", self.row())
        self.config[LOADED_TASK_TABLE_KEY] = str(self.root / "1204" / "tasks.ods")
        filename = f"张三XYZ-1204-171-{TITLE}.mp4"
        pair, _ = LocalTaskClassifications(self.config, self.root).match(filename, DAY)
        self.assertEqual(pair, (SHEET, CATEGORY))
        self.write_tasks("1102", self.row(category="Heygen 长口播"))
        self.config[LOADED_TASK_TABLE_KEY] = str(self.root / "1102" / "tasks.ods")
        pair, problem = LocalTaskClassifications(self.config, self.root).match(filename, DAY)
        self.assertIsNone(pair)
        self.assertIn("不止一行", problem)

    def test_saved_scan_can_use_later_ods_edit_offline_and_manual_override_wins(self):
        video = self.video(f"张三XYZ-1204-171-{TITLE}.mp4")
        self.write_tasks("1204", self.row(sheet="", category=""))
        original = self.scan_day(video)["records"][0]
        self.assertFalse(original["category"])
        self.write_tasks("1204", self.row())
        result = stats.inspect_daily_quantity(self.config, self.root, self.state, records=[])
        self.assertEqual(result["records"][0]["category"], CATEGORY)
        self.assertEqual(result["pending"], [])
        result = stats.reconcile_daily_quantity(
            self.config, self.root, state_path=self.state, records=[], only_dates=[DAY], write_cloud=False)
        self.assertEqual(result["counted"], 1)
        stats.update_external_video_records(self.config, self.root, [{
            "id": original["id"], "batch_date": DAY, "batch_slot": "03", "included": True,
            "sheet": SHEET, "category": "实拍自媒体剪辑",
        }], self.state)
        rescanned = self.scan_day(video)
        self.assertEqual(rescanned["records"][0]["category"], "实拍自媒体剪辑")
        self.assertTrue(rescanned["records"][0]["manual_classification"])
