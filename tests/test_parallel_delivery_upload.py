from contextlib import ExitStack
from datetime import date
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from model import GoogleDriveHelper as drive
from model.BackgroundTasks import BackgroundTaskCanceled, TaskRunContext
from model.DriveUploadQueue import UPLOAD_WORKERS_KEY, upload_workers


class DeliveryUploadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.reports = []
        self.cancel = threading.Event()
        self.context = TaskRunContext(self.cancel, lambda *args: self.reports.append(args), lambda *_: None)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(drive, "get_or_create_remote_folder", return_value="slot"))
        self.resolve = stack.enter_context(patch.object(drive, "get_or_create_remote_folder_path", return_value="target"))

    def files(self, *names):
        paths = [self.root / name for name in names]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"test")
        return paths

    def run_upload(self, paths, **options):
        return drive.upload_routed_changed_files_to_drive_batch(object(),
            [(self.root, paths, Path('.'))], "test-parent", date(2026, 12, 20), "01",
            workers=3, worker_service_factory=object, **options)

    def test_three_independent_uploads_really_overlap_and_results_keep_submission_order(self):
        paths = self.files("one.mp4", "two.mp4", "three.mp4")
        barrier = threading.Barrier(3, timeout=4)
        clients = []

        def sync(client, path, _parent, **_):
            clients.append(client)
            barrier.wait()
            drive._report_upload(path.name, .5)
            return {"id": path.stem}

        with drive.observe_uploads(self.context, len(paths)), patch.object(drive, "sync_file", side_effect=sync):
            result = self.run_upload(paths)
            self.assertEqual(drive.observed_upload_records(), result)
        self.assertEqual(len(set(clients)), 3)
        self.assertEqual([row["id"] for row in result], ["one", "two", "three"])
        self.resolve.assert_called_once()
        self.assertTrue(any("已处理 3/3" in message for message, _ in self.reports))

    def test_same_destination_and_historical_id_do_not_upload_concurrently(self):
        paths = self.files("a/same.mp4", "b/same.mp4", "history.mp4", "other.mp4")
        lock = threading.Lock()
        active = set()
        order = []

        def sync(_client, path, parent, preferred_file_id):
            with lock:
                self.assertNotIn((parent, path.name), active)
                if preferred_file_id:
                    self.assertFalse(active)
                active.add((parent, path.name))
                order.append(path)
            # Hold the lane briefly to expose unguarded overlapping submissions.
            threading.Event().wait(.04)
            with lock:
                active.remove((parent, path.name))
            return {"id": str(path.relative_to(self.root))}

        with patch.object(drive, "sync_file", side_effect=sync):
            result = self.run_upload(paths, preferred_file_ids={"history.mp4": "old-id"})
        self.assertEqual(order, paths)
        self.assertEqual(len(result), 4)

    def test_worker_cancellation_preserves_returned_success(self):
        paths = self.files("confirmed.mp4", "cancelled.mp4")
        started = threading.Barrier(2, timeout=4)

        def sync(_client, path, _parent, **_):
            started.wait()
            if path.stem == "confirmed":
                self.cancel.set()
                return {"id": "confirmed"}
            self.assertTrue(self.cancel.wait(4))
            self.context.check_canceled()

        with drive.observe_uploads(self.context, len(paths)), patch.object(drive, "sync_file", side_effect=sync):
            with self.assertRaises(BackgroundTaskCanceled):
                self.run_upload(paths)
            self.assertEqual([row["id"] for row in drive.observed_upload_records()], ["confirmed"])

    def test_preparation_error_keeps_upload_that_is_already_in_flight(self):
        [path] = self.files("first.mp4")

        def plan():
            yield self.root, [path], Path(".")
            raise ValueError("next file failed during preparation")

        with drive.observe_uploads(self.context, 2), patch.object(drive, "sync_file", return_value={"id": "first"}):
            with self.assertRaisesRegex(ValueError, "preparation"):
                drive.upload_routed_changed_files_to_drive_batch(object(), plan(), "parent",
                    date(2026, 12, 20), "01", workers=3, worker_service_factory=object)
            self.assertEqual([row["id"] for row in drive.observed_upload_records()], ["first"])

    def test_setting_defaults_and_bounds(self):
        self.assertEqual(upload_workers({}), 3)
        self.assertEqual(upload_workers({UPLOAD_WORKERS_KEY: 1}), 1)
        self.assertEqual(upload_workers({UPLOAD_WORKERS_KEY: 30}), 6)

    def test_sdk_workers_reuse_account_snapshot_but_not_connections(self):
        from google_auth_httplib2 import AuthorizedHttp
        from google.oauth2.credentials import Credentials
        from types import SimpleNamespace

        creds = Credentials(token="offline-fixture")
        service = SimpleNamespace(_http=AuthorizedHttp(creds))
        paths = self.files("first.mp4", "second.mp4", "third.mp4")
        barrier = threading.Barrier(3, timeout=4)

        def sync(_client, path, _parent, **_):
            barrier.wait()
            return {"id": path.stem}

        with (patch("model.GoogleAccounts._build_google_service", side_effect=lambda *_: Mock()) as build,
              patch.object(drive, "sync_file", side_effect=sync)):
            records = drive.upload_routed_changed_files_to_drive_batch(service, [(self.root, paths, Path("."))],
                "parent", date(2026, 12, 20), "01", workers=3)
        clones = [call.args[2] for call in build.call_args_list]
        self.assertEqual(len(records), 3)
        self.assertEqual(len({id(credential) for credential in clones}), 3)
        self.assertTrue(all(credential is not creds and credential.token == creds.token for credential in clones))

    def test_settings_form_can_save_concurrency_even_when_upload_is_off(self):
        import json
        from qt_compat import QtCore, QtWidgets
        from PYUI import main_setting_pyui as ui

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps({"run_upload": False, "unrelated": "keep"}), encoding="utf-8")
        with (patch.object(ui, "CONFIG_PATH", config_path),
              patch.object(ui, "migrate_legacy_task_result_config"),
              patch.object(ui, "_write_config_with_rolling_backups") as save,
              patch.object(ui.QMessageBox, "warning", side_effect=AssertionError("unexpected settings warning"))):
            dialog = ui.MainSettingDialog()
            try:
                self.assertTrue(dialog.task_result_upload_workers_spin.isEnabled())
                self.assertEqual(dialog.task_result_upload_workers_spin.value(), 3)
                dialog.task_result_upload_workers_spin.setValue(5)
                dialog.accept()
                settings = save.call_args.args[1]
                self.assertEqual(settings[UPLOAD_WORKERS_KEY], 5)
                self.assertEqual(settings["unrelated"], "keep")
                self.assertFalse(settings["run_upload"])
            finally:
                dialog.deleteLater()
                app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
