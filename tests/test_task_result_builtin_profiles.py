from contextlib import redirect_stdout
from copy import deepcopy
from datetime import date
from io import StringIO
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from odf.opendocument import OpenDocumentSpreadsheet
from odf.table import Table, TableCell, TableRow
from odf.text import P

from app_paths import APP_ROOT
from model.FirstRun import initial_settings
from model.TaskExportProfiles import resolve_task_export_profiles
from model.TaskResultOrganizer import run_task_result_organizer, task_uses_oral_source_dir
from model.TaskTableSchema import normalize_task_table_schema


class BuiltinTaskExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / "1102"
        self.project.mkdir()
        self.day = date(2026, 11, 2)

    def write_table(self, rows):
        headers = ("任务编号", "任务类型", "任务标题")
        table = Table(name="任务")
        for values in (headers, *rows):
            line = TableRow()
            for value in values:
                cell = TableCell()
                cell.addElement(P(text=value))
                line.addElement(cell)
            table.addElement(line)
        sheet = OpenDocumentSpreadsheet()
        sheet.spreadsheet.addElement(table)
        sheet.save(str(self.project / "tasks.ods"))
        return normalize_task_table_schema({"fields": {
            key: {"aliases": [header]}
            for key, header in zip(("task_id", "task_type", "task_name"), headers)
        }})

    def source(self, relative, content):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        stable_time = time.time() - 30
        os.utime(path, (stable_time, stable_time))
        return path

    def organize(self, schema, **overrides):
        settings = initial_settings(APP_ROOT, task_path=self.root)
        self.assertNotIn("task_export_profiles", settings)
        self.assertIs(settings.get("run_upload"), False)
        settings.update(overrides)
        before = deepcopy(settings)
        with (patch("model.OdsHelper.load_task_table_schema", return_value=schema),
              patch("model.TaskResultOrganizer.load_drive_service") as drive,
              redirect_stdout(StringIO()) as log):
            result = run_task_result_organizer([self.day], self.root, settings)
        drive.assert_not_called()
        self.assertEqual(result["uploaded_file_count"], 0)
        self.assertEqual(settings, before)
        return result, log.getvalue()

    def results(self):
        directory = self.project / "result"
        return {path.relative_to(directory).as_posix(): path.read_bytes()
                for path in directory.rglob("*") if path.is_file()}

    def test_new_profile_organizes_standard_types_without_cloud_access(self):
        schema = self.write_table([
            ("101", "口播", "口播正片"), ("102", "reels", "短片"),
            ("103", "祷告词", "祷告"), ("104", "sora2", "素材"),
            ("105", "口播", "还未完成"), ("106", "未知类型", "未配置"),
        ])
        original = self.source("口播/101/2026年11月2日-口播.mp4", b"oral")
        self.source("口播/101/2026年11月2日-口播2.mp4", b"secondary")
        self.source("reels/102/2026年11月2日-reels11.mp4", b"revision 11")
        self.source("reels/102/2026年11月2日-reels12.mp4", b"revision 12")
        self.source("reels/103/a.mp4", b"prayer a")
        self.source("reels/103/parts/b.mp4", b"prayer b")
        self.source("reels/104/assets/clip.mp4", b"nested clip")
        self.source("口播/105/video (1).mp4", b"unconfirmed segment")
        result, log = self.organize(schema)
        self.assertEqual(result["changed_file_count"], 5)
        self.assertEqual(self.results(), {
            "101-口播正片.mp4": b"oral", "102-短片.mp4": b"revision 12",
            "103-祷告-1.mp4": b"prayer a", "103-祷告-2.mp4": b"prayer b",
            "104-素材/assets/clip.mp4": b"nested clip",
        })
        self.assertEqual(original.read_bytes(), b"oral")
        self.assertNotIn("已跳过：口播", log)
        self.assertIn("已跳过：未知类型", log)
        self.assertEqual(self.organize(schema)[0]["changed_file_count"], 0)

    def test_user_rule_replaces_one_type_without_losing_other_defaults(self):
        schema = self.write_table([("101", "口播", "甲"), ("102", "reels", "乙"),
                                   ("103", "祷告词", "丙")])
        self.source("口播/101/2026年11月2日-口播.mp4", b"not selected")
        self.source("自定义/101/完成.mp4", b"custom")
        self.source("reels/102/2026年11月2日-reels.mp4", b"standard")
        self.source("reels/103/part.mp4", b"opted out")
        self.organize(schema, task_export_profiles={
            "口播": {"task_dir": "自定义", "candidate_names": ["完成.mp4"],
                     "output_name_template": "{task_id}-完成.mp4"},
            "祷告词": None,
        })
        self.assertEqual(self.results(), {"101-完成.mp4": b"custom", "102-乙.mp4": b"standard"})

    def test_review_routing_uses_the_same_effective_source(self):
        task = SimpleNamespace(task_type="口播")
        self.assertTrue(task_uses_oral_source_dir(task, {"task_export_profiles": {}}))
        self.assertFalse(task_uses_oral_source_dir(task, {"task_export_profiles": {"口播": {}}}))
        self.assertFalse(task_uses_oral_source_dir(task, {"task_export_profiles": {"口播": {"task_dir": "reels"}}}))

    def test_default_profiles_are_detached(self):
        profiles = resolve_task_export_profiles()
        profiles["口播"]["candidate_names"].clear()
        self.assertTrue(resolve_task_export_profiles()["口播"]["candidate_names"])
