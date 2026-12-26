"""Bookmark shortcut: no new store, service, import or browser launch."""
from pathlib import Path
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, MagicMock, patch

from qt_compat import QtCore, QtGui, QtTest, QtWidgets
from app_plugins.builtin.chrome_launcher import ChromeLauncherPlugin, ChromeLauncherQuickActions


class BookmarkQuickActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        if os.environ.get('BOOKMARK_CARD_SCREENSHOT'):
            font_id=QtGui.QFontDatabase.addApplicationFont('C:/Windows/Fonts/msyh.ttc')
            families=QtGui.QFontDatabase.applicationFontFamilies(font_id)
            if families: cls.app.setFont(QtGui.QFont(families[0],9))

    def test_chrome_card_keeps_previous_next_and_direct_bookmarks(self):
        plugin = SimpleNamespace(open_launcher=Mock(), launch_next_profile=Mock(),
                                 launch_previous_profile=Mock(), open_bookmarks=Mock())
        panel = ChromeLauncherQuickActions(plugin)
        try:
            self.assertIs(panel.layout().itemAtPosition(2, 0).widget(), panel.bookmarks_button)
            self.assertIs(panel.layout().itemAtPosition(2, 1).widget(), panel.bookmarks_button)
            panel.bookmarks_button.click()
            plugin.open_bookmarks.assert_called_once_with()
            plugin.open_launcher.assert_not_called()
            panel.previous_button.click()
            panel.next_button.click()
            plugin.launch_previous_profile.assert_called_once_with()
            plugin.launch_next_profile.assert_called_once_with()
        finally:
            panel.close()

    def test_bookmarks_reuse_existing_chrome_namespace_and_panel(self):
        from model.AppDataStorage import ApplicationStorage
        from PYUI.chrome_runner_pyui import ChromeRunnerDialog
        with tempfile.TemporaryDirectory() as temp:
            storage = ApplicationStorage(Path(temp) / 'private').for_plugin('chrome_launcher')
            plugin = ChromeLauncherPlugin()
            context = SimpleNamespace(storage=storage, parent_widget=None, register_command=Mock(),
                                      register_settings_page=Mock(), register_main_widget=Mock())
            plugin.register(context)
            with patch.object(ChromeRunnerDialog, 'load_profiles', lambda _self: None):
                dialog = ChromeRunnerDialog(config_path=str(Path(temp) / 'config.json'),
                                            bookmark_context=context, language_storage=storage)
            plugin.dialog = dialog
            try:
                data = storage.file('bookmarks/library.json')
                dialog.bookmarks_panel.library.add('示例', 'https://example.test/bookmark')
                before = data.path.read_bytes()
                with patch.object(dialog, 'exec', return_value=0) as opened:
                    plugin.open_bookmarks()
                    plugin.open_bookmarks()
                self.assertEqual(opened.call_count, 2)
                self.assertIs(dialog.environment_tabs.currentWidget(), dialog.bookmarks_panel)
                self.assertEqual(dialog.bookmarks_panel.table.rowCount(), 1)
                self.assertEqual(data.path.read_bytes(), before)
            finally:
                plugin.stop()
                dialog.deleteLater()
                self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)


if __name__=='__main__':unittest.main()
