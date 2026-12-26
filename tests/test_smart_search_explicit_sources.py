import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from qt_compat import QtWidgets, QtTest
from model.BackgroundTasks import BackgroundTaskCanceled
from model.video_retrieval.index import VideoSearchIndex
from app_plugins.builtin.smart_search.settings import normalize_video_settings, VideoSettingsPage
from app_plugins.builtin.smart_search.video_ui import VideoSearchPanel
from app_plugins.builtin.smart_search.video_jobs import run_video_index_job
from app_plugins.builtin.smart_search.plugin import SmartSearchPlugin
from app_plugins.builtin.smart_image_search.plugin import SmartImageSearchPlugin
from app_plugins.builtin.smart_image_search.settings import normalize_settings as image_settings
from app_plugins.builtin.smart_music_search.settings import normalize_settings as music_settings
from app_plugins.builtin.smart_music_search.plugin import SmartMusicSearchPlugin
from app_plugins.builtin.smart_music_search.index import MusicIndex, discover_music
from app_plugins.builtin.smart_music_search.ui import SmartMusicSearchDialog
import test_smart_search as video_cases
import test_smart_music_search as music_cases

JOBS = 'app_plugins.builtin.smart_search.video_jobs.'


class ExplicitSourcesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def test_old_inventory_flag_is_removed_and_settings_keep_only_explicit_roots(self):
        for raw in ({}, {'include_inventory': True}, {'include_inventory': False}):
            value = normalize_video_settings(raw)
            self.assertNotIn('include_inventory', value)
            self.assertEqual(value['library_roots'], [])
        self.assertEqual(normalize_video_settings({'include_inventory': True,
            'library_roots': ['D:/chosen']})['library_roots'], ['D:/chosen'])
        page = VideoSettingsPage()
        try:
            page.load_config({'smart_video_search': {'include_inventory': True,
                'library_roots': ['D:/chosen']}})
            self.assertEqual(page.values()['library_roots'], ['D:/chosen'])
            self.assertNotIn('include_inventory', page.values())
            self.assertFalse(any('库存' in box.text() for box in page.widget.findChildren(QtWidgets.QCheckBox)))
        finally:
            page.widget.deleteLater()

    def test_video_panel_never_reads_inventory_or_adds_its_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stale = root / 'MaterialLibrary' / '共享-6efa8613'
            store = Mock()
            store.load.return_value = {'materials': [{'path': str(stale)}],
                'people': [{'path': str(root / 'people')} ]}
            context = Mock()
            panel = VideoSearchPanel({'include_inventory': True, 'library_roots': [directory]},
                context, index=VideoSearchIndex(root / 'index'), encoder=video_cases.Encoder(), store=store)
            try:
                self.assertEqual(panel._roots(), [directory])
                panel.update_index()
                payload = context.submit_background_task.call_args.kwargs['payload']
                self.assertEqual(payload['roots'], [directory])
                store.load.assert_not_called()
                self.assertFalse(stale.exists())
            finally:
                panel.worker = None
                panel.shutdown()
                panel.deleteLater()

    def test_empty_video_selection_submits_nothing_and_does_not_prompt_for_models(self):
        with tempfile.TemporaryDirectory() as directory:
            context, store = Mock(), Mock()
            panel = VideoSearchPanel({'include_inventory': True}, context,
                index=VideoSearchIndex(directory), encoder=video_cases.Encoder(), store=store)
            try:
                with patch.object(panel, '_confirm_model') as confirm:
                    panel.update_index()
                confirm.assert_not_called()
                context.submit_background_task.assert_not_called()
                store.load.assert_not_called()
                self.assertIn('添加要扫描的文件夹', panel.status.text())
            finally:
                panel.shutdown()
                panel.deleteLater()

    def test_legacy_queued_job_ignores_auto_appended_inventory_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            library = root / 'chosen'; library.mkdir()
            source = library / 'chosen.mp4'; source.write_bytes(b'synthetic video')
            stale = root / 'MaterialLibrary' / '共享-6efa8613'
            payload = {'roots': [str(stale), str(library)], 'index_root': str(root / 'index'),
                'settings': {'include_inventory': True, 'library_roots': [str(library)], 'detect_scenes': False}}
            context = Mock(); context.is_canceled.return_value = False
            with patch(JOBS + 'ChineseImageEncoder', return_value=video_cases.Encoder()), \
                 patch(JOBS + 'resolve_tools', return_value=('f', 'p')), \
                 patch('model.video_retrieval.index.video_duration', return_value=6), \
                 patch('model.video_retrieval.index.extract_frame', side_effect=video_cases.synthetic_frame):
                result = run_video_index_job(payload, context)
            self.assertEqual(result['updated'], 1)
            index = VideoSearchIndex(root / 'index')
            rows = index.search([0, 0, 1], video_cases.Encoder.model_id)
            self.assertEqual([Path(row['path']) for row in rows], [source])
            self.assertFalse(stale.exists())

    def test_empty_or_invalid_explicit_roots_leave_previous_index_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            index = VideoSearchIndex(root / 'index')
            source = root / 'old.mp4'; source.write_bytes(b'synthetic')
            with patch('model.video_retrieval.index.video_duration', return_value=6), \
                 patch('model.video_retrieval.index.extract_frame', side_effect=video_cases.synthetic_frame):
                index.sync([str(source)], video_cases.Encoder(), normalize_video_settings({'detect_scenes': False}), 'f', 'p')
            counts = index.count()
            context = Mock(); context.is_canceled.return_value = False
            for roots, error_type in (([], ValueError), ([str(root / 'missing')], FileNotFoundError)):
                payload = {'roots': [str(source.parent)], 'index_root': str(index.root),
                    'settings': {'include_inventory': True, 'library_roots': roots}}
                with patch(JOBS + 'ChineseImageEncoder') as encoder, \
                     patch(JOBS + 'VideoSearchIndex') as constructor:
                    with self.assertRaises(error_type):
                        run_video_index_job(payload, context)
                encoder.assert_not_called()
                constructor.assert_not_called()
                self.assertEqual(index.count(), counts)
            self.assertTrue(source.is_file())

    def test_canceled_video_discovery_does_not_load_models(self):
        with tempfile.TemporaryDirectory() as directory:
            context = Mock(); context.is_canceled.return_value = True
            with patch(JOBS + 'ChineseImageEncoder') as encoder:
                with self.assertRaises(BackgroundTaskCanceled):
                    run_video_index_job({'settings': {'library_roots': [directory]},
                        'roots': [], 'index_root': str(Path(directory) / 'index')}, context)
            encoder.assert_not_called()

    def make_image_panel(self):
        panel = QtWidgets.QWidget()
        panel.settingsChanged = Mock()
        panel.update_index = Mock()
        panel.update_settings = Mock()
        panel.is_busy = Mock(return_value=False)
        panel.index = Mock(); panel.index.count.return_value = 1
        panel.encoder = Mock(); panel.encoder.model_is_cached.return_value = True
        return panel

    def test_opening_unified_search_twice_never_schedules_image_indexing(self):
        panel = self.make_image_panel()
        plugin = SmartSearchPlugin(); plugin.context = Mock(parent_widget=None)
        with patch('app_plugins.builtin.smart_image_search.ui.SmartImageSearchDialog', return_value=panel):
            dialog = plugin.open_dialog()
            plugin.open_dialog()
            QtTest.QTest.qWait(30)
        panel.update_index.assert_not_called()
        dialog.hide(); dialog.deleteLater()

    def test_opening_standalone_image_search_never_schedules_indexing(self):
        panel = self.make_image_panel()
        plugin = SmartImageSearchPlugin(); plugin.context = Mock(parent_widget=None)
        with patch('app_plugins.builtin.smart_image_search.ui.SmartImageSearchDialog', return_value=panel):
            plugin.open_dialog(); plugin.open_dialog()
            QtTest.QTest.qWait(30)
        panel.update_index.assert_not_called()
        panel.hide(); panel.deleteLater()

    def test_unconfigured_music_and_images_have_no_invented_library(self):
        self.assertEqual(image_settings()['library_roots'], [])
        self.assertEqual(music_settings()['library_root'], '')
        self.assertEqual(music_settings({'library_root': ''})['library_root'], '')
        self.assertEqual(music_settings({'library_root': 'D:/chosen'})['library_root'], 'D:/chosen')
        for root in ('', '   ', None):
            with self.assertRaisesRegex(ValueError, '尚未选择'):
                discover_music(root)

    def test_music_does_not_inherit_another_plugins_ffmpeg_settings(self):
        value = SmartMusicSearchPlugin._settings_from_config({'shana_ffmpeg_path': 'Z:/not-selected.exe'})
        self.assertEqual(value['ffmpeg_path'], '')
        value = SmartMusicSearchPlugin._settings_from_config({'shana_ffmpeg_path': 'Z:/not-selected.exe',
            'smart_music_search': {'ffmpeg_path': 'Y:/chosen.exe'}})
        self.assertEqual(value['ffmpeg_path'], 'Y:/chosen.exe')

    def test_empty_music_root_never_scans_cwd_or_starts_search_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            panel = SmartMusicSearchDialog({}, index=MusicIndex(directory), encoder=music_cases._FakeEncoder())
            try:
                with patch.object(panel, '_start') as start, \
                     patch('app_plugins.builtin.smart_music_search.ui.resolve_tools') as tools, \
                     patch.object(QtWidgets.QMessageBox, 'warning'), \
                     patch.object(QtWidgets.QMessageBox, 'information'):
                    panel.update_index(); panel.search(); panel.search_reference()
                start.assert_not_called()
                tools.assert_not_called()
            finally:
                panel.close(); panel.deleteLater()
