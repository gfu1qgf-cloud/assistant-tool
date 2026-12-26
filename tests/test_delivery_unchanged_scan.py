from contextlib import redirect_stdout
from datetime import date
import io
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from model import TaskResultFileGuard as guard
from model.TaskResultExporter import ExportScan, copy_if_updated, export_one_date
from model.TaskResultOrganizer import (
    load_pending_changed_file_batches, run_task_result_organizer, save_pending_changed_file_batches,
)


DAY = date(2026, 11, 2)


class ExportScanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "1102"
        self.project.mkdir()
        (self.project / "tasks.ods").touch()
        self.result = self.project / "result"
        self.older = time.time_ns() - 20_000_000_000
        self.config = {"run_upload": False, "task_result_pending_file": str(self.root / "pending.json"),
                       "task_export_profiles": {"口播": {"mode": "single", "task_dir": "口播",
                           "candidate_names": ["ready.mp4"], "output_name_template": "{task_id}.mp4"}}}
        self.rows = []

    def row(self, number, *, finished=True):
        task = SimpleNamespace(task_id=str(number), task_type="口播", task_name="sample",
                               admin="", creator="", task_date="1102")
        self.rows.append(task)
        source = self.project / "口播" / task.task_id / "ready.mp4"
        output = self.result / f"{task.task_id}.mp4"
        if finished:
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(b"video for testing")
            os.utime(source, ns=(self.older, self.older))
        return source, output

    def export(self, scan=None):
        with patch("model.TaskResultExporter.ReadTaskOds", return_value=self.rows):
            return export_one_date(DAY, base_dir=self.root, config=self.config, scan=scan)

    def test_unchanged_videos_skip_open_and_log_once(self):
        for number in range(80):
            source, output = self.row(number)
            copy_if_updated(source, output)
        scan = ExportScan(fast=True)
        logs = io.StringIO()
        with (patch.object(guard, "read_without_writer", side_effect=AssertionError("old video was opened")),
              redirect_stdout(logs)):
            result = self.export(scan)
        self.assertEqual(result.updated_files, [])
        self.assertEqual((scan.skipped, scan.fast_skipped), (80, 80))
        self.assertEqual(logs.getvalue().count("跳过"), 1)

    def test_same_size_new_mtime_is_copied_and_recent_or_empty_file_is_deferred(self):
        source, output = self.row(1)
        copy_if_updated(source, output)
        source.write_bytes(b"VIDEO FOR TESTING")
        os.utime(source, ns=(self.older + 5_000_000_000, self.older + 5_000_000_000))
        recent, recent_out = self.row(2)
        recent.write_bytes(b"recent")
        empty, empty_out = self.row(3)
        empty.write_bytes(b"")
        with patch.object(guard, "read_without_writer", wraps=guard.read_without_writer) as opened:
            result = self.export(ExportScan(fast=True))
        self.assertEqual(result.updated_files, [output])
        self.assertEqual(output.read_bytes(), b"VIDEO FOR TESTING")
        self.assertFalse(recent_out.exists())
        self.assertFalse(empty_out.exists())
        self.assertGreaterEqual(opened.call_count, 4)

    def test_waiting_upload_still_checks_source_writer_and_keeps_pending(self):
        source, output = self.row(1)
        copy_if_updated(source, output)
        config = {**self.config, "run_upload": True}
        save_pending_changed_file_batches(config, self.root, [DAY], [(self.result, [output])])

        def busy(path):
            if Path(path) == source:
                raise guard.FileStillWritingError("still writing")
            raise AssertionError("pending old output must not be read for upload")

        with (patch("model.TaskResultExporter.ReadTaskOds", return_value=self.rows),
              patch.object(guard, "read_without_writer", side_effect=busy),
              patch("model.TaskResultOrganizer.pending_review_recovery_records", return_value=[]),
              patch("model.TaskResultOrganizer.load_drive_service") as drive):
            result = run_task_result_organizer([DAY], self.root, config)
        drive.assert_not_called()
        self.assertEqual(result["deferred_file_count"], 1)
        self.assertEqual(load_pending_changed_file_batches(config, self.root, [DAY]), [(self.result, [output])])

    def test_missing_task_directories_do_not_probe_every_profile_filename(self):
        for number in range(90):
            self.row(number, finished=False)
        with patch("model.TaskResultExporter.first_existing_file",
                   side_effect=AssertionError("filename probe in absent directory")):
            result = self.export(ExportScan(fast=True))
        self.assertEqual(result.updated_files, [])

    def test_pending_hardlink_alias_cannot_take_fast_path(self):
        source, output = self.row(1)
        copy_if_updated(source, output)
        alias = self.result / "waiting.mp4"
        os.link(output, alias)
        policy = ExportScan(fast=True, pending=[alias])
        self.assertFalse(policy.unchanged(source, output))
