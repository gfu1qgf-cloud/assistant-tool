import copy
import importlib.util
from io import BytesIO
import os
from pathlib import Path
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from qt_compat import QtCore, QtGui, QtWidgets
from model.BackgroundTasks import BackgroundTaskManager, BackgroundTaskResultError
from app_plugins.builtin.smart_video_editor.task_import import import_files, run_task_import
from app_plugins.builtin.smart_video_editor.timeline_review import SmartVideoTimelineReview


class TaskImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.task = self.root / "任务根目录"
        self.external = self.root / "外部"
        self.task.mkdir(); self.external.mkdir()

    def video(self, name="新片段.mp4", data=b"original video bytes"):
        path = self.external / name
        path.write_bytes(data)
        return path

    def archive(self, entries, name="素材.zip"):
        path = self.external / name
        with ZipFile(path, "w") as archive:
            for filename, content in entries:
                archive.writestr(filename, content)
        return path

    def test_video_is_moved_to_root_and_duplicate_inputs_move_only_once(self):
        source = self.video()
        result = import_files([str(source), str(source)], str(self.task))
        self.assertEqual(result["failed"], [])
        self.assertEqual(len(result["completed"]), 1)
        self.assertEqual((self.task / source.name).read_bytes(), b"original video bytes")
        self.assertFalse(source.exists())
        self.assertFalse(list(self.task.glob(".smart-import-*")))

    def test_collision_does_not_overwrite_and_existing_file_in_root_is_noop(self):
        source = self.video()
        original = self.task / source.name
        original.write_bytes(b"keep old")
        result = import_files([str(source)], str(self.task))
        self.assertEqual(original.read_bytes(), b"keep old")
        self.assertEqual((self.task / "新片段 (2).mp4").read_bytes(), b"original video bytes")
        self.assertEqual(result["completed"][0]["action"], "moved")
        result = import_files([str(original)], str(self.task))
        self.assertEqual(result["completed"][0]["action"], "already")

    def test_failed_publication_keeps_external_original_and_cleans_stage(self):
        source = self.video()
        with patch("app_plugins.builtin.smart_video_editor.task_import._publish", side_effect=OSError("disk failed")):
            result = import_files([str(source)], str(self.task))
        self.assertEqual(len(result["failed"]), 1)
        self.assertTrue(source.is_file())
        self.assertEqual(list(self.task.iterdir()), [])

    def test_cancellation_during_copy_keeps_source_and_removes_partial_copy(self):
        source = self.video(data=b"v" * (3 * 1024 * 1024))
        calls = []
        def check():
            calls.append(None)
            if len(calls) >= 3:
                raise InterruptedError("cancel test")
        with self.assertRaises(InterruptedError):
            import_files([str(source)], str(self.task), check=check)
        self.assertEqual(source.stat().st_size, 3 * 1024 * 1024)
        self.assertEqual(list(self.task.iterdir()), [])

    def test_changed_source_is_never_deleted(self):
        source = self.video(data=b"v" * (2 * 1024 * 1024))
        changed = []
        def check():
            if not changed:
                changed.append(None)
            elif len(changed) == 1:
                source.write_bytes(b"replaced externally")
                changed.append(None)
        result = import_files([str(source)], str(self.task), check=check)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(source.read_bytes(), b"replaced externally")

    def test_zip_merges_directly_into_root_preserves_structure_and_original_archive(self):
        (self.task / "video.mp4").write_bytes(b"old")
        archive = self.archive([("video.mp4", b"new"), ("参考图/1.png", b"image"), ("说明.txt", "文字")])
        before = archive.read_bytes()
        result = import_files([str(archive)], str(self.task))
        self.assertEqual(result["failed"], [])
        self.assertEqual((self.task / "video.mp4").read_bytes(), b"old")
        self.assertEqual((self.task / "video (2).mp4").read_bytes(), b"new")
        self.assertEqual((self.task / "参考图" / "1.png").read_bytes(), b"image")
        self.assertEqual((self.task / "说明.txt").read_text(encoding="utf8"), "文字")
        self.assertEqual(archive.read_bytes(), before)
        self.assertFalse((self.task / archive.stem).exists())

    def test_tar_uses_existing_decoder(self):
        tar_path = self.external / "素材.tar.gz"
        with tarfile.open(tar_path, "w:gz") as archive:
            entry = tarfile.TarInfo("tar/video.mp4")
            entry.size = 3
            archive.addfile(entry, BytesIO(b"tar"))
        result = import_files([str(tar_path)], str(self.task))
        self.assertEqual(result["failed"], [])
        self.assertEqual((self.task / "tar/video.mp4").read_bytes(), b"tar")
    @unittest.skipUnless(importlib.util.find_spec("py7zr"), "Installed runtime lacks optional 7z decoder")
    def test_seven_zip_uses_existing_decoder_when_available(self):
        from py7zr import SevenZipFile
        payload = self.video("payload.mp4", b"seven")
        archive_path = self.external / "素材.7z"
        with SevenZipFile(archive_path, "w") as archive:
            archive.write(payload, "seven/video.mp4")
        result = import_files([str(archive_path)], str(self.task))
        self.assertEqual(result["failed"], [])
        self.assertEqual((self.task / "seven/video.mp4").read_bytes(), b"seven")
        self.assertTrue(archive_path.exists())

    def test_unsafe_archive_rejected_before_any_files_are_published(self):
        for filename in ("../outside.txt", "C:/absolute.mp4", "nested/../../escape", "CON.txt"):
            archive = self.archive([("safe.mp4", b"safe"), (filename, b"bad")])
            result = import_files([str(archive)], str(self.task))
            self.assertEqual(len(result["failed"]), 1)
            self.assertTrue(archive.exists())
            self.assertEqual(list(self.task.iterdir()), [])

    def test_archive_link_and_directory_conflict_do_not_overwrite(self):
        path = self.external / "link.zip"
        with ZipFile(path, "w") as archive:
            entry = ZipInfo("link")
            entry.create_system = 3
            entry.external_attr = 0o120777 << 16
            archive.writestr(entry, "outside")
        self.assertTrue(import_files([str(path)], str(self.task))["failed"])
        existing = self.task / "folder"
        existing.write_bytes(b"old")
        archive = self.archive([("folder/image.png", b"image")])
        self.assertTrue(import_files([str(archive)], str(self.task))["failed"])
        self.assertEqual(existing.read_bytes(), b"old")

    def test_bad_and_unsupported_archives_keep_originals(self):
        for name in ("broken.zip", "unsupported.rar"):
            source = self.video(name, b"bad archive")
            self.assertTrue(import_files([str(source)], str(self.task))["failed"])
            self.assertTrue(source.exists())
            self.assertEqual(list(self.task.iterdir()), [])

    def test_missing_seven_zip_dependency_reports_actionable_error(self):
        archive = self.video("missing-decoder.7z", b"archive placeholder")
        with patch.dict("sys.modules", {"model.InventorySevenZip": None}):
            result = import_files([str(archive)], str(self.task))
        self.assertIn("7z解码依赖", result["failed"][0]["error"])
        self.assertTrue(archive.exists())

    def test_missing_task_root_and_current_review_source_are_not_moved(self):
        source = self.video()
        for root in ("", str(self.root / "missing")):
            with self.assertRaises(ValueError):
                import_files([str(source)], root)
        result = import_files([str(source)], str(self.task), blocked_sources=[str(source)])
        self.assertTrue(result["failed"])
        self.assertTrue(source.exists())

    def test_partial_batch_reports_successful_paths_with_failure(self):
        video = self.video()
        bad = self.video("bad.zip", b"bad")
        context = SimpleNamespace(check_canceled=lambda: None, log=lambda _: None, report=lambda *_: None)
        with self.assertRaises(BackgroundTaskResultError) as raised:
            run_task_import({"sources": [str(video), str(bad)], "task_root": str(self.task)}, context)
        result = raised.exception.result
        self.assertEqual(len(result["completed"]), 1)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["paths"], [str(self.task / video.name)])


class PreviewImportUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.task = self.root / "task"; self.task.mkdir()
        self.other = self.root / "other"; self.other.mkdir()
        self.external = self.root / "incoming.mp4"; self.external.write_bytes(b"incoming")
        self.patches = [patch("app_plugins.builtin.smart_video_editor.timeline_review.FfplayReviewSurface.prepare"),
                        patch("app_plugins.builtin.smart_video_editor.timeline_review.WaveformLoader.load_task"),
                        patch("app_plugins.builtin.smart_video_editor.timeline_review._media_shape", return_value=(160, 284, 10))]
        for item in self.patches: item.start()
        self.manager = BackgroundTaskManager(history_path=self.root / "background.json", max_parallel=2)
        self.services = SimpleNamespace(background_tasks=self.manager,
            submit_background_task=lambda **kw: self.manager.submit(owner="smart_video_editor", **kw))
        from test_smart_playback_controls import bundle
        value = bundle(self.task / "existing.mp4", self.task / "second.mp4")
        value["tasks"][0]["task_dir"] = str(self.task)
        self.review = SmartVideoTimelineReview(value, import_services=self.services)
        self.review.resize(1366, 850); self.review.show()
        self.app.processEvents()

    def tearDown(self):
        self.wait(lambda: not self.manager.is_busy())
        if self.review is not None:
            self.review.close_player(); self.review.close(); self.review.deleteLater()
        self.manager.shutdown(); self.manager.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()
        for item in reversed(self.patches): item.stop()
        self.temp.cleanup()

    def wait(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents(); time.sleep(.005)
        self.assertTrue(predicate())

    def drop(self, paths, widget=None):
        widget = widget or self.review.player.backend.placeholder
        mime = QtCore.QMimeData()
        mime.setUrls([QtCore.QUrl.fromLocalFile(str(path)) for path in paths])
        enter = QtGui.QDragEnterEvent(QtCore.QPoint(30, 30), QtCore.Qt.DropAction.CopyAction | QtCore.Qt.DropAction.MoveAction,
                    mime, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
        QtCore.QCoreApplication.sendEvent(widget, enter)
        drop = QtGui.QDropEvent(QtCore.QPointF(30, 30), QtCore.Qt.DropAction.CopyAction | QtCore.Qt.DropAction.MoveAction,
                    mime, QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier)
        QtCore.QCoreApplication.sendEvent(widget, drop)
        return enter, drop

    def test_real_drop_submits_host_job_moves_video_and_preserves_current_review(self):
        old = copy.deepcopy(self.review.bundle)
        enter, drop = self.drop([self.external])
        self.assertTrue(enter.isAccepted()); self.assertTrue(drop.isAccepted())
        self.assertEqual(drop.dropAction(), QtCore.Qt.DropAction.CopyAction)
        self.wait(lambda: self.review.preview_drop.handle is None)
        self.assertEqual((self.task / self.external.name).read_bytes(), b"incoming")
        self.assertFalse(self.external.exists())
        self.assertEqual(self.review.bundle, old)
        self.assertIn("刷新", self.review.import_status.text())
        self.assertTrue(self.review.playback_controls.isVisible())
        screenshot = os.environ.get("LZX_IMPORT_SCREENSHOT")
        if screenshot:
            self.app.processEvents()
            self.assertTrue(self.review.grab().save(screenshot))

    def test_target_snapshot_survives_task_switch_before_background_execution(self):
        block = threading.Event()
        occupied = self.manager.submit(owner="test", title="hold root", kind="io", execution="parallel",
            resources=("directory-tree:"+str(self.task.resolve()).casefold(),),
            runner=lambda _payload, _context: block.wait(3))
        self.review.preview_drop.submit([str(self.external)])
        handle = self.review.preview_drop.handle
        self.assertEqual(self.manager.get(handle.task_id)["status"], "queued")
        self.review.bundle["tasks"][0]["task_dir"] = str(self.other)
        block.set()
        self.wait(lambda: self.review.preview_drop.handle is None)
        self.assertTrue((self.task / self.external.name).exists())
        self.assertFalse((self.other / self.external.name).exists())

    def test_reject_images_and_missing_task_context(self):
        image = self.root / "image.png"; image.write_bytes(b"image")
        enter, drop = self.drop([image])
        self.assertFalse(enter.isAccepted()); self.assertFalse(drop.isAccepted())
        self.review._load_task(-1)
        enter, drop = self.drop([self.external])
        self.assertFalse(enter.isAccepted()); self.assertFalse(drop.isAccepted())
        self.assertTrue(self.external.exists())

    def test_archives_land_at_task_root_even_when_preview_is_in_subdirectory(self):
        archive = self.root / "incoming.zip"
        with ZipFile(archive, "w") as output: output.writestr("new/video.mp4", b"archive video")
        self.review.current_segment["source"] = str(self.task / "nested" / "preview.mp4")
        self.drop([archive], self.review.player.backend.video_widgets[0])
        self.wait(lambda: self.review.preview_drop.handle is None)
        self.assertEqual((self.task / "new/video.mp4").read_bytes(), b"archive video")
        self.assertTrue(archive.exists())

    def test_partial_import_reports_errors_and_preserves_successful_files(self):
        archive = self.root / "broken.zip"; archive.write_bytes(b"bad zip")
        self.drop([self.external, archive])
        self.wait(lambda: self.review.preview_drop.handle is None)
        self.assertTrue((self.task / self.external.name).exists())
        self.assertTrue(archive.exists())
        self.assertIn("未完整导入", self.review.import_status.text())

    def test_cancel_queued_import_keeps_external_original(self):
        block = threading.Event()
        self.manager.submit(owner="test", title="hold root", kind="io", execution="parallel",
            resources=("directory-tree:"+str(self.task.resolve()).casefold(),),
            runner=lambda _payload, _context: block.wait(3))
        try:
            self.review.preview_drop.submit([str(self.external)])
            handle = self.review.preview_drop.handle
            handle.requestInterruption()
            self.wait(lambda: self.review.preview_drop.handle is None)
            self.assertTrue(self.external.exists())
            self.assertFalse((self.task / self.external.name).exists())
        finally:
            block.set()

    def test_closed_review_does_not_destroy_host_import_worker(self):
        block = threading.Event()
        self.manager.submit(owner="test", title="hold root", kind="io", execution="parallel",
            resources=("directory-tree:"+str(self.task.resolve()).casefold(),),
            runner=lambda _payload, _context: block.wait(3))
        try:
            self.review.preview_drop.submit([str(self.external)])
            handle = self.review.preview_drop.handle
            self.review.close_player(); self.review.close(); self.review.deleteLater()
            self.review = None
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
            block.set()
            self.wait(lambda: not self.manager.is_busy())
            self.assertEqual(self.manager.get(handle.task_id)["status"], "succeeded")
            self.assertTrue((self.task / self.external.name).exists())
        finally:
            block.set()
