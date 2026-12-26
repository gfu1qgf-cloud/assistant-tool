"""Offline regressions for metadata-only Google Drive imports."""

from copy import deepcopy
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

from app_plugins.builtin.task_delivery_quick_upload import upload_quick_files
from model.BackgroundTasks import BackgroundTaskResultError, TaskRunContext
from model.GoogleDriveHelper import GOOGLE_FOLDER_MIME as FOLDER, GOOGLE_SHORTCUT_MIME as SHORTCUT
from model.TaskDeliveryBackground import run_quick_upload
from model.TaskDriveCopy import parse_drive_source


FILE_LINK = "https://drive.google.com/file/d/source-file/view"
FOLDER_LINK = "https://drive.google.com/drive/folders/source-folder"
MODULE = "app_plugins.builtin.task_delivery_quick_upload"
BACKGROUND = "model.TaskDeliveryBackground"


class Request:
    def __init__(self, action):
        self.headers = {}
        self.action = action

    def execute(self):
        return deepcopy(self.action(self.headers))


class Drive:
    def __init__(self):
        self.rows = {}
        self.calls = []
        self.fail_copy = set()
        self.single_entry_pages = set()
        self.add("destination", "归档", FOLDER)
        self.add("source-folder", "参考素材", FOLDER)
        self.add("source-file", "sample.mp4", "video/mp4")

    def add(self, key, name, mime, parent="", **more):
        self.rows[key] = {"id": key, "name": name, "mimeType": mime, "version": "1",
                          "parents": [parent] if parent else [], **more}

    def files(self):
        return self

    def get(self, **kw):
        def read(headers):
            self.calls.append(("get", kw, dict(headers)))
            if kw["fileId"] not in self.rows:
                raise HttpError(Response({"status": "404"}), b"{}", uri="https://example.invalid")
            return self.rows[kw["fileId"]]
        return Request(read)

    def list(self, **kw):
        def read(headers):
            self.calls.append(("list", kw, dict(headers)))
            parent = re.match(r"'([^']+)' in parents", kw["q"])[1]
            by_name = re.search(r" and name = '(.*)'", kw["q"])
            rows = [row for row in self.rows.values()
                    if parent in row["parents"] and (not by_name or by_name[1] == row["name"])]
            if parent in self.single_entry_pages and not by_name:
                index = int(kw.get("pageToken") or 0)
                return {"files": rows[index:index + 1],
                        "nextPageToken": str(index + 1) if len(rows) > index + 1 else None}
            return {"files": rows}
        return Request(read)

    def create(self, **kw):
        return Request(lambda headers: self.write("create", kw, headers))

    def copy(self, **kw):
        return Request(lambda headers: self.write("copy", kw, headers))

    def write(self, operation, kw, headers):
        self.calls.append((operation, kw, dict(headers)))
        if kw.get("fileId") in self.fail_copy:
            raise TimeoutError("synthetic timeout")
        body = kw["body"]
        key = f"generated-{len(self.rows)}"
        self.add(key, body["name"], body.get("mimeType") or self.rows[kw["fileId"]]["mimeType"],
                 body["parents"][0], appProperties=body.get("appProperties", {}))
        return self.rows[key]

    def calls_for(self, method):
        return [(kw, headers) for name, kw, headers in self.calls if name == method]

    def named(self, parent, name):
        return [row for row in self.rows.values() if parent in row["parents"] and row["name"] == name]


class DriveCopyTests(unittest.TestCase):
    def setUp(self):
        self.drive = Drive()
        self.context = TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)
        loader = patch(MODULE + ".load_drive_service", return_value=self.drive)
        self.load = loader.start()
        self.addCleanup(loader.stop)
        self.batch = {"batch_date": "2026-12-16", "batch_slot": "03"}

    def run_job(self, *sources, name="交付", parent="destination"):
        return run_quick_upload({"name": name, "parent_folder": parent, "sources": sources, **self.batch}, self.context)

    def target_id(self, result):
        return result["folder_link"].rsplit("/", 1)[-1]

    def test_recognizes_supported_links_without_accepting_other_hosts_or_invalid_keys(self):
        for url in (
            FILE_LINK, FOLDER_LINK, "https://drive.google.com/drive/u/0/folders/source-folder",
            "https://drive.google.com/open?id=source-file", "https://docs.google.com/document/d/source-file/edit",
        ):
            with self.subTest(url=url):
                self.assertTrue(parse_drive_source(url).file_id.startswith("source-"))
        for url in (
            "https://drive.google.com.attacker.invalid/file/d/source-file/view",
            "https://drive.google.com@localhost/file/d/source-file/view",
            "https://others.invalid/?id=source-file",
            FILE_LINK + "?resourcekey=invalid%0aheader",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                parse_drive_source(url)

    def test_link_only_background_job_never_allocates_local_work_space_or_uploads_bytes(self):
        with (patch(BACKGROUND + ".upload_work_directory", side_effect=AssertionError("local snapshot")),
              patch(BACKGROUND + ".require_snapshot_space", side_effect=AssertionError("disk check")),
              patch(BACKGROUND + ".copy_if_ready_and_updated", side_effect=AssertionError("local copy")),
              patch(MODULE + ".sync_file", side_effect=AssertionError("media upload"))):
            result = self.run_job(FILE_LINK + "?resourcekey=0-share")
        self.load.assert_called_once_with()
        self.assertEqual((result["uploaded"], result["copied"], result["batch"]), (0, 1, "1216/03"))
        [(request, headers)] = self.drive.calls_for("copy")
        self.assertEqual(request["fileId"], "source-file")
        self.assertEqual(request["body"]["parents"], [self.target_id(result)])
        self.assertTrue(request["supportsAllDrives"])
        self.assertNotIn("media_body", request)
        self.assertEqual(headers["X-Goog-Drive-Resource-Keys"], "source-file/0-share")
        self.assertFalse(self.drive.rows["source-file"]["parents"])
        self.assertNotEqual(self.drive.named(self.target_id(result), "sample.mp4")[0]["id"], "source-file")

    def test_shared_folder_preserves_subfolders_empty_folders_and_all_pages(self):
        self.drive.rows["source-folder"]["driveId"] = "shared-drive-id"
        self.drive.single_entry_pages.add("source-folder")
        self.drive.add("nested", "人物", FOLDER, "source-folder")
        self.drive.add("empty", "空目录", FOLDER, "source-folder")
        self.drive.add("image", "参考图.png", "image/png", "nested", resourceKey="0-child")
        result = self.run_job(FOLDER_LINK + "?resourcekey=0-folder")
        self.assertEqual((result["copied"], result["cloud_folders"]), (1, 3))
        [base] = self.drive.named(self.target_id(result), "参考素材")
        [nested] = self.drive.named(base["id"], "人物")
        self.assertTrue(self.drive.named(base["id"], "空目录"))
        self.assertTrue(self.drive.named(nested["id"], "参考图.png"))
        pages = [(kw, headers) for kw, headers in self.drive.calls_for("list")
                 if kw["q"].startswith("'source-folder' in parents")]
        self.assertEqual([kw["pageToken"] for kw, _ in pages], [None, "1"])
        self.assertEqual(pages[0][0]["driveId"], "shared-drive-id")
        self.assertEqual(pages[0][1]["X-Goog-Drive-Resource-Keys"], "source-folder/0-folder")
        self.assertEqual(self.drive.calls_for("copy")[0][1]["X-Goog-Drive-Resource-Keys"], "image/0-child")

    def test_resubmit_skips_copy_and_new_versions_never_overwrite(self):
        first = self.run_job(FILE_LINK)
        second = self.run_job(FILE_LINK + "?usp=sharing")
        self.assertEqual(second["folder_link"], first["folder_link"])
        self.assertEqual((second["copied"], second["skipped"]), (0, 1))
        self.drive.rows["source-file"]["version"] = "2"
        with self.assertRaisesRegex(BackgroundTaskResultError, "未覆盖"):
            self.run_job(FILE_LINK)
        self.assertEqual(len(self.drive.calls_for("copy")), 1)

    def test_protected_items_and_shortcuts_are_reported_but_other_files_copy(self):
        self.drive.add("protected", "封锁.mp4", "video/mp4", "source-folder", capabilities={"canCopy": False})
        self.drive.add("shortcut", "快捷项目", SHORTCUT, "source-folder")
        self.drive.add("allowed", "可以复制.mp4", "video/mp4", "source-folder")
        with self.assertRaises(BackgroundTaskResultError) as error:
            self.run_job(FOLDER_LINK)
        result = error.exception.result
        self.assertEqual(result["copied"], 1)
        self.assertEqual(len(result["failures"]), 2)
        self.assertIn("不允许", result["failures"][0])
        self.assertIn("快捷方式", result["failures"][1])
        self.assertEqual([kw["fileId"] for kw, _ in self.drive.calls_for("copy")], ["allowed"])

    def test_missing_permission_never_creates_destination_folders(self):
        with self.assertRaisesRegex(ValueError, "把源共享给该账号"):
            self.run_job(FILE_LINK.replace("source-file", "missing"))
        self.assertFalse(self.drive.calls_for("create"))

    def test_cannot_archive_into_the_source_tree(self):
        self.drive.add("destination-subfolder", "目标", FOLDER, "source-folder")
        with self.assertRaisesRegex(ValueError, "源文件夹"):
            self.run_job(FOLDER_LINK, parent="destination-subfolder")
        self.assertFalse(self.drive.calls_for("create"))

    def test_unknown_write_result_is_not_retried_and_does_not_submit_later_copies(self):
        self.drive.add("second-file", "other.mp4", "video/mp4")
        self.drive.fail_copy.add("source-file")
        with self.assertRaisesRegex(BackgroundTaskResultError, "核对") as error:
            self.run_job(FILE_LINK, FILE_LINK.replace("source-file", "second-file"))
        self.assertEqual(error.exception.result["copied"], 0)
        self.assertEqual([kw["fileId"] for kw, _ in self.drive.calls_for("copy")], ["source-file"])

    def test_mixed_local_and_cloud_sources_share_one_archive_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "local.mp4"
            source.write_bytes(b"local data")
            settled = time.time() - 3600
            os.utime(source, (settled, settled))

            def upload(_service, path, parent):
                self.assertNotEqual(path, source)
                self.assertEqual(path.read_bytes(), b"local data")
                self.assertEqual(path.name, source.name)
                return {"action": "uploaded"}

            with (patch(BACKGROUND + ".upload_work_directory", return_value=Path(tmp) / "snapshots" / "run"),
                  patch(BACKGROUND + ".require_snapshot_space"),
                  patch(MODULE + ".sync_file", side_effect=upload) as local):
                result = self.run_job(str(source), FILE_LINK)
            self.assertEqual(local.call_args.args[2], self.target_id(result))
            self.assertEqual((result["uploaded"], result["copied"]), (1, 1))
            self.assertTrue(source.exists())

    def test_mixed_target_name_collision_is_rejected_before_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sample.mp4"
            source.write_bytes(b"local")
            with self.assertRaisesRegex(ValueError, "同名"):
                upload_quick_files([source, FILE_LINK], "交付", "destination")
        self.assertFalse(self.drive.calls_for("copy"))
        self.assertFalse(self.drive.calls_for("create"))
