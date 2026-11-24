import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from qt_compat import QtCore, QtTest, QtWidgets
from model.AppDataStorage import ApplicationStorage
from model.GoogleAccounts import GoogleAccountManager
from PYUI.google_accounts_pyui import GoogleAccountsPage


class GoogleAccountsUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.manager = GoogleAccountManager(ApplicationStorage(self.temp.name))
        from test_google_authorization_registry import fixture_registry
        self.manager.registry = fixture_registry()
        self.page = GoogleAccountsPage(manager=self.manager)

    def tearDown(self):
        self.page.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_construct_and_show_empty_page_do_not_write_credentials(self):
        self.page.show(); self.app.processEvents()
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])
        self.assertFalse(self.page.login_button.isEnabled())
        self.assertEqual(self.page.accounts.rowCount(), 0)

    def test_core_settings_contains_google_page_not_plugin(self):
        from PYUI.main_setting_pyui import MainSettingDialog
        with patch.object(MainSettingDialog, 'load_config'):
            dialog = MainSettingDialog()
        try:
            index = dialog.settingTabWidget.indexOf(dialog.google_accounts_page)
            self.assertEqual(dialog.settingTabWidget.tabText(index), 'Google 账号')
            self.assertFalse(dialog.google_accounts_page.property('settings_plugin_id'))
            self.assertEqual(dialog.settings_navigation.items[index].parent().text(0), '程序设置')
        finally:
            dialog.deleteLater(); self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def test_add_from_main_settings_opens_visible_modal_with_primary_login_action(self):
        from types import SimpleNamespace
        QTest = QtTest.QTest
        from PYUI.main_setting_pyui import MainSettingDialog
        from test_google_accounts import CLIENT
        self.manager.add_client(CLIENT, 'Fixture')
        tasks = Mock(); tasks.records.return_value = []
        host = SimpleNamespace(background_tasks=tasks, google_authorizations=self.manager.registry,
                               plugin=lambda _key: None, create_settings_pages=lambda *_args, **_kwargs: [])
        with patch.object(MainSettingDialog, 'load_config'), patch(
                'PYUI.google_accounts_pyui.GoogleAccountManager', return_value=self.manager):
            dialog = MainSettingDialog(plugin_host=host)
        try:
            page = dialog.google_accounts_page
            index = dialog.settingTabWidget.indexOf(page)
            dialog.show(); dialog.settings_navigation.tree.setCurrentItem(dialog.settings_navigation.items[index])
            self.app.processEvents()
            self.assertTrue(page.login_button.isVisible())
            QTest.mouseClick(page.login_button, QtCore.Qt.MouseButton.LeftButton)
            self.app.processEvents()
            self.assertIs(self.app.activeModalWidget(), page.setup_box)
            self.assertEqual(page.setup_box.windowTitle(), '添加 Google 账号')
            self.assertTrue(page.continue_button.isVisible())
            self.assertTrue(page.continue_button.isDefault())
            self.assertFalse(page.client_row.isVisible())
            tasks.submit.assert_not_called()
            QTest.mouseClick(page.continue_button, QtCore.Qt.MouseButton.LeftButton)
            self.assertTrue(tasks.submit.call_args.kwargs['payload']['identity_only'])
            self.assertIn('等待浏览器', page.setup_heading.text())
            self.assertTrue(page.cancel_setup_login.isVisible())
            self.assertFalse(page.copy_setup_link.isEnabled())
            publish_url = tasks.submit.call_args.kwargs['runner'].keywords['publish_url']
            url = 'https://accounts.google.com/o/oauth2/v2/auth?state=synthetic'
            publish_url(url)
            page.receive_authorization_url()
            self.assertTrue(page.copy_setup_link.isEnabled())
            with patch.object(QtWidgets.QApplication, 'clipboard') as clipboard:
                page.copy_setup_link.click()
            clipboard.return_value.setText.assert_called_once_with(url)
            self.assertNotIn(url, page.setup_status.text())
            page.dismiss_setup.click()
            self.assertFalse(page.setup_box.isVisible())
            self.assertTrue(page.cancel_button.isVisible())
            self.assertTrue(page.copy_background_link.isEnabled())
            self.assertIsNotNone(page.handle)
            page.cancel_button.click()
            self.assertFalse(page.copy_background_link.isEnabled())
            self.assertEqual(page.authorization_url, '')
            tasks.submit.return_value.requestInterruption.assert_called_once()
        finally:
            dialog.deleteLater(); self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def test_reload_lists_only_public_account_data_and_no_autobind(self):
        from test_google_accounts import CLIENT, IDENTITY, token
        key = self.manager.add_client(CLIENT, 'Fixture')
        self.manager.save_login(key, IDENTITY, token())
        before = self.manager.file.path.read_bytes()
        self.page.reload()
        self.assertEqual(self.page.accounts.item(0, 0).text(), IDENTITY['email'])
        self.assertNotIn('fixture-secret', self.page.accounts.item(0, 1).text())
        self.assertEqual(self.manager.snapshot()['bindings'], {})
        self.assertEqual(before, self.manager.file.path.read_bytes())

    def test_first_add_button_opens_guided_client_import_without_network(self):
        self.page.tasks = Mock()
        self.page.update_buttons()
        self.assertTrue(self.page.login_button.isEnabled())
        self.assertTrue(self.page.setup_box.isHidden())
        self.page.login_button.click()
        self.assertFalse(self.page.setup_box.isHidden())
        self.assertIn('第一次使用', self.page.setup_heading.text())
        self.assertTrue(self.page.import_button.isVisible())
        self.assertTrue(self.page.import_button.isDefault())
        self.assertFalse(self.page.continue_button.isVisible())
        self.page.tasks.submit.assert_not_called()

    def test_import_feedback_stays_in_dialog_and_switches_primary_action(self):
        import json
        from test_google_accounts import CLIENT
        self.page.tasks = Mock()
        self.page.update_buttons()
        self.page.login_button.click()
        source = Path(self.temp.name) / 'fixture.json'
        source.write_text('broken')
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=(str(source), '')):
            self.page.import_button.click()
            self.assertTrue(self.page.setup_status.isVisible())
            self.assertIn('不是有效的 JSON', self.page.setup_status.text())
            source.write_text(json.dumps(CLIENT))
            self.page.import_button.click()
        self.assertTrue(self.page.continue_button.isVisible())
        self.assertTrue(self.page.continue_button.isDefault())
        self.assertFalse(self.page.import_button.isVisible())
        self.assertIn('配置已加密保存', self.page.setup_status.text())
        self.page.tasks.submit.assert_not_called()

    def test_existing_client_adds_identity_without_making_a_binding(self):
        from test_google_accounts import CLIENT
        client_id = self.manager.add_client(CLIENT, 'Fixture')
        self.page.tasks = Mock(); self.page.tasks.records.return_value = []
        self.page.reload()
        self.page.login_button.click()
        self.assertFalse(self.page.client_details.isChecked())
        self.assertTrue(self.page.continue_button.isEnabled())
        self.page.continue_button.click()
        payload = self.page.tasks.submit.call_args.kwargs['payload']
        self.assertEqual(payload['client_id'],client_id)
        self.assertEqual(payload['scopes'],[])
        self.assertTrue(payload['identity_only'])
        self.assertTrue(payload['read_profile_name'])
        self.assertNotIn('expected_account_id',payload)
        self.assertEqual(self.manager.snapshot()['bindings'],{})

    def test_table_shows_display_name_status_email_and_local_rename(self):
        from test_google_accounts import CLIENT, IDENTITY, token
        client_id = self.manager.add_client(CLIENT, 'Fixture')
        account = self.manager.save_login(client_id,{**IDENTITY,'name':'例子账户'},token())
        self.page.reload()
        self.assertEqual([self.page.accounts.horizontalHeaderItem(i).text() for i in range(self.page.accounts.columnCount())],
                         ['账号名字','授权状态','登录邮箱','Google 网盘','Google 文档','Google 表格'])
        self.assertEqual(self.page.accounts.item(0,0).text(),'例子账户')
        self.assertEqual(self.page.accounts.item(0,1).text(),'已保存授权')
        self.assertEqual(self.page.accounts.item(0,2).text(),IDENTITY['email'])
        self.assertEqual([self.page.accounts.item(0,i).text() for i in (3,4,5)], ['完整读写','未授权','读写'])
        self.page.accounts.selectRow(0)
        with patch.object(QtWidgets.QInputDialog,'getText',return_value=('我的网盘',True)):
            self.page.rename_account()
        self.assertEqual(self.page.accounts.item(0,0).text(),'我的网盘')
        self.assertEqual(self.page.selected_account()['id'],account)
        self.assertEqual(self.manager.account(account)['credentials'],token())

    def test_identity_only_login_explains_that_feature_permission_is_missing(self):
        from test_google_accounts import CLIENT, IDENTITY, token
        client_id = self.manager.add_client(CLIENT,'Fixture')
        self.manager.save_login(client_id,IDENTITY,token(()))
        self.page.reload()
        status = self.page.accounts.item(0,1)
        self.assertEqual(status.text(),'已登录 · 待补权限')
        self.assertIn('重新授权',status.toolTip())

    def test_reauth_preserves_current_scopes_and_pins_selected_account(self):
        from test_google_accounts import CLIENT, IDENTITY, token
        client_id = self.manager.add_client(CLIENT, 'Fixture')
        account = self.manager.save_login(client_id,IDENTITY,token())
        self.page.tasks = Mock(); self.page.tasks.records.return_value=[]
        self.page.reload(); self.page.accounts.selectRow(0); self.page.begin_reauth()
        for box in self.page.permissions.values(): box.setChecked(False)
        self.page.login()
        payload = self.page.tasks.submit.call_args.kwargs['payload']
        self.assertEqual(payload['expected_account_id'],account)
        self.assertEqual(payload['scopes'],sorted(token()['scopes']))

    def test_cancel_client_selection_keeps_store_absent(self):
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileName', return_value=('', '')):
            self.page.import_client()
        self.assertFalse(self.manager.file.exists())

    def test_manager_offers_google_services_not_plugin_names(self):
        from model.GooglePermissions import CORE_SCOPES
        self.assertEqual(set(self.page.permissions), CORE_SCOPES)
        self.assertFalse(hasattr(self.page, 'binding_form'))
        self.assertFalse(hasattr(self.page, 'save_bindings'))

    def test_reload_imports_both_originals_and_keeps_legacy_routing(self):
        import json
        from test_google_accounts import CLIENT, token
        for name, feature in [('Drive', 'drive'), ('Sheets', 'sheets')]:
            (Path(self.temp.name)/f'Google{name}Credentials.json').write_text(json.dumps(CLIENT))
            (Path(self.temp.name)/f'Google{name}Token.json').write_text(json.dumps(token((feature,))))
        self.page.reload()
        self.assertEqual(self.page.accounts.rowCount(), 2)
        self.assertIn('原有', self.page.accounts.item(0, 0).text())
        self.assertEqual(self.manager.snapshot()['bindings'], {})

    def test_corrupt_store_error_is_inline_not_crash(self):
        self.manager.file.path.write_text('broken')
        self.page.reload()
        self.assertIn('未覆盖', self.page.status.text())

    def test_no_permission_does_not_submit_background_task(self):
        self.page.tasks = Mock()
        for box in self.page.permissions.values(): box.setChecked(False)
        self.page.login()
        self.page.tasks.submit.assert_not_called()
        self.assertIn('至少', self.page.status.text())

    def test_host_login_runs_off_gui_and_window_can_be_destroyed(self):
        import threading
        import time
        from model.BackgroundTasks import BackgroundTaskManager
        from test_google_accounts import CLIENT
        self.manager.add_client(CLIENT, 'Fixture')
        tasks = BackgroundTaskManager(logger=lambda *_args: None)
        release = threading.Event(); entered = threading.Event(); thread_ids = []
        def run(payload, context, *, publish_url):
            publish_url('https://accounts.google.com/o/oauth2/v2/auth?state=synthetic')
            thread_ids.append(threading.get_ident()); entered.set()
            release.wait(3); context.check_canceled()
            return {'account_id': 'synthetic'}
        page = GoogleAccountsPage(tasks=tasks, manager=self.manager)
        page.reload()
        next(iter(page.permissions.values())).setChecked(True)
        try:
            with patch('PYUI.google_accounts_pyui.authorize', new=run):
                page.login(); page.login()
                self.assertEqual(len(tasks.records()), 1)
                self.assertFalse(page.login_button.isEnabled())
                deadline = time.monotonic() + 5
                while not entered.is_set() and time.monotonic() < deadline:
                    self.app.processEvents(); time.sleep(.005)
                self.assertTrue(entered.is_set())
                self.assertNotEqual(thread_ids[0], threading.get_ident())
                page.deleteLater(); self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
                release.set()
                while tasks.is_busy() and time.monotonic() < deadline:
                    self.app.processEvents(); time.sleep(.005)
                self.assertFalse(tasks.is_busy())
                self.assertEqual(tasks.records()[0]['status'], 'succeeded')
        finally:
            release.set(); tasks.cancel_all()
            deadline = time.monotonic() + 5
            while tasks.is_busy() and time.monotonic() < deadline:
                self.app.processEvents(); time.sleep(.005)
            tasks.shutdown(); tasks.deleteLater(); self.app.processEvents()

    def test_native_finish_owns_page_until_finished_signal(self):
        # A succeeded result may arrive before the native worker finishes.
        self.page.handle = Mock()
        self.page.handle.isRunning.return_value = False
        self.page.update_buttons()
        self.assertFalse(self.page.login_button.isEnabled())
        old = self.page.handle
        self.page.finished()  # Not emitted by the owning handle: ignore it.
        self.assertIs(self.page.handle, old)


if __name__ == '__main__': unittest.main()
