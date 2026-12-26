from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from qt_compat import QtCore, QtWidgets
from PYUI.main_pyui import MainDialog


class TaskList(QtWidgets.QDialog):
    selectedTaskRows = MainDialog.selectedTaskRows
    taskTargetsForRows = MainDialog.taskTargetsForRows
    createSelectedTaskDirectories = MainDialog.createSelectedTaskDirectories
    showTaskContextMenu = MainDialog.showTaskContextMenu

    def __init__(self, project):
        super().__init__()
        self.loaded_project_dir = project
        self.task_list = [SimpleNamespace(task_id=f'0{i}', task_type='口播/审核') for i in (1,2,3)]
        self.task_table_widget = QtWidgets.QTableWidget(3, 1, self)
        self.task_table_widget.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.task_table_widget.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.plugin_host = SimpleNamespace(populate_task_context_menu=Mock(return_value=[]))
        self.node_workspace = SimpleNamespace(populate_task_menu=Mock())
        self.appendLog = Mock()
        self.getTodayDir = Mock(side_effect=AssertionError('应使用已加载项目，不用当前日期控件'))


class CreateTaskDirectoriesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = self.root / '1125'
        self.project.mkdir()
        self.window = TaskList(self.project)
        self.addCleanup(self.window.close)
        self.target = self.project / '口播_审核'

    def test_multiselection_right_click_creates_only_selected_and_keeps_existing(self):
        existing = self.target / '01'
        existing.mkdir(parents=True)
        original = existing / '成品.mp4'
        original.write_bytes(b'existing')
        table = self.window.task_table_widget
        flags = QtCore.QItemSelectionModel.SelectionFlag.Select | QtCore.QItemSelectionModel.SelectionFlag.Rows
        for row in (0,2):
            table.selectionModel().select(table.model().index(row,0), flags)
        position = table.visualRect(table.model().index(0,0)).center()

        menu = Mock()
        actions = {}
        menu.addAction.side_effect = lambda title:actions.setdefault(title,Mock(name=title))
        menu.exec.side_effect = lambda _position:actions['创建所选 2 个任务文件夹']
        with patch('PYUI.main_pyui.QtWidgets.QMenu',return_value=menu), \
             patch('PYUI.main_pyui.QMessageBox.warning') as warning, \
             patch('PYUI.main_pyui.os.startfile') as opener:
            self.window.showTaskContextMenu(position)
        opener.assert_not_called()
        warning.assert_not_called()
        self.assertTrue((self.target / '03').is_dir())
        self.assertFalse((self.target / '02').exists())
        self.assertEqual(original.read_bytes(),b'existing')
        self.assertIn('新建 1 个，已存在 1 个，失败 0 个',self.window.appendLog.call_args.args[0])

    def test_name_taken_by_file_does_not_stop_remaining_tasks(self):
        self.target.mkdir()
        blocked = self.target / '02'
        blocked.write_bytes(b'do not overwrite')
        with patch('PYUI.main_pyui.QMessageBox.warning') as warning:
            self.window.createSelectedTaskDirectories([1,2,2])
        warning.assert_called_once()
        self.assertIn('新建 1 个，已存在 0 个，失败 1 个',self.window.appendLog.call_args.args[0])
        self.assertEqual(blocked.read_bytes(),b'do not overwrite')
        self.assertTrue((self.target / '03').is_dir())

    def test_unloaded_project_never_creates_directories(self):
        self.window.loaded_project_dir = None
        with patch('PYUI.main_pyui.QMessageBox.information') as info:
            self.window.createSelectedTaskDirectories([0,1])
        info.assert_called_once()
        self.assertEqual(list(self.project.iterdir()),[])
