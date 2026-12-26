"""Run all four LEX rules without external data or Google access."""
from copy import deepcopy
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import app_paths
from model import GoogleSheetsHelper as review
from model import TaskSubmissionHelper as task
from model.ReviewSheetLex import DEFAULT_CODE
from model.TableRuleLex import REVIEW_WRITE, TASK_READ, TASK_WRITE, save_rule
from model.TableRuleTrial import (GOOGLE_SAMPLE, ODS_SAMPLE, REVIEW_SAMPLE, SAMPLE_TASK, TASK_SETTINGS,
                                  TEST_SHEET, apply_plan, record_sample, run_trial, sample_for, ods_bytes)
from model.TaskLoading import TaskLoadEngine, TaskLoadRequest
from model.TaskTableSchema import normalize_task_table_schema


class FakeSheet:
    """Stub only the Sheets transport; exercise the actual production planners and executors."""
    def __init__(self, rows, *, change_after_read=False, capacity=1000):
        self.rows = deepcopy(rows)
        self.change_after_read = change_after_read
        self.capacity = capacity
        self.reads, self.edits = 0, 0

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, **kwargs):
        if "range" not in kwargs:
            return SimpleNamespace(execute=lambda: {"sheets": [
                {"properties": {"title": TEST_SHEET, "sheetId": 12,
                                "gridProperties": {"rowCount": self.capacity}}},
            ]})
        def read():
            self.reads += 1
            rows = deepcopy(self.rows)
            if self.change_after_read and self.reads >= 2:
                rows[0][0] = "另一人刚改了表头"
            return {"values": rows}
        return SimpleNamespace(execute=read)

    @staticmethod
    def _cell(a1):
        col, row = re.match(r"([A-Z]+)(\d+)", a1.split("!")[-1]).groups()
        index = 0
        for letter in col:
            index = index * 26 + ord(letter) - 64
        return int(row), index

    def update(self, **kwargs):
        def write():
            start, col = self._cell(kwargs["range"])
            if start + len(kwargs["body"]["values"]) - 1 > self.capacity:
                raise ValueError("Grid capacity exceeded")
            self.rows, _ = apply_plan(self.rows, writes=(
                (i, j, value)
                for i, row in enumerate(kwargs["body"]["values"], start)
                for j, value in enumerate(row, col)))
            self.edits += 1
            return {}
        return SimpleNamespace(execute=write)

    def batchUpdate(self, **kwargs):
        def write():
            body = kwargs["body"]
            if body.get("requests"):
                request = body["requests"][0]
                if "appendDimension" in request:
                    self.capacity += request["appendDimension"]["length"]
                else:
                    bounds = request["insertDimension"]["range"]
                    count = bounds["endIndex"] - bounds["startIndex"]
                    self.capacity += count
                    self.rows, _ = apply_plan(self.rows, writes=[], insert_at=bounds["startIndex"] + 1,
                                              insert_count=count)
                self.edits += 1
            else:
                for update in body["data"]:
                    self.update(**update, body=update).execute()
            return {}
        return SimpleNamespace(execute=write)

    def batchGet(self, **kwargs):
        def read():
            result = []
            for range_ in kwargs["ranges"]:
                row, col = self._cell(range_)
                values = self.rows[row-1] if row <= len(self.rows) else []
                result.append({"values": [[values[col-1]]] if col <= len(values) else []})
            return {"valueRanges": result}
        return SimpleNamespace(execute=read)


class TableRuleLexTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        mounted = patch.object(app_paths, "DATA_ROOT", self.root)
        mounted.start()
        self.addCleanup(mounted.stop)
        schema = patch.object(task, "load_task_table_schema", return_value=normalize_task_table_schema(None))
        schema.start()
        self.addCleanup(schema.stop)
        local_schema = patch("model.TaskTableSchema.load_task_table_schema", return_value=normalize_task_table_schema(None))
        local_schema.start()
        self.addCleanup(local_schema.stop)
        self.sheet_url = "https://docs.google.com/spreadsheets/d/lex_qa_example_sheet/edit#gid=12"

    def test_all_preview_modes_never_access_transport(self):
        with patch.object(review, "load_sheets_service", side_effect=AssertionError("no review network")), \
             patch.object(task, "load_sheets_service", side_effect=AssertionError("no task network")):
            for kind, code, source in (
                ("review_read", DEFAULT_CODE, "google"), ("review_write", REVIEW_WRITE, "google"),
                ("task_read", TASK_READ, "ods"), ("task_read", TASK_READ, "google"),
                ("task_write", TASK_WRITE, "google"),
            ):
                with self.subTest(kind=kind, source=source):
                    snapshot = sample_for(kind, source)
                    before = deepcopy(snapshot)
                    out = run_trial(kind, code, snapshot, source=source, request=record_sample(kind))
                    self.assertGreater(out["count"], 0)
                    self.assertEqual(snapshot, before)
                    self.assertEqual(bool(out["changed"]), kind.endswith("write"))
                    self.assertEqual(out["rows"] == snapshot, not kind.endswith("write"))

    def test_review_write_new_layout_preview_and_real_plan_agree(self):
        values = [["提示"], ["成品链接", "审核人", "交付日"], ["旧数据", "", ""]]
        code = (REVIEW_WRITE.replace("HEADER_ROW = 0", "HEADER_ROW = 2")
                .replace('"提交日期"]', '"提交日期", "交付日"]')
                .replace('"submitter": ["提交人员"]', '"submitter": ["审核人"]'))
        save_rule("review_write", code)
        config = {"review_sheet_url": self.sheet_url, "review_sheet_submitter": "离线审核"}
        preview = run_trial("review_write", code, values, request={"settings": config, "records": [SAMPLE_TASK]})
        fake = FakeSheet(values)
        with patch.object(review, "load_sheets_service", return_value=fake), \
             patch.object(review, "read_review_history", return_value={}), \
             patch.object(review, "remember_review_submissions") as remember:
            self.assertEqual(review.write_review_video_links(config, [SAMPLE_TASK]), 1)
        self.assertEqual(fake.rows, preview["rows"])
        self.assertEqual(fake.rows[3], values[2])
        self.assertEqual(fake.rows[2][1], "离线审核")
        self.assertIn("HYPERLINK", fake.rows[2][0])
        remember.assert_called_once()

    def test_review_write_aborts_before_insert_if_snapshot_changes(self):
        save_rule("review_write", REVIEW_WRITE)
        fake = FakeSheet(REVIEW_SAMPLE, change_after_read=True)
        with patch.object(review, "load_sheets_service", return_value=fake), \
             patch.object(review, "read_review_history", return_value={}), \
             patch.object(review, "remember_review_submissions") as remember:
            with self.assertRaisesRegex(ValueError, "本次未写入"):
                review.write_review_video_links({"review_sheet_url": self.sheet_url}, [SAMPLE_TASK])
        self.assertEqual(fake.edits, 0)
        remember.assert_not_called()

    def test_review_write_bottom_can_append_at_grid_capacity(self):
        code = REVIEW_WRITE.replace('PLACEMENT = "top"', 'PLACEMENT = "bottom"')
        save_rule("review_write", code)
        config = {"review_sheet_url": self.sheet_url, "review_sheet_submitter": "离线审核"}
        values = [REVIEW_SAMPLE[0], ["2026-12-01", "已有人员", "已有链接"]]
        fake = FakeSheet(values, capacity=len(values))
        preview = run_trial("review_write", code, values, request={"settings": config, "records": [SAMPLE_TASK]})
        with patch.object(review, "load_sheets_service", return_value=fake), \
             patch.object(review, "read_review_history", return_value={}), \
             patch.object(review, "remember_review_submissions"):
            self.assertEqual(review.write_review_video_links(config, [SAMPLE_TASK]), 1)
        self.assertEqual(fake.capacity, 3)
        self.assertEqual(fake.rows[:2], values)
        self.assertEqual(fake.rows, preview["rows"])

    def test_task_write_real_submit_verifies_exact_preview_and_keeps_unrelated_cell(self):
        values = [GOOGLE_SAMPLE[0] + ["其他字段"], GOOGLE_SAMPLE[1] + ["不可改"]]
        write_rule = TASK_WRITE.replace("VALUE_MAPS = {}", 'VALUE_MAPS = {"review_status": {"pending": "待复核"}}')
        save_rule("task_read", TASK_READ)
        save_rule("task_write", write_rule)
        config = {**TASK_SETTINGS, "task_submission_sheet_url": self.sheet_url}
        fake = FakeSheet(values)
        with patch.object(task, "load_sheets_service", return_value=fake), \
             patch.object(task, "append_audit_events", return_value=self.root/"audit.jsonl") as log:
            result = {}
            self.assertEqual(task.write_task_submission_links(config, [SAMPLE_TASK], result_report=result), 1)
        preview = run_trial("task_write", write_rule, values, request=record_sample("task_write"))
        self.assertEqual(fake.rows, preview["rows"])
        self.assertEqual(fake.rows[1][4], "待复核")
        self.assertEqual(fake.rows[1][-1], "不可改")
        self.assertEqual(result["failed_files"], [])
        self.assertEqual(result["successful_files"], [SAMPLE_TASK["name"]])
        self.assertEqual(log.call_count, 2)

    def test_task_write_rejects_new_targets_changed_tables_and_formulas(self):
        save_rule("task_read", TASK_READ)
        config = {**TASK_SETTINGS, "task_submission_sheet_url": self.sheet_url}
        for line, changed, message in (
            ('return {"updates": [{"row": 99, "field": "creator", "value": "错行"}]}', False, "不能新增"),
            ('return {"updates": [{"row": 2, "field": "creator", "value": "=1+1"}]}', False, "不允许"),
            ('return {"updates": []}', True, "本次未写入"),
        ):
            with self.subTest(line=line, changed=changed):
                save_rule("task_write", "def main(inputs, ctx):\n    " + line + "\n")
                fake = FakeSheet(GOOGLE_SAMPLE, change_after_read=changed)
                with patch.object(task, "load_sheets_service", return_value=fake), \
                     patch.object(task, "append_audit_events") as log:
                    with self.assertRaisesRegex(ValueError, message):
                        task.write_task_submission_links(config, [SAMPLE_TASK])
                self.assertEqual(fake.edits, 0)
                log.assert_not_called()

    def test_saved_task_read_rules_change_cache_key_without_changing_the_ods(self):
        directory = self.root / "2026-12-05"
        directory.mkdir()
        path = directory / "tasks.ods"
        path.write_bytes(ods_bytes([ODS_SAMPLE[0] + ["第二编号"], ODS_SAMPLE[1] + ["9"]], "任务"))
        schema = normalize_task_table_schema(None)
        engine = TaskLoadEngine(schema_loader=lambda **_: schema, config_reader=lambda _: {},
                                detector=lambda _: "unknown")
        request = TaskLoadRequest(str(self.root), directory.name, "mock")
        save_rule("task_read", TASK_READ)
        self.assertEqual(engine.load(request).tasks[0].task_id, "1")
        self.assertTrue(engine.load(request).table_cached)
        save_rule("task_read", TASK_READ.replace('"task_id": ["任务编号"]', '"task_id": ["第二编号"]'))
        updated = engine.load(request)
        self.assertFalse(updated.table_cached)
        self.assertEqual(updated.tasks[0].task_id, "9")


if __name__ == "__main__":
    unittest.main()
