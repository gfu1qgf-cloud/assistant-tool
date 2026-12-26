"""Plugin extraction regressions; temporary files and fake monitor only."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from qt_compat import QtCore, QtWidgets
from app_plugins.host import PluginHost
from app_plugins.builtin.sheet_monitor import SheetMonitorPlugin
from app_plugins.builtin.video_sorter import VideoSorterPlugin
from model.AppDataStorage import ApplicationStorage


class Window(QtWidgets.QWidget):
    def __init__(self, root):
        super().__init__(); self.loaded_project_dir = Path(root)/'project'; self.loaded_project_dir.mkdir()
        self.config = {'google_sheet_monitor': {'enabled': False, 'sheet_url': 'fixture-sheet', 'poll_seconds': 75},
                       'video_sorting_station_path': str(Path(root)/'videos'), 'video_match_ratio_threshold': .07}
        Path(self.config['video_sorting_station_path']).mkdir()
        self.logs = []; self.notifications = []
        self.config_patches = []
    def load_config(self): return dict(self.config)
    def appendLog(self, message, **_kwargs): self.logs.append(message)
    def saveCurrentConfig(self, **kwargs):
        updates = kwargs.get('config_updates')
        if updates is not None:
            self.config_patches.append(dict(updates))
            self.config.update(updates)
        self.plugin_host.update_runtime_config(self.config)
        return True
    def showDesktopNotification(self, *args, **kwargs): self.notifications.append((args, kwargs))


class FakeMonitor(QtCore.QThread):
    status = QtCore.pyqtSignal(str)
    detected = QtCore.pyqtSignal(dict)
    download_result = QtCore.pyqtSignal(dict)
    queue_changed = QtCore.pyqtSignal(int)
    log = QtCore.pyqtSignal(str)
    def __init__(self, settings, api_config=None, parent=None):
        super().__init__(parent); self.targets = []; self.settings = dict(settings)
    def set_project_dir(self, project, *, validated=False): self.targets.append((project, validated))
    def stop(self): self.requestInterruption()
    def run(self):
        while not self.isInterruptionRequested(): self.msleep(5)


class ExtractedPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.window = Window(self.temp.name); self.host = PluginHost(self.window); self.window.plugin_host = self.host
        self.monitor = self.host.install(SheetMonitorPlugin()); self.sorter = self.host.install(VideoSorterPlugin())
    def tearDown(self):
        self.monitor.stop(); self.sorter.stop()
        self.window.deleteLater(); self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete); self.app.processEvents()

    def test_menus_only_no_main_cards_or_automatic_sort(self):
        self.assertIn('sheet_monitor.open', self.host._commands)
        self.assertIn('video_sorter.open', self.host._commands)
        self.assertEqual(self.host._main_widgets, {})
        self.assertIsNone(self.sorter.assign_video_thread)
        self.assertEqual(self.monitor.google_sheet_monitor_settings['poll_seconds'], 75)

    def test_monitor_authorization_owned_by_plugin_and_old_core_binding_resolves(self):
        entry = self.host.google_authorizations.resolve('core.sheet_monitor')
        self.assertEqual(entry.owner, 'sheet_monitor'); self.assertEqual(entry.key, 'sheet_monitor.sheets')

    def test_disabled_plugins_do_not_start_and_preserve_settings(self):
        self.host._enabled_states.update({'sheet_monitor': False, 'video_sorter': False})
        before = dict(self.window.config)
        with patch('app_plugins.builtin.sheet_monitor.plugin.GoogleSheetMonitorThread') as worker:
            self.host.start_all(); self.host.update_runtime_config(self.window.config)
        worker.assert_not_called()
        for key, value in before.items(): self.assertEqual(self.window.config[key], value)

    def test_monitor_receives_project_change_and_clear_without_core_thread_access(self):
        self.monitor.google_sheet_monitor_settings['enabled'] = True
        with patch('app_plugins.builtin.sheet_monitor.plugin.GoogleSheetMonitorThread', FakeMonitor):
            self.monitor.start(); worker = self.monitor.google_sheet_monitor_thread
            self.host.notify_project_changed(Path(self.temp.name)/'another', validated=True)
            self.host.notify_project_changed(None)
            self.assertEqual(worker.targets[-2:], [(Path(self.temp.name)/'another', True), (None, False)])
            self.assertTrue(self.monitor.stop())
        self.assertIsNone(self.monitor.google_sheet_monitor_thread)

    def test_monitor_timeout_retains_thread_owner(self):
        worker = Mock(); worker.isRunning.return_value = True; worker.wait.return_value = False
        self.monitor.google_sheet_monitor_thread = worker
        self.assertFalse(self.monitor.stop())
        self.assertIs(self.monitor.google_sheet_monitor_thread, worker); worker.deleteLater.assert_not_called()
        self.monitor.google_sheet_monitor_thread = None

    def test_open_monitor_cancel_keeps_config_and_baseline(self):
        before = dict(self.window.config)
        with patch('app_plugins.builtin.sheet_monitor.plugin.GoogleSheetMonitorDialog.get_settings', return_value=None), \
             patch('app_plugins.builtin.sheet_monitor.plugin.reset_monitor_baseline') as reset:
            self.monitor.openGoogleSheetMonitor()
        self.assertEqual(self.window.config, before); reset.assert_not_called()

    def test_sorter_window_has_own_paths_threshold_and_keeps_job_when_hidden(self):
        dialog = self.sorter.open_dialog()
        self.assertEqual(dialog.target.text(), str(self.window.loaded_project_dir))
        self.assertEqual(dialog.threshold.value(), .07)
        worker = Mock(); worker.isRunning.return_value = True
        worker.wait.return_value = False
        self.sorter.assign_video_thread = worker
        dialog.close(); self.assertIs(self.sorter.assign_video_thread, worker)
        self.assertFalse(self.sorter.can_close()[0]); worker.requestInterruption.assert_called_once()
        self.assertFalse(self.sorter.can_close()[0]); worker.requestInterruption.assert_called_once()
        worker.wait.assert_not_called()
        self.sorter.assign_video_thread = None

    def test_failed_settings_restart_preserves_previous_monitor_settings(self):
        previous = dict(self.monitor.google_sheet_monitor_settings)
        with patch.object(self.monitor, 'stopGoogleSheetMonitor', return_value=False):
            self.assertFalse(self.monitor.apply_settings({'google_sheet_monitor': {'enabled': True}}))
        self.assertEqual(self.monitor.google_sheet_monitor_settings, previous)

    def test_sorter_storage_error_is_contained_in_window(self):
        dialog = self.sorter.open_dialog()
        candidate = Path(self.temp.name) / 'new-source'
        candidate.mkdir()
        with patch.object(self.sorter.context, 'load_config', side_effect=OSError('fixture volume unavailable')), \
             patch.object(QtWidgets.QMessageBox, 'warning') as warning:
            dialog.source.choose(str(candidate))
            self.assertIn('本次仍可使用', dialog.log.toPlainText())
            dialog.run()
        self.assertEqual(warning.call_count, 1)
        self.assertFalse(self.window.config_patches)
        self.assertTrue(dialog.run_button.isEnabled()); self.assertIsNone(self.sorter.assign_video_thread)

    def test_choose_video_directory_remembers_only_source_without_save_button(self):
        dialog = self.sorter.open_dialog()
        self.assertFalse(hasattr(dialog, 'save_button'))
        inbox = Path(self.temp.name) / '固定分拣目录'
        inbox.mkdir()
        dialog.threshold.setValue(.09)
        with patch.object(QtWidgets.QFileDialog, 'getExistingDirectory', return_value=str(inbox)):
            dialog.choose(dialog.source)
        self.assertEqual(self.window.config_patches, [{'video_sorting_station_path': str(inbox)}])
        self.assertEqual(self.window.config['video_match_ratio_threshold'], .07)
        dialog.close()
        self.assertEqual(self.sorter.open_dialog().source.text(), str(inbox))
        self.assertEqual(dialog.threshold.value(), .09)
        self.assertEqual(len(self.window.config_patches), 1)

    def test_edited_source_saves_only_after_finishing_and_invalid_path_preserves_default(self):
        dialog = self.sorter.open_dialog()
        new = Path(self.temp.name) / 'second-source'
        new.mkdir()
        dialog.source.setText(str(new))
        dialog.source.textEdited.emit(str(new))
        self.assertFalse(self.window.config_patches)
        dialog.source.editingFinished.emit()
        self.assertEqual(self.window.config_patches, [{'video_sorting_station_path': str(new)}])
        for value in (str(new/'missing'), ''):
            dialog.source.setText(value)
            dialog.source.textEdited.emit(value)
            dialog.source.editingFinished.emit()
        self.assertEqual(self.window.config['video_sorting_station_path'], str(new))
        self.assertEqual(dialog.source.text(), str(new))
        self.assertEqual(len(self.window.config_patches), 1)

    def test_default_source_and_threshold_are_in_registered_settings_page(self):
        tabs = QtWidgets.QTabWidget(self.window)
        controllers = self.host.create_settings_pages(self.window, tabs)
        page = next(controller for owner, _id, controller in controllers if owner == 'video_sorter')
        self.assertEqual(tabs.tabText(tabs.indexOf(page.widget)), '分拣视频')
        missing = str(Path(self.temp.name) / 'temporarily-unmounted')
        config = {**self.window.config, 'video_sorting_station_path': missing}
        self.host.load_settings_pages(config)
        page.validate()
        self.assertEqual(page.update_config(dict(config))['video_sorting_station_path'], missing)
        dialog = self.sorter.open_dialog()
        new = Path(self.temp.name) / 'new-default'
        new.mkdir()
        page.source.setText(str(new))
        page.threshold.setValue(4)
        page.validate()
        self.window.config = page.update_config(dict(config))
        self.assertEqual(self.window.config['video_match_ratio_threshold'], .04)
        self.assertEqual(self.sorter.open_dialog().source.text(), str(new))
        self.assertEqual(dialog.threshold.value(), .04)
        self.host.load_settings_pages(self.window.config)
        page.source.clear()
        page.validate()
        self.window.config = page.update_config(dict(self.window.config))
        self.assertEqual(self.sorter.open_dialog().source.text(), '')

    def test_sort_worker_preserves_both_original_and_existing_match_copy(self):
        from app_plugins.builtin.video_sorter.worker import VideoAssignmentThread
        from app_plugins.builtin.video_sorter import worker as module
        source = Path(self.window.config['video_sorting_station_path'])
        target = self.window.loaded_project_dir
        (source/'a.mp4').write_bytes(b'new-video')
        (target/'a.mp4').write_bytes(b'old-video'); (target/'a_match.mp4').write_bytes(b'old-match')
        matcher = Mock(); matcher.get_features.return_value = (None, object()); matcher.match.return_value = 1.0
        with patch.object(module, 'FeatureMatcher', return_value=matcher) as factory:
            factory.scan_images_recursively.return_value = [{'desc': object(), 'folder': str(target), 'name': 'picture.png'}]
            factory.get_video_frame_clean.return_value = object()
            worker = VideoAssignmentThread(target, source); worker.run()
        self.assertEqual((target/'a.mp4').read_bytes(), b'old-video')
        self.assertEqual((target/'a_match.mp4').read_bytes(), b'old-match')
        self.assertEqual((target/'a_match2.mp4').read_bytes(), b'new-video')

    def test_cancel_after_duplicate_lookup_does_not_start_a_new_move(self):
        from app_plugins.builtin.video_sorter import worker as module
        source = Path(self.window.config['video_sorting_station_path'])/'a.mp4'
        source.write_bytes(b'original')
        target = self.window.loaded_project_dir
        sorter = module.VideoAssignmentThread(target, source.parent)
        matcher = Mock()
        matcher.get_features.return_value = None, object()
        matcher.match.return_value = 1.0

        def cancel(_source, _target):
            sorter.requestInterruption()
            return None

        with (patch.object(module, 'FeatureMatcher', return_value=matcher) as factory,
              patch.object(module.VideoDuplicates, 'target_copy', side_effect=cancel),
              patch('model.AppDataStorage.shutil.move') as move):
            factory.scan_images_recursively.return_value = [{'desc': object(), 'folder': str(target), 'name': 'picture.png'}]
            factory.get_video_frame_clean.return_value = object()
            sorter.run()
        move.assert_not_called()
        self.assertEqual(source.read_bytes(), b'original')
        self.assertFalse((target/source.name).exists())

    def test_whole_directory_sorter_skips_already_sorted_and_second_download(self):
        from app_plugins.builtin.video_sorter import worker as module
        source = Path(self.window.config['video_sorting_station_path'])
        target = self.window.loaded_project_dir
        child = target/'已有的素材'
        child.mkdir()
        (child/'other-name.mov').write_bytes(b'original video')
        (source/'a.mp4').write_bytes(b'original video')
        (source/'b.mp4').write_bytes(b'new video data')
        (source/'c (2).mp4').write_bytes(b'new video data')
        matcher = Mock()
        matcher.get_features.return_value = None, object()
        matcher.match.return_value = 1.0
        lines = []
        counts = []
        with patch.object(module, 'FeatureMatcher', return_value=matcher) as factory:
            factory.scan_images_recursively.return_value = [{'desc': object(), 'folder': str(target), 'name': 'picture.png'}]
            factory.get_video_frame_clean.return_value = object()
            sorter = module.VideoAssignmentThread(target, source)
            sorter.log.connect(lines.append)
            sorter.completed.connect(lambda moved, total: counts.append((moved, total)))
            sorter.run()
        self.assertEqual(counts, [(1, 3)])
        self.assertTrue((source/'a.mp4').is_file() and (source/'c (2).mp4').is_file())
        self.assertEqual((target/'b.mp4').read_bytes(), b'new video data')
        self.assertFalse((target/'a.mp4').exists())
        self.assertIn('跳过重复 2 个', lines[-1])

        trash = Path(self.temp.name)/'模拟回收站'
        trash.mkdir()
        with (patch.object(module, 'FeatureMatcher', return_value=matcher) as factory,
              patch('app_plugins.builtin.video_sorter.duplicates._send_to_trash',
                    side_effect=lambda path: path.rename(trash/path.name))):
            factory.scan_images_recursively.return_value = [{'desc': object(), 'folder': str(target), 'name': 'picture.png'}]
            factory.get_video_frame_clean.return_value = object()
            sorter = module.VideoAssignmentThread(target, source, recycle_duplicates=True)
            sorter.log.connect(lines.append)
            sorter.completed.connect(lambda moved, total: counts.append((moved, total)))
            sorter.run()
        self.assertEqual(counts[-1], (0, 2))
        self.assertEqual((trash/'a.mp4').read_bytes(), b'original video')
        self.assertEqual((trash/'c (2).mp4').read_bytes(), b'new video data')
        self.assertEqual((child/'other-name.mov').read_bytes(), b'original video')
        self.assertEqual((target/'b.mp4').read_bytes(), b'new video data')
        self.assertIn('移入回收站 2 个', lines[-1])


if __name__ == '__main__': unittest.main()
