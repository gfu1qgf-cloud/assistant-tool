import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtWidgets

from app_plugins.builtin.task_delivery_quick_upload import (
    QuickUploadDialog,
    collect_upload_files,
    upload_quick_files,
    validate_folder_name,
)
from model.TaskResultOrganizer import get_upload_batch


class QuickUploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_batch_boundaries_and_previous_day_slot(self):
        cases = (
            (datetime(2026, 9, 24, 6, 59), (date(2026, 9, 23), "03")),
            (datetime(2026, 9, 24, 7, 0), (date(2026, 9, 24), "01")),
            (datetime(2026, 9, 24, 11, 59), (date(2026, 9, 24), "01")),
            (datetime(2026, 9, 24, 12, 0), (date(2026, 9, 24), "02")),
            (datetime(2026, 9, 24, 17, 59), (date(2026, 9, 24), "02")),
            (datetime(2026, 9, 24, 18, 0), (date(2026, 9, 24), "03")),
        )
        for now, expected in cases:
            self.assertEqual(get_upload_batch({}, now), expected)

    def test_source_plan_preserves_folders_and_rejects_collisions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "素材"
            folder.mkdir()
            (folder / "one.txt").write_text("one", encoding="utf-8")
            direct = root / "two.txt"
            direct.write_text("two", encoding="utf-8")
            plan = collect_upload_files([folder, direct, folder / "one.txt"])
            self.assertEqual(
                {str(relative) for _, relative in plan},
                {str(Path("素材") / "one.txt"), "two.txt"},
            )
            other = root / "other"
            other.mkdir()
            (other / "two.txt").write_text("other", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "同名"):
                collect_upload_files([direct, other / "two.txt"])
        with self.assertRaises(ValueError):
            validate_folder_name("客户/子目录")

    def test_upload_creates_batch_and_named_folder_without_sheets(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mp4"
            source.write_bytes(b"video")
            folder_calls = []

            def folder(_service, parent_id, name):
                folder_calls.append((parent_id, name))
                return f"id-{len(folder_calls)}"

            with patch(
                "app_plugins.builtin.task_delivery_quick_upload.get_upload_batch",
                return_value=(date(2026, 9, 24), "02"),
            ), patch(
                "app_plugins.builtin.task_delivery_quick_upload.load_drive_service",
                return_value=object(),
            ), patch(
                "app_plugins.builtin.task_delivery_quick_upload.get_or_create_remote_folder",
                side_effect=folder,
            ), patch(
                "app_plugins.builtin.task_delivery_quick_upload.sync_file",
                return_value={"action": "uploaded"},
            ) as sync:
                result = upload_quick_files([source], "临时补交", "parent-id")

            self.assertEqual(
                folder_calls,
                [("parent-id", "0924"), ("id-1", "02"), ("id-2", "临时补交")],
            )
            self.assertEqual(sync.call_args.args[2], "id-3")
            self.assertEqual(result["folder_link"], "https://drive.google.com/drive/folders/id-3")
            self.assertEqual(result["uploaded"], 1)

    def test_dialog_shows_batch_and_accepts_multiple_sources(self):
        dialog = QuickUploadDialog()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                first = root / "one.txt"
                second = root / "two.txt"
                first.write_text("1", encoding="utf-8")
                second.write_text("2", encoding="utf-8")
                dialog.sources.add_paths([first, second, first])
                self.assertEqual(len(dialog.sources.paths()), 2)
                self.assertIn("01 截至 12:00", dialog.batch_label.text())
        finally:
            dialog.close()

    def test_dialog_pastes_drive_links_and_keeps_the_shared_resource_key(self):
        dialog = QuickUploadDialog()
        base = "https://drive.google.com/file/d/video-id/view"
        try:
            with patch.object(QtWidgets.QInputDialog, "getMultiLineText", return_value=(
                base + "\n" + base + "?resourcekey=0-share-key\n"
                "https://drive.google.com/drive/folders/folder-id", True,
            )):
                dialog.add_links.click()
            dialog.name_edit.setText("网盘补交")
            submitted = []
            dialog.upload_requested.connect(lambda name, paths: submitted.append((name, paths)))
            dialog.upload_button.click()
            self.assertEqual(submitted, [("网盘补交", [
                base + "?resourcekey=0-share-key", "https://drive.google.com/drive/folders/folder-id",
            ])])
            self.assertNotIn("0-share-key", dialog.sources.item(0).text())
            dialog.set_busy(True)
            self.assertFalse(dialog.add_links.isEnabled())
        finally:
            dialog.close()

    def test_download_link_is_typed_and_not_shown_with_its_signature(self):
        dialog = QuickUploadDialog()
        try:
            url = "https://files.example.com/a.zip?signature=synthetic"
            with patch.object(QtWidgets.QInputDialog, "getMultiLineText", return_value=(url, True)):
                dialog.add_downloads.click()
            dialog.sources.add_drive_links(["https://drive.google.com/file/d/drive-file/view"])
            self.assertEqual(dialog.sources.paths()[0], {"download_url": url})
            self.assertNotIn("signature", dialog.sources.item(0).text())
            self.assertEqual(dialog.sources.count(), 2)
        finally:
            dialog.close()

    def test_partial_failure_is_reported_and_other_files_continue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "one.txt"
            second = root / "two.txt"
            first.write_text("1", encoding="utf-8")
            second.write_text("2", encoding="utf-8")

            def fake_sync(_service, local, _parent):
                if local.name == "one.txt":
                    raise OSError("temporary network error")
                return {"action": "skipped_same"}

            with patch(
                "app_plugins.builtin.task_delivery_quick_upload.get_upload_batch",
                return_value=(date(2026, 9, 24), "03"),
            ), patch(
                "app_plugins.builtin.task_delivery_quick_upload.load_drive_service",
                return_value=object(),
            ), patch(
                "app_plugins.builtin.task_delivery_quick_upload.get_or_create_remote_folder",
                side_effect=["date", "slot", "target"],
            ), patch(
                "app_plugins.builtin.task_delivery_quick_upload.sync_file",
                side_effect=fake_sync,
            ) as sync:
                result = upload_quick_files([first, second], "补交", "parent")
            self.assertEqual(sync.call_count, 2)
            self.assertEqual(result["skipped"], 1)
            self.assertEqual(len(result["failures"]), 1)
            self.assertIn("one.txt", result["failures"][0])

    def test_same_target_subfolder_is_prepared_once_and_one_worker_stays_serial(self):
        from google_auth_httplib2 import AuthorizedHttp
        from google.oauth2.credentials import Credentials

        module = "app_plugins.builtin.task_delivery_quick_upload."
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "素材"
            source.mkdir()
            for name in ("one.mp4", "two.mp4", "three.mp4"):
                (source / name).write_bytes(b"video")
            service = SimpleNamespace(_http=AuthorizedHttp(Credentials(token="offline-fixture")))
            results = []
            with (patch(module + "load_drive_service", return_value=service),
                  patch(module + "get_or_create_remote_folder", side_effect=["day", "slot", "target"]),
                  patch(module + "get_or_create_remote_folder_path", return_value="child") as folder,
                  patch(module + "sync_file", return_value={"action": "uploaded"}) as sync,
                  patch("model.GoogleAccounts._build_google_service") as build):
                result = upload_quick_files([source], "补交", "parent", workers=1,
                    progress=lambda done, total, label: results.append((done, total)))
            folder.assert_called_once_with(service, "target", Path("素材"))
            self.assertEqual([(client, parent) for client, _file, parent in
                              (call.args for call in sync.call_args_list)], [(service, "child")] * 3)
            self.assertEqual(results, [(1, 3), (2, 3), (3, 3)])
            self.assertEqual(result["uploaded"], 3)
            build.assert_not_called()

    def test_cancel_during_parallel_upload_keeps_known_success_and_stops_submission(self):
        from google_auth_httplib2 import AuthorizedHttp
        from google.oauth2.credentials import Credentials
        from threading import Barrier

        module = "app_plugins.builtin.task_delivery_quick_upload."
        canceled, started = Event(), Barrier(2, timeout=4)
        service = SimpleNamespace(_http=AuthorizedHttp(Credentials(token="offline-fixture")))

        def sync(_client, local, _parent):
            started.wait()
            if local.name == "a.mp4":
                canceled.set()
                return {"action": "uploaded"}
            self.assertTrue(canceled.wait(4))
            from model.BackgroundTasks import BackgroundTaskCanceled
            raise BackgroundTaskCanceled()

        with tempfile.TemporaryDirectory() as directory:
            sources = [Path(directory) / f"{letter}.mp4" for letter in "abcd"]
            for source in sources:
                source.write_bytes(b"video")
            with (patch(module + "load_drive_service", return_value=service),
                  patch(module + "get_or_create_remote_folder", side_effect=["day", "slot", "target"]),
                  patch("model.GoogleAccounts._build_google_service", side_effect=lambda *_: Mock()),
                  patch(module + "sync_file", side_effect=sync) as send):
                result = upload_quick_files(sources, "补交", "parent", workers=2, cancelled=canceled.is_set)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(result["uploaded"], 1)
        self.assertIn("剩余 3 项", result["failures"][0])


if __name__ == "__main__":
    unittest.main()
