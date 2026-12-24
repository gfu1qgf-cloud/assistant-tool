import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.api import TaskBadge
from model.TaskReferenceDownloader import task_directory_for
from model.AppDataStorage import ApplicationStorage
from PYUI.main_pyui import MainDialog
from PYUI.task_badges import TaskBadgeController
from PYUI.task_color_marks import TaskColorMarks, _COLOR_ROLE, _FILENAME


class TaskColorMarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.window = QtWidgets.QWidget()
        self.addCleanup(self.window.deleteLater)
        self.table = QtWidgets.QTableWidget(0, 5, self.window)
        self.window.task_table_widget = self.table
        self.storage = ApplicationStorage(self.root / "private")
        self.mark_path = self.storage.root / _FILENAME
        self.window.task_color_marks = self.marks = TaskColorMarks(self.table, storage=self.storage)
        self.window.loaded_project_dir = self.root / "1201"
        self.window.plugin_host = Mock()
        self.window.plugin_host.populate_task_context_menu.return_value = ()
        self.window.node_workspace = Mock()
        self.window.selectedTaskRows = MethodType(MainDialog.selectedTaskRows, self.window)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.fill([("01", "口播"), ("01", "REELS"), ("02", "口播")])
        MainDialog.updateGoogleSheetDownloadTarget(self.window)

    def fill(self, entries):
        self.table.setRowCount(0)
        self.table.setRowCount(len(entries))
        self.window.task_list = [SimpleNamespace(task_id=number, task_type=kind) for number, kind in entries]
        for index, (number, kind) in enumerate(entries):
            self.table.setItem(index, 0, QtWidgets.QTableWidgetItem(number))
            self.table.setItem(index, 2, QtWidgets.QTableWidgetItem(kind))

    def use(self, rows, action, *, lifetime=None):
        parent = QtWidgets.QMenu(self.table)
        submenu = self.marks.add_menu(parent, rows)
        if lifetime:
            submenu = next(item.menu() for item in submenu.actions() if item.text().startswith(lifetime))
        selected = next(item for item in submenu.actions() if item.text() == action)
        self.assertTrue(selected.isEnabled())
        selected.trigger()

    def colors(self):
        return [self.table.item(row, 0).data(_COLOR_ROLE) for row in range(self.table.rowCount())]

    def reopen(self):
        records = [(task.task_id, task.task_type) for task in self.window.task_list]
        self.fill(records)
        self.window.task_color_marks = self.marks = TaskColorMarks(self.table, storage=self.storage)
        MainDialog.updateGoogleSheetDownloadTarget(self.window)

    def test_right_click_marks_selected_visible_tasks_and_preserves_existing_badges(self):
        item = self.table.item(0, 0)
        background = QtGui.QColor("#F0DDDD")
        item.setBackground(background)
        item.setToolTip("原语言提示")
        pixmap = QtGui.QPixmap(12, 12)
        pixmap.fill(QtGui.QColor("#555555"))
        item.setIcon(QtGui.QIcon(pixmap))
        original_icon = item.icon().cacheKey()
        badges = TaskBadgeController(self.window, enabled=lambda _owner: True)
        target = str(task_directory_for(self.window.loaded_project_dir, "口播", "01"))
        badges.publish("demo", {target: TaskBadge("已收取", "success", "来源保留")})
        self.table.setRowHidden(2, True)
        self.table.selectAll()

        class SelectBlueMenu(QtWidgets.QMenu):
            def exec(menu, _position):
                mark = next(a.menu() for a in menu.actions() if a.text() == "标记颜色")
                temp = next(a.menu() for a in mark.actions() if a.text().startswith("临时标记"))
                next(action for action in temp.actions() if action.text() == "蓝色").trigger()
                return None

        point = self.table.visualItemRect(item).center()
        with patch.object(QtWidgets, "QMenu", SelectBlueMenu):
            MainDialog.showTaskContextMenu(self.window, point)
        self.assertEqual(self.colors(), ["#3484E6", "#3484E6", None])
        self.assertEqual(item.icon().cacheKey(), original_icon)
        self.assertEqual(item.background().color(), background)
        self.assertEqual(item.toolTip(), "原语言提示")
        self.assertEqual(badges.badges(badges.keys([0])[0])[0].text, "已收取")
        self.use([0], "清除所选标记")
        self.assertEqual(self.colors(), [None, "#3484E6", None])
        self.assertEqual(item.icon().cacheKey(), original_icon)

    def test_marks_follow_task_identity_after_reload_and_stay_with_project(self):
        self.use([0], "绿色", lifetime="临时")
        self.fill([("01", "REELS"), ("02", "口播"), ("01", "口播")])
        MainDialog.updateGoogleSheetDownloadTarget(self.window)
        self.assertEqual(self.colors(), [None, None, "#26995C"])
        MainDialog.clearLoadedProject(self.window)
        self.assertEqual(self.colors(), [None, None, None])
        self.window.loaded_project_dir = self.root / "1202"
        MainDialog.updateGoogleSheetDownloadTarget(self.window)
        self.use([1], "红色", lifetime="临时")
        self.assertEqual(self.colors(), [None, "#E34A58", None])
        self.use([1], "清除本项目全部标记")
        self.window.loaded_project_dir = self.root / "1201"
        MainDialog.updateGoogleSheetDownloadTarget(self.window)
        self.assertEqual(self.colors(), [None, None, "#26995C"])

    def test_open_menu_cannot_mark_another_project_after_switch(self):
        parent = QtWidgets.QMenu(self.table)
        menu = self.marks.add_menu(parent, [0])
        saved = next(action.menu() for action in menu.actions() if action.text().startswith("永久"))
        self.marks.bind_project(self.root / "1202")
        next(action for action in saved.actions() if action.text() == "红色").trigger()
        self.assertEqual(self.colors(), [None, None, None])
        self.assertFalse(self.mark_path.exists())

    def test_reopen_only_restores_permanent_marks_and_temporary_can_replace_them(self):
        self.use([0], "橙色", lifetime="临时")
        self.assertFalse(self.mark_path.exists())
        self.use([1], "紫色", lifetime="永久")
        self.reopen()
        self.assertEqual(self.colors(), [None, "#9C59D1", None])
        self.use([1], "蓝色", lifetime="临时")
        self.assertEqual(self.colors(), [None, "#3484E6", None])
        self.reopen()
        self.assertEqual(self.colors(), [None, None, None])

    def test_clear_permanent_mark_only_in_current_project(self):
        self.use([0], "绿色", lifetime="永久")
        self.window.loaded_project_dir = self.root / "1202"
        MainDialog.updateGoogleSheetDownloadTarget(self.window)
        self.use([0, 2], "黄色", lifetime="永久")
        self.use([0], "清除所选标记")
        self.reopen()
        self.assertEqual(self.colors(), [None, None, "#E5BB12"])
        self.use([2], "清除本项目全部标记")
        self.reopen()
        self.assertEqual(self.colors(), [None, None, None])
        self.window.loaded_project_dir = self.root / "1201"
        MainDialog.updateGoogleSheetDownloadTarget(self.window)
        self.assertEqual(self.colors(), ["#26995C", None, None])

    def test_failed_persistent_write_leaves_visible_and_saved_color_unchanged(self):
        self.use([0], "黄色", lifetime="永久")
        with patch.object(self.marks._file, "write_json", side_effect=OSError("fixture")), \
                patch.object(QtWidgets.QMessageBox, "warning") as warning:
            self.use([0], "绿色", lifetime="临时")
            warning.assert_called_once()
        self.assertEqual(self.colors(), ["#E5BB12", None, None])
        self.reopen()
        self.assertEqual(self.colors(), ["#E5BB12", None, None])

    def test_unreadable_marks_do_not_get_overwritten_and_temporary_still_works(self):
        self.storage.file_at(self.mark_path).write_text("{bad json")
        self.reopen()
        self.use([0], "绿色", lifetime="临时")
        with patch.object(QtWidgets.QMessageBox, "warning") as warning:
            self.use([1], "蓝色", lifetime="永久")
            warning.assert_called_once()
        self.assertEqual(self.colors(), ["#26995C", None, None])
        self.assertEqual(self.mark_path.read_text(encoding="utf-8"), "{bad json")

    def test_paint_colors_all_cells_and_retains_a_distinct_selection_color(self):
        table = self.table
        for row in range(table.rowCount()):
            for col in range(table.columnCount()):
                table.setColumnWidth(col, 82)
                if table.item(row, col) is None:
                    table.setItem(row, col, QtWidgets.QTableWidgetItem("示例"))
        table.item(0, 0).setBackground(QtGui.QColor("#F0DDDD"))
        badges = TaskBadgeController(self.window, enabled=lambda _owner: True)
        directory = str(task_directory_for(self.window.loaded_project_dir, "口播", "01"))
        badges.publish("fixture", {directory: TaskBadge("已收取", "success", "徽章仍可见")})
        self.window.resize(540, 200)
        table.resize(530, 190)
        table.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        table.show()
        self.window.show()
        self.app.processEvents()
        table.setCurrentIndex(QtCore.QModelIndex())

        def pixels(row):
            view = table.viewport()
            buffer = view.grab()
            image = buffer.toImage()
            scale = buffer.devicePixelRatio()
            points = [table.visualRect(table.model().index(row, i)).bottomRight() - QtCore.QPoint(3, 2)
                      for i in range(table.columnCount())]
            return [image.pixelColor(round(point.x() * scale), round(point.y() * scale)).name()
                    for point in points]

        original = pixels(0)
        self.use([0], "紫色", lifetime="临时")
        marked = pixels(0)
        self.assertEqual(len(set(marked)), 1, (original, marked))
        self.assertTrue(all(before != after for before, after in zip(original, marked)))
        table.selectRow(0)
        selected = pixels(0)
        self.assertEqual(len(set(selected)), 1, selected)
        self.assertNotEqual(pixels(0), marked)
        table.clearSelection()
        self.use([0], "清除所选标记")
        self.assertEqual(pixels(0), original)
