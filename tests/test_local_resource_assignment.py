import errno
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app_plugins.builtin.inventory import InventoryPlugin
from model.AppDataStorage import data_file
from model.BackgroundTasks import BackgroundTaskCanceled, BackgroundTaskManager, BackgroundTaskResultError, TaskRunContext
from model.TaskFileDrop import _rename_file, local_file_stamp, run_local_resource_assignment, task_drop_directory, validate_resource_filename
from PYUI.local_resource_assignment import LocalResourceAssignmentDialog
from qt_compat import QtCore, QtGui, QtTest, QtWidgets


class ResourceFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.project = self.base / "项目"
        self.project.mkdir()
        self.two = self.base / "图2.png"
        self.ten = self.base / "图10.png"
        self.two.write_bytes(b"two")
        self.ten.write_bytes(b"ten")
        self.targets = [
            {"label": f"{number} | 任务", "target_dir": str(task_drop_directory(self.project, "口播", number)),
             "task_type": "口播", "task_id": number} for number in ("72", "31")
        ]

    def payload(self):
        return {
            "project_root": str(self.project),
            "assignments": [{**target, "source": str(source), "output_name": source.name,
                             "source_stamp": local_file_stamp(source) if source.exists() else None}
                            for target, source in zip(self.targets, (self.two, self.ten))],
        }


class LocalResourceWorkerTests(ResourceFixture):
    def run_assignment(self, payload, context_type=TaskRunContext):
        context = context_type(threading.Event(), lambda *_: None, lambda *_: None)
        return run_local_resource_assignment(payload, context)

    def test_move_creates_missing_folders_and_does_not_overwrite(self):
        first, second = (Path(item["target_dir"]) for item in self.targets)
        first.mkdir(parents=True)
        (first / self.two.name).write_bytes(b"existing")
        result = self.run_assignment(self.payload())
        self.assertEqual((first / self.two.name).read_bytes(), b"existing")
        self.assertEqual((first / "图2 (2).png").read_bytes(), b"two")
        self.assertEqual((second / self.ten.name).read_bytes(), b"ten")
        self.assertFalse(self.two.exists())
        self.assertFalse(self.ten.exists())
        self.assertIn("已移动 2 项", result["summary"])
        self.assertEqual(len(result["paths"]), 2)

    def test_bad_source_does_not_shift_next_task_or_create_wrong_folder(self):
        self.two.unlink()
        with self.assertRaises(BackgroundTaskResultError) as error:
            self.run_assignment(self.payload())
        first, second = (Path(item["target_dir"]) for item in self.targets)
        self.assertFalse(first.exists())
        self.assertEqual((second / self.ten.name).read_bytes(), b"ten")
        self.assertFalse(self.ten.exists())
        self.assertEqual(error.exception.result["paths"], [str(second / self.ten.name)])
        self.assertIn("任务 72", error.exception.result["failures"][0])

    def test_invalid_names_and_destination_are_refused(self):
        for name in ("", "abc ", "foo.", "../file.mp4", "c:file.mp4", "NUL.txt", "COM1.png"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_resource_filename(name)
        payload = self.payload()
        payload["assignments"][0]["target_dir"] = str(self.base / "other")
        payload["assignments"][1]["output_name"] = "../escape.txt"
        with self.assertRaises(BackgroundTaskResultError) as error:
            self.run_assignment(payload)
        self.assertEqual(len(error.exception.result["failures"]), 2)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_cancellation_does_not_publish_partial_file(self):
        target = Path(self.targets[0]["target_dir"])

        class CancelDuringCopy(TaskRunContext):
            def check_canceled(self):
                if list(target.glob(".task-drop-*")):
                    raise BackgroundTaskCanceled()

        with patch("model.TaskFileDrop._rename_file", side_effect=OSError(errno.EXDEV, "cross-device")):
            with self.assertRaises(BackgroundTaskCanceled):
                self.run_assignment(self.payload(), CancelDuringCopy)
        self.assertEqual(self.two.read_bytes(), b"two")
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse(Path(self.targets[1]["target_dir"]).exists())

    def test_file_already_in_task_and_no_archive_extraction(self):
        first, second = (Path(item["target_dir"]) for item in self.targets)
        first.mkdir(parents=True)
        local = first / "已有.txt"
        local.write_bytes(b"existing")
        archive = self.base / "包.zip"
        archive.write_bytes(b"move verbatim")
        payload = self.payload()
        payload["assignments"][0].update(source=str(local), output_name=local.name, source_stamp=local_file_stamp(local))
        payload["assignments"][1].update(source=str(archive), output_name="改名.zip", source_stamp=local_file_stamp(archive))
        result = self.run_assignment(payload)
        self.assertIn("已在目标目录 1 项", result["summary"])
        self.assertEqual(list(first.iterdir()), [local])
        self.assertEqual((second / "改名.zip").read_bytes(), b"move verbatim")
        self.assertFalse(archive.exists())

    def simulate_cross_volume(self, incoming, target):
        if incoming == self.two:
            raise OSError(errno.EXDEV, "cross-device")
        self.assertTrue(self.two.exists(), "the original must remain until the destination is published")
        return _rename_file(incoming, target)

    def test_cross_volume_moves_with_custom_name(self):
        payload = self.payload()
        payload["assignments"] = [payload["assignments"][0]]
        payload["assignments"][0]["output_name"] = "已分配.png"
        with patch("model.TaskFileDrop._rename_file", side_effect=self.simulate_cross_volume):
            result = self.run_assignment(payload)
        self.assertEqual(Path(result["paths"][0]).name, "已分配.png")
        self.assertEqual(Path(result["paths"][0]).read_bytes(), b"two")
        self.assertFalse(self.two.exists())
        self.assertTrue(self.ten.exists())

    def test_cross_volume_source_delete_failure_is_not_reported_as_moved(self):
        payload = self.payload()
        payload["assignments"] = [payload["assignments"][0]]
        handle = Mock(wraps=data_file(self.two))
        handle.unlink.side_effect = PermissionError("源文件被占用")
        with (patch("model.TaskFileDrop._rename_file", side_effect=self.simulate_cross_volume),
              patch("model.TaskFileDrop.data_file", side_effect=lambda path: handle if path == self.two else data_file(path))):
            with self.assertRaises(BackgroundTaskResultError) as failed:
                self.run_assignment(payload)
        self.assertEqual(self.two.read_bytes(), b"two")
        result = failed.exception.result
        self.assertEqual(Path(result["paths"][0]).read_bytes(), b"two")
        self.assertIn("已移动 0 项", result["summary"])
        self.assertIn("未删除原件", result["failures"][0])

    def test_file_changed_in_queue_is_not_moved(self):
        payload = self.payload()
        payload["assignments"] = [payload["assignments"][0]]
        self.two.write_bytes(b"replacement")
        with self.assertRaises(BackgroundTaskResultError) as failed:
            self.run_assignment(payload)
        self.assertIn("已变化", failed.exception.result["failures"][0])
        self.assertEqual(self.two.read_bytes(), b"replacement")
        self.assertFalse(Path(self.targets[0]["target_dir"]).exists())


class LocalResourceDialogTests(ResourceFixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        self.dialog = LocalResourceAssignmentDialog(self.targets)
        self.addCleanup(self.dialog.close)

    def test_drop_accepts_copy_and_working_sort_search_and_manual_move(self):
        self.dialog.show()
        self.app.processEvents()
        self.assertFalse(self.dialog.confirm.isEnabled())
        mime = QtCore.QMimeData()
        mime.setUrls([QtCore.QUrl.fromLocalFile(str(path)) for path in (self.ten, self.two, self.ten, self.base)])
        actions = QtCore.Qt.DropAction.CopyAction | QtCore.Qt.DropAction.MoveAction
        mouse, keys = QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.KeyboardModifier.NoModifier
        pos = QtCore.QPoint(10, 10)
        target = self.dialog.list.viewport()
        enter = QtGui.QDragEnterEvent(pos, actions, mime, mouse, keys)
        self.app.sendEvent(target, enter)
        self.assertTrue(enter.isAccepted())
        drop = QtGui.QDropEvent(QtCore.QPointF(pos), actions, mime, mouse, keys)
        self.app.sendEvent(target, drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(drop.dropAction(), QtCore.Qt.DropAction.CopyAction)
        self.assertTrue(self.ten.exists())
        self.assertTrue(self.two.exists())
        self.assertIn("重复", self.dialog.feedback.text())
        self.assertTrue(self.dialog.confirm.isEnabled())
        self.assertEqual(self._names(), [self.ten.name, self.two.name])
        self.dialog.sort_button.click()
        self.assertEqual(self._names(), [self.two.name, self.ten.name])
        self.dialog.find.setText("图10")
        self.assertTrue(self.dialog.list.item(0).isHidden())
        self.assertFalse(self.dialog.list.dragEnabled())
        self.assertEqual(self._names(), [self.two.name, self.ten.name])
        self.dialog.find.clear()
        self.assertTrue(self.dialog.list.dragEnabled())
        model = self.dialog.list.model()
        blank = QtCore.QModelIndex()
        self.assertTrue(model.moveRow(blank, 0, blank, 2))
        self.assertEqual(self._names(), [self.ten.name, self.two.name])
        self.assertIn("72 | 任务", self.dialog.list.item(0).text())
        self.assertIn("31 | 任务", self.dialog.list.item(1).text())

    def _names(self):
        return [job["output_name"] for job in self.dialog.assignment_payload()["assignments"]]

    def test_rename_replace_remove_and_file_count_mismatches(self):
        self.dialog.add_files([str(self.two)])
        self.assertEqual(self.dialog.assignment_payload()["unassigned_tasks"], 1)
        self.dialog.list.item(0).setSelected(True)
        with patch.object(QtWidgets.QInputDialog, "getText", return_value=("目标.png", True)):
            self.dialog.rename_button.click()
        self.assertEqual(self._names(), ["目标.png"])
        with patch.object(QtWidgets.QFileDialog, "getOpenFileName", return_value=(str(self.ten), "")):
            self.dialog.replace_button.click()
        self.assertEqual(self._names(), [self.ten.name])
        extra = self.base / "新图.png"
        extra.write_bytes(b"extra")
        self.dialog.add_files([str(self.two), str(extra)])
        self.assertEqual(self.dialog.assignment_payload()["extra_files"], 1)
        self.assertIn("不会处理", self.dialog.status.text())
        self.dialog.remove_button.click()
        self.assertEqual(self._names(), [self.two.name, extra.name])
        self.assertEqual(self.ten.read_bytes(), b"ten")

    def test_plugin_pairs_in_task_table_order_and_submits_without_inventory(self):
        plugin = InventoryPlugin()
        window = QtWidgets.QWidget()
        self.addCleanup(window.close)
        window.loaded_project_dir = self.project
        window.showDesktopNotification = Mock()
        window.file_explorer_tree_view = SimpleNamespace(isVisible=lambda: False)
        manager = BackgroundTaskManager(parent=window)
        self.addCleanup(manager.shutdown)
        entries = [
            {**target, "task": SimpleNamespace(task_type=target["task_type"], task_id=target["task_id"])}
            for target in self.targets
        ]
        def submit(**options):
            return manager.submit(owner="inventory", **options)

        plugin.context = SimpleNamespace(parent_widget=window, task_targets=Mock(return_value=entries),
                                         submit_background_task=Mock(side_effect=submit))
        plugin.store = Mock()

        def execute(dialog):
            dialog.add_files([str(self.ten), str(self.two)])
            return QtWidgets.QDialog.DialogCode.Accepted

        with patch.object(LocalResourceAssignmentDialog, "exec", execute):
            plugin.assign_local_resources_to_tasks([6, 2, 6])
        plugin.context.task_targets.assert_called_once_with([2, 6])
        job = plugin.context.submit_background_task.call_args.kwargs
        self.assertIs(job["runner"], run_local_resource_assignment)
        self.assertEqual([(x["output_name"], x["task_id"]) for x in job["payload"]["assignments"]],
                         [(self.ten.name, "72"), (self.two.name, "31")])
        self.assertTrue(job["resources"])
        plugin.store.list_image_groups.assert_not_called()
        deadline = QtCore.QDeadlineTimer(5000)
        while not manager.is_settled() and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertTrue(manager.is_settled())
        window.showDesktopNotification.assert_called_once()
        self.assertEqual((Path(self.targets[0]["target_dir"]) / self.ten.name).read_bytes(), b"ten")
        self.assertEqual((Path(self.targets[1]["target_dir"]) / self.two.name).read_bytes(), b"two")
        self.assertFalse(self.two.exists())
        self.assertFalse(self.ten.exists())
