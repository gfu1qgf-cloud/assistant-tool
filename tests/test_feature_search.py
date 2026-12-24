import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtTest, QtWidgets
from app_plugins.api import MAIN_MENU, TASK_CONTEXT_MENU, TOOLS_MENU, PluginCommand
from app_plugins.host import PluginHost
from app_plugins.menu_usage import PluginMenuUsage
from model.AppDataStorage import ApplicationStorage
from PYUI.main_pyui import MainDialog


class _Window(QtWidgets.QDialog):
    setupToolsMenu = MainDialog.setupToolsMenu
    openFeatureSearch = MainDialog.openFeatureSearch

    def __init__(self):
        super().__init__()
        self.gridLayout = QtWidgets.QGridLayout(self)
        self.flow_guard_settings = {"enabled": False}
        self.loaded_project_dir = "1102"
        self.task_list = [SimpleNamespace(task_id="603"), SimpleNamespace(task_id="717")]
        self.selected = []
        self.calls = []
        self.tabWidget = QtWidgets.QTabWidget(self)
        self.tabWidget.addTab(QtWidgets.QWidget(), "任务")
        self.background_tasks_page = QtWidgets.QWidget()
        self.tabWidget.addTab(self.background_tasks_page, "后台任务")
        self.setupToolsMenu()
        self.offline_mode_action = self.tools_menu.addAction("离线安全模式设置…")
        self.gridLayout.addWidget(self.tabWidget)

    def selectedTaskRows(self):
        return self.selected.copy()

    def load_config(self):
        return {"plugin_enabled": {"disabled_example": False}}

    def appendLog(self, *args, **kwargs):
        pass

    def openSettings(self):
        self.calls.append(("settings", ()))

    def openGeminiKeyManager(self):
        self.calls.append(("keys", ()))

    def startTaskSubmissionAudit(self):
        pass

    def startOralDurationCheck(self):
        pass

    def toggleFlowParameterGuard(self, _enabled):
        pass


class _Plugin:
    plugin_id = "example"
    display_name = "口播工具"

    def register(self, context):
        callback = lambda tag: lambda rows: context.parent_widget.calls.append((tag, rows))
        context.register_command(PluginCommand("clip", "智能剪辑并生成 SRT…", callback("clip"),
            frozenset({TASK_CONTEXT_MENU}), enabled=lambda rows: len(rows) == 1))
        context.register_command(PluginCommand("utility", "字幕整理…", callback("utility"),
            frozenset({MAIN_MENU, TOOLS_MENU}), tooltip="清理多余换行", submenu="字幕工具"))
        context.register_command(PluginCommand("normalize", "字幕格式统一…", callback("normalize"),
            frozenset({TOOLS_MENU})))
        context.register_command(PluginCommand("hidden", "隐藏功能", callback("hidden"),
            frozenset({TASK_CONTEXT_MENU}), visible=lambda rows: False))


class FeatureSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.window = _Window()
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        self.host = self.window.plugin_host = PluginHost(self.window)
        file = ApplicationStorage(self.enterContext(tempfile.TemporaryDirectory())).for_plugin("plugin_menu").file("usage.json")
        self.host._menu_usage = PluginMenuUsage(file)
        self.host.install(_Plugin())
        self.host.install(type("Disabled", (_Plugin,), {"plugin_id": "disabled_example"})())
        self.host.attach_main_menu(self.window.main_menu_bar)
        self.host.attach_tools_menu(self.window.tools_menu)
        self.addCleanup(self.host._menu_usage_timer.stop)

    def dialog(self):
        from PYUI.feature_search import FeatureSearchDialog
        dialog = FeatureSearchDialog(self.window, self.window._feature_navigation)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        return dialog

    def test_deduplicate_visible_menus_and_resolve_through_live_action(self):
        dialog = self.dialog()
        dialog.search.setText("字幕 整理")
        self.assertEqual(dialog.matches.topLevelItemCount(), 1)
        self.assertIn("插件 › 字幕工具", dialog.matches.currentItem().text(1))
        dialog.run_button.click()
        self.assertTrue(dialog.trigger_chosen())
        self.assertFalse(dialog.trigger_chosen())
        self.assertEqual(self.window.calls, [("utility", ())])
        self.assertGreater(self.host._menu_usage.score("example.utility"), 0)

    def test_scope_shows_only_selected_tasks_and_blocks_changed_snapshot(self):
        dialog = self.dialog()
        dialog.search.setText("ＳＲＴ")
        self.assertEqual(dialog.matches.topLevelItemCount(), 0)
        self.window.selected = [1]
        dialog = self.dialog()
        dialog.search.setText("ＳＲＴ")
        self.assertEqual(dialog.matches.topLevelItemCount(), 1)
        self.assertIn("所选任务", dialog.matches.currentItem().text(1))
        dialog.run_button.click()
        self.assertTrue(dialog.trigger_chosen())
        self.assertEqual(self.window.calls, [("clip", (1,))])
        dialog = self.dialog()
        dialog.search.setText("隐藏功能")
        self.assertEqual(dialog.matches.topLevelItemCount(), 0)
        dialog.search.setText("SRT")
        dialog.run_button.click()
        self.window.task_list[1] = SimpleNamespace(task_id="717")
        with patch("PYUI.feature_search.QtWidgets.QMessageBox.information") as changed:
            self.assertFalse(dialog.trigger_chosen())
        changed.assert_called_once()
        self.assertEqual(self.window.calls, [("clip", (1,))])

    def test_unavailable_command_does_not_trigger(self):
        self.window.selected = [0, 1]
        dialog = self.dialog()
        dialog.search.setText("srt")
        self.assertIn("暂不可用", dialog.matches.currentItem().text(1))
        self.assertFalse(dialog.run_button.isEnabled())
        dialog.search.setText("字幕整理")
        dialog.run_button.click()
        self.host.update_command("example", "utility", enabled=False)
        self.assertFalse(dialog.trigger_chosen())
        self.assertEqual(self.window.calls, [])

    def test_ctrl_k_and_enter_reach_background_tab(self):
        dialog_seen = []

        def select_background():
            dialog = self.app.activeModalWidget()
            if dialog is None:
                return
            dialog_seen.append(dialog.windowTitle())
            dialog.search.setText("后台任务")
            QtTest.QTest.keyClick(dialog.search, QtCore.Qt.Key.Key_Return)
            if dialog.isVisible():
                dialog.reject()

        self.window.resize(800, 500)
        self.window.show()
        self.window.activateWindow()
        self.app.processEvents()
        QtCore.QTimer.singleShot(50, select_background)
        QtTest.QTest.keyClick(self.window, QtCore.Qt.Key.Key_K, QtCore.Qt.KeyboardModifier.ControlModifier)
        self.app.processEvents()
        self.assertEqual(dialog_seen, ["查找功能"])
        self.assertIs(self.window.tabWidget.currentWidget(), self.window.background_tasks_page)

