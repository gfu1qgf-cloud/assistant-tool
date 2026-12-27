import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from qt_compat import QtCore, QtWidgets
from app_plugins.api import MAIN_MENU, TASK_CONTEXT_MENU, TOOLS_MENU, PluginCommand
from app_plugins.host import PluginHost
from app_plugins.menu_usage import PRIMARY_LIMIT, PluginMenuUsage, arrange_menu
from app_plugins.builtin.qr_tools.plugin import QRToolsPlugin
from app_plugins.builtin.quick_workbench.plugin import QuickWorkbenchPlugin
from model.AppDataStorage import ApplicationStorage


def child(menu, name):
    return next(action.menu() for action in menu.actions() if action.text() == name)


class Window(QtWidgets.QWidget):
    def load_config(self):
        return {"plugin_enabled": {"test_disabled": False}}

    def appendLog(self, *_args, **_kwargs):
        pass


class Commands:
    plugin_id = "menu_example"
    required_api_version = 1

    def __init__(self):
        self.calls = []
        self.checked = False

    def register(self, ctx):
        for n in range(PRIMARY_LIMIT + 3):
            ctx.register_command(PluginCommand(f"open{n}", f"命令 {n}",
                lambda rows, idx=n: self.calls.append((idx, rows)),
                frozenset({MAIN_MENU, TOOLS_MENU}), order=n))
        for key in ("one", "two"):
            ctx.register_command(PluginCommand(key, key, lambda _rows: None,
                frozenset({MAIN_MENU}), order=99, submenu="保留分组"))
        ctx.register_command(PluginCommand("task", "右键命令", lambda _rows: None,
            frozenset({TASK_CONTEXT_MENU}), order=0))
        ctx.register_command(PluginCommand("cancel", "取消", lambda _rows: False,
            frozenset({MAIN_MENU}), order=99))


class PluginMenuUsageTests(unittest.TestCase):
    def test_local_score_persists_and_fades_away(self):
        with tempfile.TemporaryDirectory() as temp:
            file = ApplicationStorage(temp).for_plugin("plugin_menu").file("usage.json")
            now = [1_700_000_000]
            usage = PluginMenuUsage(file, clock=lambda: now[0])
            for _ in range(6):
                usage.record("demo.regular")
            usage.flush()
            self.assertFalse(usage.dirty)
            loaded = PluginMenuUsage(file, clock=lambda: now[0])
            groups = {"first": ["a.first"], "used": ["demo.regular"]}
            self.assertEqual(arrange_menu(groups, loaded), (["used", "first"], [], {"used": 1}))
            now[0] += 86400 * 365
            self.assertNotIn("used", arrange_menu(groups, loaded)[2])
            self.assertEqual(set(file.read_json()["commands"]["demo.regular"]), {"day", "score"})

    def test_bad_usage_file_falls_back_to_default(self):
        with tempfile.TemporaryDirectory() as temp:
            file = ApplicationStorage(temp).for_plugin("plugin_menu").file("usage.json")
            file.write_json({"version": 1, "commands": {"a.b": {"score": True, "day": 42},
                                                         "x.y": {"score": -5, "day": 123}}})
            usage = PluginMenuUsage(file)
            self.assertEqual(arrange_menu({"a": ["a.b"], "x": ["x.y"]}, usage), (["a", "x"], [], {}))


class PluginMenuUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.window = Window()
        self.host = PluginHost(self.window)
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        file = ApplicationStorage(self.base).for_plugin("plugin_menu").file("usage.json")
        self.host._menu_usage = PluginMenuUsage(file, clock=lambda: 1_700_000_000)
        self.host.attach_main_menu(QtWidgets.QMenuBar(self.window))
        self.host.attach_tools_menu(QtWidgets.QMenu("工具", self.window))
        self.addCleanup(self.window.close)
        self.addCleanup(self.host._menu_usage_timer.stop)

    def test_real_qr_and_ball_visible_and_tools_remain_compatible(self):
        workbench = self.host.install(QuickWorkbenchPlugin())
        self.host.install(QRToolsPlugin())
        self.host.install(Commands())
        disabled = type("Disabled", (Commands,), {"plugin_id": "test_disabled"})()
        self.host.install(disabled)
        menu = self.host.menu
        self.assertIn("二维码识别与生成…", [a.text() for a in child(menu,"全部插件").actions()])
        ball = child(menu, "快捷工作台")
        self.assertEqual(
            [a.text() for a in ball.actions()],
            ["快捷工作台 · 悬浮球", "找回悬浮球", "生成 UUID 并复制", "二维码生成面板…", "临时 TOTP 验证码…"],
        )
        self.assertIn("二维码生成面板…", [a.text() for a in self.host.tools_menu.actions()])
        self.assertNotIn("test_disabled.open0", self.host._main_actions)
        self.assertFalse(self.host.is_enabled("test_disabled"))
        toggle = self.host._main_actions["quick_workbench.toggle_ball"]
        tool = self.host._tool_actions["quick_workbench.toggle_ball"]
        self.assertIs(toggle, child(child(menu, "全部插件"), "快捷工作台").actions()[0])
        workbench.context.update_command("toggle_ball", checked=True)
        self.assertTrue(toggle.isChecked())
        self.assertTrue(tool.isChecked())
        workbench.context.update_command("toggle_ball", checked=False)
        self.assertFalse(toggle.isChecked())
        self.assertFalse(tool.isChecked())

    def test_hot_action_moves_on_reopen_and_all_menu_keeps_original_order(self):
        sample = self.host.install(Commands())
        menu = self.host.menu
        self.assertEqual(len([a for a in menu.actions() if a.objectName().startswith("menu_example_")]), PRIMARY_LIMIT)
        more = child(menu, "更多插件")
        cold = self.host._main_actions["menu_example.open10"]
        self.assertIn(cold, more.actions())
        all_menu = child(menu, "全部插件")
        self.assertIs(all_menu.actions()[10], cold)
        self.assertEqual([a.text() for a in child(more, "保留分组").actions()], ["one", "two"])
        for _ in range(3):
            cold.trigger()
        self.assertEqual(sample.calls, [(10, ())] * 3)  # One callback even when in multiple menus.
        self.assertNotIn(cold, menu.actions())
        menu.popup(QtCore.QPoint(10, 10))
        self.app.processEvents()
        self.assertIs(menu.actions()[2], cold)
        self.assertFalse(cold.icon().isNull())
        self.assertEqual(child(menu, "全部插件").actions()[0].text(), "命令 0")
        self.assertNotIn(cold, child(menu, "更多插件").actions())
        menu.hide()
        self.host._flush_menu_usage()
        saved = self.host._menu_usage.file.read_json()
        self.assertEqual(saved["commands"]["menu_example.open10"]["score"], 3)

    def test_usage_ignores_programmatic_failed_and_right_click_commands(self):
        self.host.install(Commands())
        self.host.invoke("menu_example.open0")
        self.host._main_actions["menu_example.cancel"].trigger()
        right_click = QtWidgets.QMenu(self.window)
        self.host.populate_task_context_menu(right_click, [12])[0].trigger()
        self.assertFalse(self.host._menu_usage.dirty)
        self.host._tool_actions["menu_example.open0"].trigger()
        self.assertEqual(self.host._menu_usage.score("menu_example.open0"), 1)
        self.assertFalse(self.host._menu_usage.score("menu_example.task"))

    def test_usage_save_errors_do_not_hide_commands(self):
        self.host.install(Commands())
        first = self.host._main_actions["menu_example.open0"]
        first.trigger()
        with patch.object(self.host._menu_usage.file, "write_json", side_effect=OSError):
            self.host._flush_menu_usage()
        self.assertTrue(self.host._menu_usage.dirty)
        self.assertIn(first, self.host.menu.actions())
