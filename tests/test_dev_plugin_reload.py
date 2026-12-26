"""Real module generations, menu callbacks and frozen-entry regressions."""
from pathlib import Path
from shutil import copytree
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtTest, QtWidgets
from app_plugins.api import MAIN_MENU, PluginCommand
from app_plugins.builtin.temporary_totp import TemporaryTotpPlugin
from app_plugins import dev_reload
from app_plugins.host import PluginHost
from PYUI.plugin_manager_pyui import PluginManagerDialog
from tests.test_plugin_manager import Window


class OtherPlugin:
    plugin_id = "other"
    display_name = "不应受影响的插件"

    def register(self, context):
        context.register_command(PluginCommand("open", self.display_name, lambda _: "other",
                                              frozenset({MAIN_MENU})))


class DevelopmentReloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name) / "plugin"
        package = Path(sys.modules[TemporaryTotpPlugin.__module__].__file__).parent
        copytree(package, self.source)
        self.window = Window()
        self.host = PluginHost(self.window)
        self.old = self.host.install(TemporaryTotpPlugin())
        self.window.temporary_totp_plugin = self.old
        self.other = self.host.install(OtherPlugin())
        self.host.start_all()
        self.host.attach_main_menu(QtWidgets.QMenuBar(self.window))
        self.host.attach_tools_menu(QtWidgets.QMenu("工具", self.window))
        self.addCleanup(self._cleanup)
        redirect = patch.object(dev_reload, "_source_directory", return_value=self.source)
        redirect.start()
        self.addCleanup(redirect.stop)

    def _cleanup(self):
        self.host.stop_all()
        for gen in getattr(self.host, "_development_generations", {}).values():
            gen.release()
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def edit(self, file, old, new):
        path = self.source / file
        content = path.read_text(encoding="utf-8")
        self.assertIn(old, content)
        path.write_text(content.replace(old, new, 1), encoding="utf-8")

    def test_real_package_refreshes_menu_instance_and_snapshot_ui_without_rebuilding_other_actions(self):
        key = "temporary_totp.open"
        main, tools = self.host._main_actions[key], self.host._tool_actions[key]
        other = self.host._main_actions["other.open"]
        self.edit("plugin.py", "version='1.0'", "version='1.1'")
        self.edit("plugin.py", "'临时TOTP验证码…'", "'TOTP 开发预览…'")
        self.edit("ui.py", "'临时TOTP验证码'", "'新版 TOTP 测试窗口'")
        new = self.host.reload_plugin_for_development("temporary_totp")
        self.assertEqual(new.version, "1.1")
        self.assertIs(self.host.plugin("temporary_totp"), new)
        self.assertIs(self.window.temporary_totp_plugin, new)
        self.assertIs(self.host.plugin("other"), self.other)
        self.assertIs(self.host._main_actions["other.open"], other)
        self.assertEqual(main.text(), "TOTP 开发预览…")
        self.assertEqual(tools.text(), "TOTP 开发预览…")
        self.assertEqual(TemporaryTotpPlugin.version, "1.0")
        # A later disk edit is not mixed into a running generation's UI.
        self.edit("ui.py", "'新版 TOTP 测试窗口'", "'未重载的临时编辑'")
        main.trigger()
        self.assertIsNone(self.old.dialog)
        self.assertEqual(new.dialog.windowTitle(), "新版 TOTP 测试窗口")
        new.dialog.close()
        previous = self.host._development_generations["temporary_totp"]
        self.edit("plugin.py", "version='1.1'", "version='1.2'")
        new2 = self.host.reload_plugin_for_development("temporary_totp")
        self.assertIsNot(new2, new)
        self.assertEqual(new2.version, "1.2")
        self.assertNotIn(previous.name, sys.modules)
        self.assertNotIn(previous, sys.meta_path)
        self.assertEqual(self.host.invoke(key).windowTitle(), "未重载的临时编辑")

    def test_syntax_and_start_failures_do_not_replace_working_code_or_actions(self):
        key = "temporary_totp.open"
        command = self.host._commands[key]
        action = self.host._main_actions[key]
        before = set(sys.meta_path)
        with patch.object(self.old, "stop", wraps=self.old.stop) as stop:
            self.edit("ui.py", "import math", "def (")
            with self.assertRaises(SyntaxError):
                self.host.reload_plugin_for_development("temporary_totp")
            self.edit("ui.py", "def (", "raise RuntimeError('test failed dialog import')")
            with self.assertRaisesRegex(RuntimeError, "test failed dialog import"):
                self.host.reload_plugin_for_development("temporary_totp")
            self.edit("ui.py", "raise RuntimeError('test failed dialog import')", "import math")
            self.edit("plugin.py", "def start(self):return None", "def start(self):raise RuntimeError('test startup error')")
            with self.assertRaisesRegex(RuntimeError, "test startup error"):
                self.host.reload_plugin_for_development("temporary_totp")
            stop.assert_not_called()
        self.assertEqual(set(sys.meta_path), before)
        self.assertIs(self.host.plugin("temporary_totp"), self.old)
        self.assertIs(self.host._commands[key], command)
        self.assertEqual(action.text(), "临时TOTP验证码…")
        self.assertIsNotNone(self.host.invoke(key))

    def test_open_plugin_window_is_not_closed_by_reload(self):
        dialog = self.old.open_dialog()
        self.assertTrue(dialog.isVisible())
        with self.assertRaisesRegex(RuntimeError, "先关闭"):
            self.host.reload_plugin_for_development("temporary_totp")
        self.assertTrue(dialog.isVisible())
        self.assertIs(self.host.plugin("temporary_totp"), self.old)

    def test_unsafe_registration_or_stop_refusal_keeps_live_menu(self):
        key = "temporary_totp.open"
        action = self.host._main_actions[key]
        self.edit("plugin.py", "order=90", "order=91")
        with self.assertRaisesRegex(ValueError, "菜单结构"):
            self.host.reload_plugin_for_development("temporary_totp")
        self.edit("plugin.py", "order=91", "order=90")
        self.edit("plugin.py", "'临时TOTP验证码…'", "'测试标题…'")
        with patch.object(self.old, "stop", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "未能安全停止"):
                self.host.reload_plugin_for_development("temporary_totp")
        self.assertEqual(action.text(), "临时TOTP验证码…")
        self.assertIs(self.host.plugin("temporary_totp"), self.old)
        self.assertFalse(getattr(self.host, "_development_generations", {}))

    def test_daily_plugin_settings_and_unsupported_entries_not_affected(self):
        dialog = PluginManagerDialog(self.host, self.window)
        dialog.reload()
        dialog.table.item(1, 0).setCheckState(QtCore.Qt.CheckState.Unchecked)
        dialog.table.selectRow(1)
        self.assertFalse(dialog.reload_button.isEnabled())
        self.assertIn("暂未接入", dialog.reload_button.toolTip())
        dialog.table.selectRow(0)
        self.edit("plugin.py", "version='1.0'", "version='1.9'")
        self.assertTrue(dialog.reload_button.isEnabled())
        dialog.reload_button.click()
        self.assertIn("已重载", dialog.status.text())
        self.assertEqual(dialog.table.item(0, 2).text(), "1.9")
        self.assertFalse(dialog.choices()["other"])
        self.assertTrue(dialog.save_button.isEnabled())
        self.assertEqual(self.window.config, {})

    def test_frozen_runtime_has_no_reload_entry_and_guards_both_service_entry_points(self):
        with patch.object(sys, "frozen", True, create=True):
            dialog = PluginManagerDialog(self.host, self.window)
            dialog.reload()
            self.assertIsNone(dialog.reload_button)
            self.assertFalse(any("重载" in button.text() for button in dialog.findChildren(QtWidgets.QPushButton)))
            self.assertFalse(any("重载" in action.text() for action in dialog._create_context_menu().actions()))
            with self.assertRaisesRegex(RuntimeError, "EXE"):
                self.host.reload_plugin_for_development("temporary_totp")
            with self.assertRaisesRegex(RuntimeError, "EXE"):
                dev_reload.reload_plugin(self.host, "temporary_totp")
        self.assertIs(self.host.plugin("temporary_totp"), self.old)

    def test_only_selected_plugin_jobs_block_reload_including_result_callbacks(self):
        manager = self.host.background_tasks
        working = threading.Event()
        with patch.object(manager, "_log"):
            try:
                runner = lambda _payload, _context: working.wait(5)
                foreign = manager.submit(owner="other", title="其他插件任务", runner=runner, kind="network")
                own = manager.submit(owner="temporary_totp", title="模拟本插件任务", runner=runner, kind="network")
                callback_settled = []
                own.finished.connect(lambda: callback_settled.append(manager.is_owner_settled("temporary_totp")))
                with self.assertRaisesRegex(RuntimeError, "后台任务"):
                    self.host.reload_plugin_for_development("temporary_totp")
                manager.cancel(own.task_id)
                working.set()
                for _ in range(200):
                    if manager.is_settled():
                        break
                    QtTest.QTest.qWait(10)
                self.assertTrue(manager.is_settled())
                self.assertEqual(callback_settled, [False])
                self.assertEqual(manager.get(foreign.task_id)["status"], "succeeded")
                working.clear()
                foreign_running = manager.submit(owner="other", title="另一个任务", runner=runner, kind="network")
                for _ in range(200):
                    if manager.get(foreign_running.task_id)["status"] == "running":
                        break
                    QtTest.QTest.qWait(10)
                self.assertEqual(manager.get(foreign_running.task_id)["status"], "running")
                self.assertIsNot(self.host.reload_plugin_for_development("temporary_totp"), self.old)
                self.assertEqual(manager.get(foreign_running.task_id)["status"], "running")
            finally:
                working.set()
                for _ in range(200):
                    if manager.is_settled():
                        break
                    QtTest.QTest.qWait(10)
        self.assertTrue(manager.is_settled())
