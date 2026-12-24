"""No real Google requests: explicit write opt-in, scoped cache, source-order copy."""
import copy,json,tempfile
import threading
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch,Mock
from qt_compat import QtCore,QtWidgets
from model import DailyQuantityStats as stats
from model.DailyQuantityCopy import auto_write_enabled,make_copy_tables
from app_plugins.builtin.task_delivery_daily_quantity import DailyQuantityThread,DailyQuantityDialog
from app_plugins.builtin.task_delivery_quantity_copy import DailyQuantityCopyPanel
from tests.test_daily_quantity_progress import fake_sheet


class CopyModelTests(TestCase):
    def test_default_and_legacy_values_do_not_enable_writes(self):
        for config in ({},{'daily_quantity_auto_write':'true'},{'daily_quantity_auto_write':1},
                       {'daily_quantity_auto_write':False}):self.assertFalse(auto_write_enabled(config))
        self.assertTrue(auto_write_enabled({'daily_quantity_auto_write':True}))

    def test_thread_entry_always_passes_explicit_write_policy(self):
        for link in ('', 'synthetic'):
            for enabled in (None, False, True):
                config={'daily_quantity_sheet_url': link, 'daily_quantity_auto_write': enabled,
                        'task_submission_creator': '本人'}
                with patch('app_plugins.builtin.task_delivery_daily_quantity.reconcile_daily_quantity',return_value={}) as run:
                    DailyQuantityThread(config,'synthetic',only_dates=['2026-09-26']).run()
                    self.assertIs(run.call_args.kwargs['write_cloud'], bool(link) and enabled is True)

    def test_missing_link_is_only_rejected_for_explicit_sheet_access(self):
        from model.DailyQuantitySelection import prepare_selection, commit_selection
        with tempfile.TemporaryDirectory() as root, patch.object(stats, 'load_sheets_service') as client:
            self.assertNotEqual(stats._scope_key({}, root),
                                stats._scope_key({'daily_quantity_sheet_url': 'synthetic-id'}, root))
            for operation in (
                lambda: stats.reconcile_daily_quantity({}, root, write_cloud=True),
                lambda: stats.reconcile_daily_quantity({}, root, write_cloud=False, read_cloud_template=True),
                lambda: prepare_selection({}, root, []),
                lambda: commit_selection({}, root, {}),
            ):
                with self.assertRaisesRegex(ValueError, '本地统计、复制不需要链接'):
                    operation()
            client.assert_not_called()

    def test_read_only_refresh_persists_cache_without_claiming_cloud_ownership(self):
        api,grid=fake_sheet();grid[4][6]=999
        config={'daily_quantity_sheet_url':'synthetic','task_submission_creator':'本人'}
        groups={('统计','2026-09-26','02','甲','本人'):[{'identity':'one'},{'identity':'two'}]}
        with tempfile.TemporaryDirectory() as root,patch.object(stats,'collect_assignments',return_value=(groups,[])):
            path=Path(root)/'state.json'
            result=stats.reconcile_daily_quantity(config,root,service=api,records=[],state_path=path,
                only_dates=['2026-09-26'],manual_refresh=True,write_cloud=False,read_cloud_template=True)
            api.spreadsheets().values().batchUpdate.assert_not_called();self.assertEqual(grid[4][6],999)
            self.assertEqual(result['write_mode'],'local');self.assertEqual(result['updated'],[])
            self.assertEqual(result['preview_days']['2026-09-26']['tables'][0]['rows'][0]['values'],[0,2,0])
            stored=json.loads(path.read_text('utf-8'))[stats._scope_key(config,root)]
            self.assertNotIn('cells',stored);self.assertNotIn('last_manual_refresh',stored)
            with patch.object(stats,'collect_assignments',side_effect=AssertionError('cache re-counted')):
                cached=stats.cached_daily_quantity_preview(config,root,'2026-09-26',path)
            self.assertFalse(cached['cache_miss']);self.assertEqual(cached['preview_days'],result['preview_days'])
            self.assertTrue(stats.cached_daily_quantity_preview(dict(config,task_submission_creator='别人'),root,'2026-09-26',path)['cache_miss'])
            self.assertTrue(stats.cached_daily_quantity_preview(dict(config,daily_quantity_sheet_url='other'),root,'2026-09-26',path)['cache_miss'])
            self.assertTrue(stats.cached_daily_quantity_preview(config,Path(root)/'other-project','2026-09-26',path)['cache_miss'])

    def test_automatic_write_off_reuses_local_template_and_never_acquires_google(self):
        from google.auth.exceptions import RefreshError
        api, grid = fake_sheet()
        grid[4][6] = 999
        old_day, day = '2026-09-26', '2026-11-14'
        config = {'daily_quantity_sheet_url': 'synthetic', 'task_submission_creator': '本人',
                  'daily_quantity_auto_write': False}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'state.json'
            with patch.object(stats, 'collect_assignments', return_value=({}, [])):
                stats.reconcile_daily_quantity(config, root, service=api, records=[], state_path=path,
                    only_dates=[old_day], write_cloud=False, read_cloud_template=True)
            stored = json.loads(path.read_text('utf-8'))
            scope = stored[stats._scope_key(config, root)]
            scope['external_videos'] = [{
                'id': 'a', 'drive_file_id': 'a', 'file_name': 'a.mp4', 'included': True,
                'batch_date': day, 'batch_slot': '02', 'sheet': '统计', 'category': '甲',
            }]
            scope['last_manual_refresh'] = {'latest_date': old_day, 'updated_at': f'{old_day}T18:00:00+02:00'}
            scope['cells'] = {}
            old_template = copy.deepcopy(scope['local_previews']['本人'][old_day])
            path.write_text(json.dumps(stored), encoding='utf-8')
            with patch.object(stats, 'load_sheets_service', side_effect=RefreshError('deleted_client')) as sheets, \
                    patch('model.GoogleDriveHelper.load_drive_service', side_effect=AssertionError('no Drive')) as drive, \
                    patch.object(stats, 'read_review_history', return_value={'items': {}}):
                result = stats.reconcile_daily_quantity(config, root, records=[], state_path=path,
                    only_dates=[day], verify_content=True, manual_refresh=True, write_cloud=False)
            sheets.assert_not_called()
            drive.assert_not_called()
            self.assertTrue(result['offline'])
            self.assertEqual(result['counted'], 1)
            self.assertEqual(result['preview_days'][day]['tables'][0]['rows'][0]['values'], [0, 1, 0])
            self.assertEqual(result['preview_days'][day]['tables'][0]['template_day'], old_day)
            self.assertEqual(result['preview_days'][day]['tables'][0]['day'], day)
            cached = stats.cached_daily_quantity_preview(config, root, day, path)
            self.assertEqual(cached['preview_days'], result['preview_days'])
            refreshed = json.loads(path.read_text('utf-8'))[stats._scope_key(config, root)]
            self.assertEqual(refreshed['last_manual_refresh'], scope['last_manual_refresh'])
            self.assertEqual(refreshed['local_previews']['本人'][old_day], old_template)
            self.assertEqual(grid[4][6], 999)
            api.spreadsheets().values().batchUpdate.assert_not_called()

    def test_creator_rows_and_periods_follow_template_not_count_sort(self):
        labels={'统计':[['','','','2026-09-26'],['组','名字','类别','18点','12点','24点'],
                         ['组','本人','乙'],['组','本人','甲'],['组','别人','丙']]}
        counts=[{'date':'2026-09-26','sheet':'统计','category':'甲','01':1,'02':2,'03':3},
                {'date':'2026-09-26','sheet':'统计','category':'乙','01':4,'02':5,'03':6}]
        tables,warnings=make_copy_tables('2026-09-26','本人',counts,labels,labels,
            owner_rows=stats._creator_category_rows,periods=stats._period_columns,normalize=stats._key)
        self.assertFalse(warnings);self.assertEqual(tables[0]['slots'],['02','01','03'])
        self.assertEqual([r['labels'][2] for r in tables[0]['rows']],['乙','甲'])
        self.assertEqual(tables[0]['rows'][0]['values'],[5,4,6]);self.assertEqual(tables[0]['source_columns'],[4,5,6])

    def test_removed_date_is_still_counted_in_local_mode_and_uses_template_order(self):
        api,_=fake_sheet();config={'daily_quantity_sheet_url':'synthetic','task_submission_creator':'本人'}
        groups={('统计','2026-09-25','02','甲','本人'):[{'identity':'one'}]}
        with tempfile.TemporaryDirectory() as root,patch.object(stats,'collect_assignments',return_value=(groups,[])):
            result=stats.reconcile_daily_quantity(config,root,service=api,records=[],state_path=Path(root)/'state.json',
                only_dates=['2026-09-25'],write_cloud=False,read_cloud_template=True)
            self.assertEqual(result['counted'],1)
            self.assertEqual(result['preview_days']['2026-09-25']['tables'][0]['template_day'],'2026-09-26')
            api.spreadsheets().values().batchUpdate.assert_not_called()

    def test_cache_only_thread_does_not_call_counter(self):
        with patch('model.DailyQuantityStats.cached_daily_quantity_preview',return_value={'write_mode':'cache'}) as cached,patch(
                'app_plugins.builtin.task_delivery_daily_quantity.reconcile_daily_quantity') as counter:
            DailyQuantityThread({},'synthetic',only_dates=['2026-09-26'],cache_only=True).run()
            cached.assert_called_once();counter.assert_not_called()

    def test_invalid_cache_is_not_presented_or_silently_deleted(self):
        config={'daily_quantity_sheet_url':'synthetic','task_submission_creator':'本人'}
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'state.json'
            path.write_text(json.dumps({stats._scope_key(config,root):{'local_previews':{'本人':{'2026-09-26':{'tables':'broken'}}}}}),encoding='utf-8')
            before=path.read_bytes()
            with self.assertRaisesRegex(ValueError,'缓存格式无效'):stats.cached_daily_quantity_preview(config,root,'2026-09-26',path)
            self.assertEqual(path.read_bytes(),before)

    def test_turning_on_after_local_preview_still_performs_real_numeric_write(self):
        api,grid=fake_sheet();config={'daily_quantity_sheet_url':'synthetic',
                                      'default_task_creator':'本人','task_submission_creator':'任务表别名'}
        groups={('统计','2026-09-26','02','甲','本人'):[{'identity':'one'}]}
        with tempfile.TemporaryDirectory() as root,patch.object(stats,'collect_assignments',return_value=(groups,[])):
            path=Path(root)/'state.json'
            stats.reconcile_daily_quantity(config,root,service=api,records=[],state_path=path,
                only_dates=['2026-09-26'],write_cloud=False,read_cloud_template=True)
            result=stats.reconcile_daily_quantity(config,root,service=api,records=[],state_path=path,
                only_dates=['2026-09-26'],write_cloud=True)
            api.spreadsheets().values().batchUpdate.assert_called_once()
            self.assertEqual(grid[4][6],1);self.assertEqual(len(result['updated']),1)

    def test_local_refresh_does_not_touch_even_an_injected_sheet_client(self):
        config = {'daily_quantity_sheet_url': 'synthetic', 'task_submission_creator': '本人'}
        api = Mock()
        with tempfile.TemporaryDirectory() as root:
            result = stats.reconcile_daily_quantity(config, root, service=api, records=[],
                state_path=Path(root) / "state.json", only_dates=['2026-09-26'], write_cloud=False)
        self.assertTrue(result["offline"])
        self.assertEqual(api.mock_calls, [])

    def test_local_snapshot_does_not_wait_for_cloud_transaction_lock(self):
        config = {'daily_quantity_sheet_url': 'synthetic'}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            scope = stats._scope_key(config, root)
            path.write_text(json.dumps({scope: {"external_videos": [
                {"id": "a", "batch_date": "2026-09-26"}, {"id": "b", "batch_date": "2026-09-27"}]}}))
            result = []
            with stats._LOCK, patch.object(stats, "_review_index", return_value={}):
                def read():
                    result.append(stats.daily_quantity_panel_snapshot(config, root, "2026-09-26",
                                  {"videos", "progress", "sources"}, path))
                worker = threading.Thread(target=read)
                worker.start()
                worker.join(1)
                finished_without_transaction = not worker.is_alive()
            worker.join(2)
            self.assertTrue(finished_without_transaction)
            self.assertEqual([video["id"] for video in result[0]["videos"]], ["a"])

    def test_local_organizing_does_not_prompt_google_review_check(self):
        from types import SimpleNamespace
        from app_plugins.builtin.task_delivery_controller import TaskDeliveryController
        owner = SimpleNamespace(window=None, plugin=Mock(), request_review_status_check=Mock(),
                                context=SimpleNamespace(load_config=lambda: {"daily_quantity_sheet_url": "fake"}),
                                record_task_result_history=Mock(return_value=(0, 0)),
                                _show_review_draft_result=Mock())
        with patch("app_plugins.builtin.task_delivery_controller.load_task_result_config", return_value={}), \
                patch.object(QtWidgets.QMessageBox, "information"):
            TaskDeliveryController.on_task_result_completed(owner, {"uploaded_file_count": 0})
            owner.request_review_status_check.assert_not_called()
            owner.plugin.refresh_daily_quantity.assert_not_called()
            TaskDeliveryController.on_task_result_completed(owner, {"uploaded_file_count": 1})
            owner.request_review_status_check.assert_called_once()
            owner.plugin.refresh_daily_quantity.assert_called_once()


class CopyGridTests(TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    def setUp(self):
        self.panel=DailyQuantityCopyPanel();self.addCleanup(self.panel.deleteLater)
        self.data={'date':'2026-09-26','cached_at':'2026-09-26T12:00:00+02:00','warnings':[],
            'tables':[{'sheet':'统计','day':'2026-09-26','template_day':'2026-09-26','slots':['02','01','03'],
                'source_columns':[4,5,6],'headers':['18点','12点','24点'],'rows':[
                    {'source_row':8,'labels':['组','本人','乙'],'values':[5,4,6],'copyable':True},
                    {'source_row':9,'labels':['','','甲'],'values':[2,1,3],'copyable':True}]}]}
        self.panel.show_result({'preview_days':{'2026-09-26':self.data}});self.panel.set_day('2026-09-26')

    def test_save_and_refresh_works_offline_with_no_template_and_clears_old_oauth_error(self):
        self._check_refresh_without_template({
            'daily_quantity_sheet_url': 'synthetic', 'task_submission_creator': '本人',
            'daily_quantity_auto_write': False,
        })

    def test_blank_link_still_loads_saved_videos_and_refreshes_local_numbers(self):
        self._check_refresh_without_template({
            'daily_quantity_auto_write': True,
        })

    def test_configured_sheet_without_creator_uses_local_refresh_and_explicit_write_is_rejected(self):
        config = {'daily_quantity_sheet_url': 'synthetic-id', 'daily_quantity_auto_write': True}
        with patch('app_plugins.builtin.task_delivery_daily_quantity.reconcile_daily_quantity', return_value={}) as run:
            DailyQuantityThread(config, 'synthetic', only_dates=['2026-09-26']).run()
            self.assertIs(run.call_args.kwargs['write_cloud'], False)
        with tempfile.TemporaryDirectory() as root, patch.object(stats, 'load_sheets_service') as client:
            with self.assertRaisesRegex(ValueError, '通用资料 → 默认任务制作人'):
                stats.reconcile_daily_quantity(config, root, write_cloud=True)
            client.assert_not_called()

    def _check_refresh_without_template(self, config):
        from types import SimpleNamespace
        from qt_compat import QtTest
        from google.auth.exceptions import RefreshError
        from app_plugins.builtin.task_delivery import TaskDeliveryPlugin

        day = '2026-11-14'
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'state.json'
            stats._save_state(path, {stats._scope_key(config, root): {'external_videos': [{
                'id': 'a', 'drive_file_id': 'a', 'file_name': 'a.mp4', 'included': True,
                'batch_date': day, 'batch_slot': '02', 'sheet': '统计', 'category': '甲',
            }]}})
            parent = QtWidgets.QWidget()
            parent.task_path_edit = QtWidgets.QLineEdit(root, parent)
            plugin = TaskDeliveryPlugin()
            notify = Mock()
            plugin.context = SimpleNamespace(parent_widget=parent, load_config=lambda: config,
                                             log=lambda *_: None, notify=notify)
            dialog = plugin.daily_quantity_dialog = DailyQuantityDialog(parent)
            dialog.folder_day.setDate(QtCore.QDate.fromString(day, 'yyyy-MM-dd'))
            dialog.refresh_requested.connect(lambda: plugin.refresh_daily_quantity(manual=True))
            try:
                dialog.show_error('RefreshError: deleted_client')
                with patch.object(stats, 'STATE_FILE', path), \
                        patch.object(stats, 'read_review_history', return_value={'items': {}}), \
                        patch.object(stats, 'all_video_upload_records', return_value=[]), \
                        patch.object(stats, 'load_sheets_service', side_effect=RefreshError('deleted_client')) as sheets, \
                        patch('model.GoogleDriveHelper.load_drive_service', side_effect=AssertionError('no Drive')) as drive:
                    self.assertTrue(plugin._request_daily_quantity_view({'videos', 'all_overview'}, day))
                    for _ in range(250):
                        if plugin.daily_quantity_view_thread is None:
                            break
                        QtTest.QTest.qWait(10)
                    self.assertIsNone(plugin.daily_quantity_view_thread)
                    dialog.refresh_button.click()
                    for _ in range(250):
                        if plugin.daily_quantity_thread is None and plugin.daily_quantity_inspection_thread is None:
                            break
                        QtTest.QTest.qWait(10)
                self.assertIsNone(plugin.daily_quantity_thread)
                self.assertIsNone(plugin.daily_quantity_inspection_thread)
                self.assertFalse(dialog.auto_write.isChecked())
                sheets.assert_not_called()
                drive.assert_not_called()
                notify.assert_not_called()
                self.assertEqual(dialog.metric_values['total'].text(), '1')
                self.assertIn('没有已保存的表格模板', dialog.copy_panel.note.text())
                self.assertNotIn('错误', dialog.tabs.tabText(dialog.settings_tab_index))
                self.assertNotIn('deleted_client', dialog.details.toPlainText())
                self.assertEqual(stats.cached_daily_quantity_preview(config, root, day, path)['preview_days'][day]['counted'], 1)
            finally:
                dialog.close()
                parent.deleteLater()

    def test_copy_numbers_has_no_header_and_preserves_zero_and_source_order(self):
        with patch('app_plugins.builtin.task_delivery_quantity_copy.set_internal_clipboard_text') as clip:
            self.assertTrue(self.panel.table.copy_selection(numbers=True))
            clip.assert_called_once_with('5\t4\t6\n2\t1\t3')
        self.assertEqual(self.panel.table.editTriggers(),QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)

    def test_selected_rectangle_and_unsafe_noncontinuous_source_rows(self):
        self.panel.table.setRangeSelected(QtWidgets.QTableWidgetSelectionRange(0,3,1,4),True)
        with patch('app_plugins.builtin.task_delivery_quantity_copy.set_internal_clipboard_text') as clip:
            self.assertTrue(self.panel.table.copy_selection());clip.assert_called_once_with('5\t4\n2\t1')
        self.panel.table.item(1,3).setData(QtCore.Qt.ItemDataRole.UserRole,11)
        with patch('app_plugins.builtin.task_delivery_quantity_copy.set_internal_clipboard_text') as clip:
            self.assertFalse(self.panel.table.copy_selection(numbers=True));clip.assert_not_called()

    def test_date_switch_never_shows_previous_days_cells_and_reads_memory_cache(self):
        self.panel.set_day('2026-09-25');self.assertEqual(self.panel.table.rowCount(),0)
        self.panel.show_result({'preview_days':{'2026-09-26':self.data}})
        self.assertEqual(self.panel.table.rowCount(),0)
        self.panel.set_day('2026-09-26');self.assertEqual(self.panel.table.rowCount(),2)
        self.panel.clear_scope();self.assertEqual(self.panel.table.rowCount(),0)

    def test_nonadjacent_cloud_columns_cannot_overwrite_formula_columns(self):
        self.panel.table.item(0,4).setData(QtCore.Qt.ItemDataRole.UserRole+2,7)
        with patch('app_plugins.builtin.task_delivery_quantity_copy.set_internal_clipboard_text') as clip:
            self.assertFalse(self.panel.table.copy_selection(numbers=True));clip.assert_not_called()
        self.assertIn('合计公式',self.panel.note.text())

    def test_label_copy_does_not_create_an_executable_spreadsheet_formula(self):
        self.panel.table.item(0,2).setText('=IMPORTDATA("https://example.invalid")')
        self.panel.table.setRangeSelected(QtWidgets.QTableWidgetSelectionRange(0,2,0,2),True)
        with patch('app_plugins.builtin.task_delivery_quantity_copy.set_internal_clipboard_text') as clip:
            self.assertTrue(self.panel.table.copy_selection())
            self.assertIn("'=IMPORTDATA",clip.call_args.args[0])

    def test_dialog_default_write_off_and_date_change_requests_cache_only(self):
        dialog=DailyQuantityDialog();self.addCleanup(dialog.deleteLater)
        self.assertFalse(dialog.auto_write.isChecked())
        requested=[];dialog.copy_date_requested.connect(requested.append)
        dialog.folder_day.setDate(QtCore.QDate(2026,9,26));self.assertEqual(requested,['2026-09-26'])
