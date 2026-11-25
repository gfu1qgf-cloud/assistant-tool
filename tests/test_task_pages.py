from pathlib import Path
from tempfile import TemporaryDirectory
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock

from qt_compat import QtCore, QtWidgets
from app_plugins.api import TaskBadge
from app_plugins.builtin.task_audio_subtitle import TaskAudioSubtitlePlugin
from PYUI.main_pyui import MainDialog
from PYUI.task_badges import TaskBadgeController
from PYUI.task_pages import TaskPages, task_page_kind


def task(task_id, task_type, submission=""):
    return SimpleNamespace(task_id=task_id, task_type=task_type, submission_task_type=submission)


class TaskPagesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.window = QtWidgets.QWidget()
        self.window.loaded_project_dir = Path(self.temp.name)
        self.window.task_list = [
            task("01", "常规短reels"), task("01", "FL 短口播"),
            task("03", "图片转动画"), task("04", "FL 长口播"), task("05", "reels3"),
        ]
        table = QtWidgets.QTableWidget(len(self.window.task_list), 2, self.window)
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        for row, entry in enumerate(self.window.task_list):
            table.setItem(row, 0, QtWidgets.QTableWidgetItem(entry.task_id))
        self.table = self.window.task_table_widget = table
        self.pages = self.window.task_pages = TaskPages(table, self.window)
        self.pages.set_tasks(self.window.task_list)
        for method in ("selectedTaskRows", "visibleTaskRows", "taskTargetsForRows"):
            setattr(self.window, method, MethodType(getattr(MainDialog, method), self.window))

    def tearDown(self):
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def test_classification_preserves_explicit_routing_and_normalizes_case(self):
        for type_name, submission, expected in (
            ("FL短口播", "", "oral"), ("Talking-head", "", "oral"), ("短片", "口播", "oral"),
            ("ＲＥＥＬＳ", "", "reels"), ("常规短reels2", "", "reels"),
            ("口播转Reels", "", "reels"), ("常规短reels", "口播", "reels"),
            ("图片转动画", "", "other"),
        ):
            with self.subTest(type_name=type_name):
                self.assertEqual(task_page_kind(task("01", type_name, submission)), expected)

    def test_tab_switch_and_ctrl_a_keep_only_visible_source_rows(self):
        self.assertEqual(self.window.visibleTaskRows(), [1, 3])
        self.table.selectAll()
        self.assertEqual(self.window.selectedTaskRows(), [1, 3])
        self.assertEqual(self.pages.tabs.tabText(0), "口播 (2)")
        self.pages.tabs.setCurrentIndex(1)
        self.assertEqual(self.pages.tabs.tabText(1), "REELS (2) · 其他 1")
        self.assertEqual(self.window.selectedTaskRows(), [])
        self.table.selectAll()
        self.assertEqual(self.window.selectedTaskRows(), [0, 2, 4])
        targets = self.window.taskTargetsForRows(self.window.selectedTaskRows())
        self.assertEqual([Path(row["target_dir"]).parent.name for row in targets],
                         ["常规短reels", "图片转动画", "reels3"])
        self.assertEqual(self.table.item(1, 0).text(), "01")

    def test_unread_filter_intersects_both_tabs_and_never_reveals_hidden_rows(self):
        badge = TaskBadgeController(self.window, enabled=lambda _owner: True)
        paths = [row["target_dir"] for row in self.window.taskTargetsForRows(range(5))]
        badge.publish("agent", {paths[0]: TaskBadge("已收取", "success", "", True),
                                paths[3]: TaskBadge("已收取", "success", "", True)})
        badge.set_filter("agent", True)
        self.assertEqual(self.window.visibleTaskRows(), [3])
        self.table.selectAll()
        self.pages.tabs.setCurrentIndex(1)
        self.assertEqual(self.window.selectedTaskRows(), [])
        self.assertEqual(self.window.visibleTaskRows(), [0])
        self.table.selectAll()
        badge.set_filter("agent", False)
        self.assertEqual(self.window.visibleTaskRows(), [0, 2, 4])
        self.assertEqual(self.window.selectedTaskRows(), [0])
        self.pages.tabs.setCurrentIndex(0)
        self.assertEqual(self.window.visibleTaskRows(), [1, 3])

    def test_only_reels_loads_into_nonempty_page_and_bulk_audio_stays_on_page(self):
        self.window.task_list = [task("06", "REELS")]
        self.table.setRowCount(1)
        self.pages.set_tasks(self.window.task_list)
        self.assertEqual(self.pages.tabs.currentIndex(), 1)
        plugin = TaskAudioSubtitlePlugin()
        plugin.context = SimpleNamespace(parent_widget=self.window)
        plugin.start_audio = Mock()
        plugin.start_subtitles = Mock()
        plugin.current_subtitle_settings = Mock(return_value={})
        plugin.generate_all_audio()
        plugin.start_audio.assert_called_once_with([0], True, False)
        self.pages.tabs.setCurrentIndex(0)
        plugin.generate_all_subtitles()
        plugin.start_subtitles.assert_called_once_with([], {})
