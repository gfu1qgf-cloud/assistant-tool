"""Check shared hint sizing in real plugin panels without external services."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from qt_compat import QtGui, QtWidgets, delete_qobject
from PYUI.wrapped_hint import WrappedHint
from app_plugins.builtin.ai_agent_assistant.reference_ui import ReferenceUploadDialog
from app_plugins.builtin.flow_assistant.status_ui import status_area
from app_plugins.builtin.flow_assistant.timing_ui import TimingSettings
from app_plugins.builtin.google_drive_browser.sheet_range_editor import SheetRangeEditor


class PluginWrappedHintsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def events(self):
        for _ in range(6):
            self.app.processEvents()

    def show(self, widget, width=400):
        self.addCleanup(delete_qobject, widget)
        widget.resize(width, 420)
        widget.setFont(QtGui.QFont("Microsoft YaHei UI", 14))
        widget.show()
        self.events()

    def check(self, hint):
        self.assertIsInstance(hint, WrappedHint)
        self.assertTrue(hint.isVisible())
        self.assertGreaterEqual(hint.height(), hint.heightForWidth(hint.width()))

    def test_existing_minimum_is_preserved_when_text_grows_and_shrinks(self):
        pane = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(pane)
        hint = WrappedHint(pane)
        hint.setMinimumHeight(42)
        layout.addWidget(hint)
        layout.addStretch(1)
        self.show(pane, 270)
        self.assertIs(hint.parentWidget(), pane)
        hint.setText("多行说明不能裁掉最后一行。" * 7)
        self.events()
        self.check(hint)
        self.assertGreater(hint.minimumHeight(), 42)
        hint.setText("完成。")
        self.events()
        self.assertEqual(hint.minimumHeight(), 42)

    def test_flow_help_wraps_but_compact_status_keeps_its_height(self):
        settings = TimingSettings()
        self.show(settings)
        settings.status.setText("时间设置已经修改，其他页面仍可继续使用。" * 4)
        self.events()
        self.check(settings.status)
        compact = status_area(QtWidgets.QLabel(settings), 2)
        height = compact.minimumHeight()
        compact.setText("固定高度的状态摘要，悬停可看全文。" * 5)
        self.events()
        self.assertNotIsInstance(compact, WrappedHint)
        self.assertFalse(compact.wordWrap())
        self.assertEqual(compact.maximumHeight(), height)

    def test_bounded_preview_preserves_cap_and_exposes_full_plain_text(self):
        pane = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(pane)
        hint = WrappedHint(pane, tooltip_on_overflow=True)
        hint.setMaximumHeight(50)
        layout.addWidget(hint)
        layout.addStretch(1)
        self.show(pane, 270)
        hint.setText("需要查看详细错误。" * 10 + "<最后一行>")
        self.events()
        self.assertEqual(hint.height(), 50)
        self.assertIn("&lt;最后一行&gt;", hint.toolTip())
        hint.setText("已完成。")
        self.events()
        self.assertEqual(hint.toolTip(), "")

    def test_sheets_range_hint_wraps_without_changing_the_range(self):
        editor = SheetRangeEditor("A1:D100")
        self.show(editor, 270)
        self.check(editor.hint)
        self.assertEqual(editor.raw, "A1:D100")
        editor.hint.setText("区域说明可以显示多行，固定区域和端口参数都不受影响。" * 4)
        self.events()
        self.check(editor.hint)
        self.assertEqual(editor.raw, "A1:D100")

    def test_agent_reference_help_grows_without_resizing_table_rows(self):
        plugin = SimpleNamespace(dialog=None, context=SimpleNamespace(parent_widget=None), store=Mock())
        plugin.store.settings.return_value = {}
        plan = [{"task_id": "001", "files": [{"thumbnail": "", "path": "fixture.png", "size": 128}]}]
        with patch("app_plugins.builtin.ai_agent_assistant.reference_ui.GoogleAccountManager") as manager:
            manager.return_value.snapshot.return_value = {"bindings": {}, "accounts": []}
            dialog = ReferenceUploadDialog(plugin, plan)
        self.show(dialog, 520)
        table = dialog.table
        self.assertEqual(table.rowHeight(0), 110)
        initial_word_wrap = table.wordWrap()
        dialog.error.setText("上传目录不可用，请重新检查所选账号和文件夹。" * 5)
        self.events()
        self.check(dialog.error)
        self.assertEqual(table.rowHeight(0), 110)
        self.assertEqual(table.wordWrap(), initial_word_wrap)
        self.assertEqual(table.item(0, 2).text(), "fixture.png")


if __name__ == "__main__":
    unittest.main()
