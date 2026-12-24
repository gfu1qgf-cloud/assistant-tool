import errno
from pathlib import Path
import json
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from qt_compat import QtCore, QtGui, QtTest, QtWidgets
from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskManager, BackgroundTaskResultError, TaskRunContext
from model.TaskFileDrop import KEEP_ARCHIVE_FOLDERS_KEY, _rename_file, run_task_file_drop, task_drop_directory
from PYUI.main_setting_pyui import MainSettingDialog
from PYUI.task_file_drop import TaskFileDropController
from PYUI.task_pages import TaskPages


def payload(project, files):
    root = task_drop_directory(project, "口播", "118")
    return dict(project_root=str(project), task_dir=str(root), task_type="口播", task_id="118",
                sources=[str(path) for path in files])


class TaskFileDropTests(unittest.TestCase):
    @staticmethod
    def context():
        return TaskRunContext(threading.Event(), lambda *_: None, lambda *_: None)

    def test_moves_any_regular_file_and_preserves_existing_target(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            source = project.parent / "参考图.png"
            source.write_bytes(b"new")
            args = payload(project, [source])
            root = Path(args["task_dir"])
            root.mkdir(parents=True)
            (root / source.name).write_bytes(b"original")
            result = run_task_file_drop(args, self.context())
            self.assertFalse(source.exists())
            self.assertEqual((root / "参考图.png").read_bytes(), b"original")
            self.assertEqual((root / "参考图 (2).png").read_bytes(), b"new")
            self.assertEqual(result["paths"], [str(root / "参考图 (2).png")])

    def test_copy_is_independent_and_preserves_existing_target(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            source = project.parent / "视频.mp4"
            source.write_bytes(b"new")
            stamp = source.stat().st_mtime_ns
            args = {**payload(project, [source]), "copy_files": True}
            root = Path(args["task_dir"])
            root.mkdir(parents=True)
            existing = root / source.name
            existing.write_bytes(b"existing")
            result = run_task_file_drop(args, self.context())
            copied = root / "视频 (2).mp4"
            self.assertEqual(result["paths"], [str(copied)])
            self.assertIn("复制 1 项", result["summary"])
            self.assertEqual(existing.read_bytes(), b"existing")
            self.assertEqual(copied.read_bytes(), b"new")
            self.assertEqual(copied.stat().st_mtime_ns, stamp)
            copied.write_bytes(b"edited")
            self.assertEqual(source.read_bytes(), b"new")

    def test_copy_extracts_only_the_duplicate_archive_even_inside_the_task_folder(self):
        for keep_folders in (False, True):
            with self.subTest(keep_folders=keep_folders), tempfile.TemporaryDirectory() as folder:
                project = Path(folder).resolve() / "项目"
                project.mkdir()
                root = task_drop_directory(project, "口播", "118")
                root.mkdir(parents=True)
                source = root / "素材.zip"
                with ZipFile(source, "w") as archive:
                    archive.writestr("nested/file.txt", b"content")
                original = source.read_bytes()
                args = {**payload(project, [source]), "copy_files": True,
                        "keep_archive_folders": keep_folders}
                result = run_task_file_drop(args, self.context())
                extracted = root / ("素材 (2)/nested/file.txt" if keep_folders else "file.txt")
                self.assertEqual(extracted.read_bytes(), b"content")
                self.assertEqual(source.read_bytes(), original)
                self.assertEqual(list(root.glob("*.zip")), [source])
                self.assertIn("解压 1 包", result["summary"])

    def test_zip_and_seven_zip_flatten_by_default_and_damage_keeps_archive(self):
        from py7zr import SevenZipFile

        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            zip_file, seven_zip, corrupt = [project.parent / name for name in ("甲.zip", "乙.7z", "坏包.zip")]
            with ZipFile(zip_file, "w") as out:
                out.writestr("nested/video.mp4", b"zip")
                out.writestr("nested/deeper/video.mp4", b"duplicate")
            with SevenZipFile(seven_zip, "w") as out:
                out.writestr(b"7z", "nested/video.mp4")
            corrupt.write_bytes(b"bad")
            args = payload(project, [zip_file, seven_zip, corrupt])
            with self.assertRaises(BackgroundTaskResultError) as partial:
                run_task_file_drop(args, self.context())
            root = Path(args["task_dir"])
            self.assertCountEqual([entry.read_bytes() for entry in root.glob("video*.mp4")],
                                  [b"zip", b"duplicate", b"7z"])
            self.assertTrue((root / "video (3).mp4").is_file())
            self.assertFalse(any(entry.is_dir() for entry in root.iterdir()))
            self.assertEqual((root / "坏包.zip").read_bytes(), b"bad")
            self.assertFalse((root / "坏包").exists())
            self.assertTrue(all(not path.exists() for path in (zip_file, seven_zip, corrupt)))
            self.assertFalse((root / "甲.zip").exists())
            self.assertFalse((root / "乙.7z").exists())
            self.assertEqual(len(partial.exception.result["notes"]), 1)

    def test_keep_structure_option_restores_archive_and_nested_folders(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            archive = project.parent / "打包.zip"
            with ZipFile(archive, "w") as out:
                out.writestr("inner/sub/file.txt", b"content")
            args = {**payload(project, [archive]), "keep_archive_folders": True}
            result = run_task_file_drop(args, self.context())
            root = Path(args["task_dir"])
            self.assertEqual((root / "打包/inner/sub/file.txt").read_bytes(), b"content")
            self.assertFalse((root / "file.txt").exists())
            self.assertEqual(result["paths"], [str(root / "打包")])

    def test_flat_publish_failure_preserves_archive_and_reports_partial_output(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            archive = project.parent / "素材.zip"
            with ZipFile(archive, "w") as out:
                out.writestr("inner/a.txt", b"a")
                out.writestr("inner/b.txt", b"b")
            args = payload(project, [archive])
            root = Path(args["task_dir"])
            def deny_second(incoming, target):
                if target.name == "b.txt":
                    raise PermissionError("test: write blocked")
                return _rename_file(incoming, target)
            with patch("model.TaskFileDrop._rename_file", side_effect=deny_second):
                with self.assertRaises(BackgroundTaskResultError) as partial:
                    run_task_file_drop(args, self.context())
            self.assertEqual((root / "a.txt").read_bytes(), b"a")
            self.assertFalse((root / "b.txt").exists())
            self.assertTrue((root / archive.name).is_file())
            self.assertIn("已解出 1 个文件", partial.exception.result["notes"][0])
            self.assertEqual(partial.exception.result["paths"], [str(root / "a.txt"), str(root / archive.name)])

    def test_wrong_destination_has_no_side_effects(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            source = project.parent / "file.mp4"
            source.write_bytes(b"untouched")
            args = payload(project, [source])
            args["task_dir"] = str(project / "口播" / "119")
            with self.assertRaises(ValueError):
                run_task_file_drop(args, self.context())
            self.assertTrue(source.is_file())
            self.assertEqual(list(project.iterdir()), [])

    def test_dropped_directory_does_not_block_adjacent_regular_file(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            source = project.parent / "file.mp4"
            source.write_bytes(b"move")
            directory = project.parent / "directory"
            directory.mkdir()
            args = payload(project, [directory, source])
            with self.assertRaises(BackgroundTaskResultError) as partial:
                run_task_file_drop(args, self.context())
            self.assertTrue(directory.is_dir())
            self.assertEqual(Path(partial.exception.result["paths"][0]).read_bytes(), b"move")
            self.assertIn("普通文件", partial.exception.result["failures"][0])

    def test_cross_volume_publishes_then_removes_source_and_keeps_mtime(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            source = project.parent / "file.mp4"
            source.write_bytes(b"cross-volume")
            original = source.stat()
            def cross_volume(incoming, target):
                if incoming == source:
                    raise OSError(errno.EXDEV, "cross-device")
                self.assertTrue(source.exists())
                return _rename_file(incoming, target)
            with patch("model.TaskFileDrop._rename_file", side_effect=cross_volume):
                result = run_task_file_drop(payload(project, [source]), self.context())
            target = Path(result["paths"][0])
            self.assertEqual(target.read_bytes(), b"cross-volume")
            self.assertEqual(target.stat().st_mtime_ns, original.st_mtime_ns)
            self.assertFalse(source.exists())

    def test_cross_volume_cancel_during_copy_does_not_delete_source(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder).resolve() / "项目"
            project.mkdir()
            source = project.parent / "file.mp4"
            source.write_bytes(b"keep")
            args = payload(project, [source])
            target = Path(args["task_dir"])
            class CanceledWhenCopyStarts(TaskRunContext):
                def check_canceled(self):
                    if list(target.glob(".task-drop-*")):
                        raise BackgroundTaskCanceled()
                    return super().check_canceled()
            context = CanceledWhenCopyStarts(threading.Event(), lambda *_: None, lambda *_: None)
            with patch("model.TaskFileDrop._rename_file", side_effect=OSError(errno.EXDEV, "cross-device")):
                with self.assertRaises(BackgroundTaskCanceled):
                    run_task_file_drop(args, context)
            self.assertEqual(source.read_bytes(), b"keep")
            self.assertEqual(list(target.iterdir()), [])


class TaskRowDropQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / "项目"
        self.project.mkdir()
        self.source = self.root / "素材.mp4"
        self.source.write_bytes(b"example")
        self.table = QtWidgets.QTableWidget(2, 2)
        self.table.resize(480, 240)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        for i in range(2):
            self.table.setItem(i, 0, QtWidgets.QTableWidgetItem(str(118 + i)))
        self.window = SimpleNamespace(
            loaded_project_dir=self.project,
            task_list=[SimpleNamespace(task_type="口播", task_id=str(118 + i)) for i in range(2)],
            background_tasks=BackgroundTaskManager(parent=self.table),
            appendLog=Mock(), showDesktopNotification=Mock(),
            load_config=lambda: {},
            file_explorer_tree_view=SimpleNamespace(isVisible=lambda: False),
        )
        self.controller = TaskFileDropController(self.window, self.table)
        self.table.show()
        self.app.processEvents()
        self.table.selectRow(0)
        self.mime = QtCore.QMimeData()
        self.mime.setUrls([QtCore.QUrl.fromLocalFile(str(self.source))])

    def tearDown(self):
        self.window.background_tasks.shutdown()
        self.table.close()
        self.table.deleteLater()
        self.app.processEvents()

    def _event(self, event_type, row=None, *, ctrl=False):
        viewport = self.table.viewport()
        y = viewport.height() - 4 if row is None else self.table.rowViewportPosition(row) + 8
        pos = QtCore.QPoint(10, y)
        actions = QtCore.Qt.DropAction.CopyAction | QtCore.Qt.DropAction.MoveAction
        mouse = QtCore.Qt.MouseButton.LeftButton
        keys = QtCore.Qt.KeyboardModifier.ControlModifier if ctrl else QtCore.Qt.KeyboardModifier.NoModifier
        if event_type is QtGui.QDropEvent:
            pos = QtCore.QPointF(pos)
        event = event_type(pos, actions, self.mime, mouse, keys)
        self.app.sendEvent(viewport, event)
        return event

    def _wait_for_background(self):
        deadline = QtCore.QDeadlineTimer(5000)
        while not self.window.background_tasks.is_settled() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue(self.window.background_tasks.is_settled())

    def test_ctrl_at_drop_copies_even_if_previous_hover_was_a_move(self):
        self.assertTrue(self._event(QtGui.QDragEnterEvent, 0).isAccepted())
        self.assertTrue(self._event(QtGui.QDragMoveEvent, 1, ctrl=True).isAccepted())
        self.assertEqual(self.controller.overlay.label, "复制到任务 119")
        self.assertTrue(self._event(QtGui.QDragMoveEvent, 1).isAccepted())
        self.assertEqual(self.controller.overlay.label, "移入任务 119")
        event = self._event(QtGui.QDropEvent, 1, ctrl=True)
        self.assertTrue(event.isAccepted())
        self.assertEqual(event.dropAction(), QtCore.Qt.DropAction.CopyAction)
        self._wait_for_background()
        self.assertEqual(self.source.read_bytes(), b"example")
        self.assertEqual((self.project / "口播" / "119" / self.source.name).read_bytes(), b"example")
        self.assertFalse((self.project / "口播" / "118").exists())

    def test_releasing_ctrl_before_drop_moves_despite_copy_hover(self):
        self.assertTrue(self._event(QtGui.QDragEnterEvent, 1, ctrl=True).isAccepted())
        self.assertEqual(self.controller.overlay.label, "复制到任务 119")
        self.assertTrue(self._event(QtGui.QDropEvent, 1).isAccepted())
        self._wait_for_background()
        self.assertFalse(self.source.exists())
        self.assertTrue((self.project / "口播" / "119" / self.source.name).is_file())

    def test_hover_color_tracks_row_and_real_drop_uses_that_row_not_selection(self):
        self.assertTrue(self._event(QtGui.QDragEnterEvent, 0).isAccepted())
        self.assertTrue(self.controller.overlay.isVisible())
        self.assertTrue(self._event(QtGui.QDragMoveEvent, 1).isAccepted())
        self.assertEqual(self.controller.overlay.label, "移入任务 119")
        self.assertEqual(self.controller.overlay.geometry().top(), self.table.rowViewportPosition(1))
        self.assertEqual([index.row() for index in self.table.selectionModel().selectedRows()], [0])
        self.assertTrue(self.source.exists())
        dropped = self._event(QtGui.QDropEvent, 1)
        self.assertTrue(dropped.isAccepted())
        self.assertEqual(dropped.dropAction(), QtCore.Qt.DropAction.CopyAction)
        self.assertFalse(self.controller.overlay.isVisible())
        deadline = QtCore.QDeadlineTimer(5000)
        while not self.window.background_tasks.is_settled() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue(self.window.background_tasks.is_settled())
        self.assertEqual((self.project / "口播" / "119" / self.source.name).read_bytes(), b"example")
        self.assertFalse(self.source.exists())
        self.assertFalse((self.project / "口播" / "118").exists())

    def test_blank_target_project_change_and_leave_clear_highlight_without_moving(self):
        self._event(QtGui.QDragEnterEvent, 1)
        self.assertFalse(self._event(QtGui.QDragMoveEvent).isAccepted())
        self.assertFalse(self.controller.overlay.isVisible())
        self.assertFalse(self._event(QtGui.QDropEvent).isAccepted())
        self._event(QtGui.QDragEnterEvent, 0)
        self.app.sendEvent(self.table.viewport(), QtGui.QDragLeaveEvent())
        self.assertFalse(self.controller.overlay.isVisible())
        self._event(QtGui.QDragEnterEvent, 1)
        self.window.task_list = list(self.window.task_list)
        self.assertFalse(self._event(QtGui.QDropEvent, 1).isAccepted())
        self.assertTrue(self.source.exists())
        self.assertEqual(self.window.background_tasks.records(), [])

    def test_page_switch_cancels_an_in_flight_drag_and_uses_new_visible_row(self):
        self.window.task_list[1].task_type = "reels"
        auxiliary = QtWidgets.QWidget(self.table)
        pages = TaskPages(self.table, auxiliary)
        pages.set_tasks(self.window.task_list)
        pages.page_changed.connect(self.controller.clear)
        self.assertTrue(self._event(QtGui.QDragEnterEvent, 0).isAccepted())
        self.assertEqual(self.controller.overlay.label, "移入任务 118")
        pages.tabs.setCurrentIndex(1)
        self.assertFalse(self.controller.overlay.isVisible())
        self.assertFalse(self._event(QtGui.QDropEvent, 1).isAccepted())
        self.assertTrue(self._event(QtGui.QDragEnterEvent, 1).isAccepted())
        self.assertEqual(self.controller.overlay.label, "移入任务 119")
        self.assertTrue(self._event(QtGui.QDropEvent, 1).isAccepted())
        deadline = QtCore.QDeadlineTimer(5000)
        while not self.window.background_tasks.is_settled() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue(self.window.background_tasks.is_settled())
        self.assertTrue((self.project / "reels" / "119" / self.source.name).is_file())

    def test_preference_is_loaded_and_persists_in_program_settings(self):
        config = self.root / "config.json"
        config.write_text("{}", encoding="utf-8")
        with patch("PYUI.main_setting_pyui.CONFIG_PATH", str(config)):
            dialog = MainSettingDialog()
            checkbox = dialog.task_drop_keep_archive_folders_checkbox
            self.assertFalse(checkbox.isChecked())
            checkbox.setChecked(True)
            self.assertTrue(dialog.save_config())
            self.assertIs(json.loads(config.read_text(encoding="utf-8"))[KEEP_ARCHIVE_FOLDERS_KEY], True)
            reopened = MainSettingDialog()
            self.assertTrue(reopened.task_drop_keep_archive_folders_checkbox.isChecked())
            dialog.close()
            reopened.close()

    def test_drag_passes_saved_keep_folders_setting_to_background_task(self):
        self.window.load_config = lambda: {KEEP_ARCHIVE_FOLDERS_KEY: True}
        archive = self.root / "素材.zip"
        with ZipFile(archive, "w") as out:
            out.writestr("inner/file.txt", b"drop")
        self.mime.setUrls([QtCore.QUrl.fromLocalFile(str(archive))])
        self.assertTrue(self._event(QtGui.QDragEnterEvent, 0).isAccepted())
        self.assertTrue(self._event(QtGui.QDropEvent, 0).isAccepted())
        deadline = QtCore.QDeadlineTimer(5000)
        while not self.window.background_tasks.is_settled() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue((self.project / "口播" / "118" / "素材/inner/file.txt").is_file())
