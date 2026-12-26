import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from qt_compat import QtTest, QtWidgets
from app_plugins.builtin.batch_text_video import cloud_subtitle_sync as sync
from app_plugins.builtin.batch_text_video import cloud_subtitles as native


def pages(path):
    url = urlsplit(path)
    if url.path == '/api/v1/items/S-9999999':
        return {'item': {'id': 'S-9999999', 'kind': 'overlay', 'title': '测试滚动组合',
                         'style': {'layers': [{'type': 'scroll', 'fontsize': 60}]}}}
    category = parse_qs(url.query)['category'][0]
    if category == '字幕':
        rows = [{'id': 'S-1046', 'category': category, 'kind': 'subtitle'}]
    else:
        rows = [{'id': 'S-9999999', 'category': category, 'kind': 'overlay'}]
    return dict(items=rows, offset=0, total=len(rows), limit=150, catalog_version='v1')


class NativeSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        from model.AppDataStorage import data_file
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        redirect = patch.object(sync, '_cache_file', return_value=data_file(Path(folder.name)/'styles.json'))
        redirect.start()
        self.addCleanup(redirect.stop)
        native.catalog.cache_clear()
        self.addCleanup(native.catalog.cache_clear)

    def test_adds_data_only_and_keeps_existing_native_template(self):
        original = native.catalog()['S-1046']
        with patch.object(sync, '_get', side_effect=pages) as fetch:
            self.assertEqual(sync.refresh(force=True), 1)
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(sync.refresh(), 0)
            self.assertEqual(fetch.call_count, 3)
        catalog = native.catalog()
        self.assertEqual(catalog['S-1046'], original)
        self.assertEqual(catalog['S-9999999']['category'], '覆层')
        self.assertTrue(catalog['S-9999999']['follow'])

    def test_invalid_detail_keeps_live_catalog_and_cache(self):
        def invalid(path):
            response = pages(path)
            if 'item' in response:
                response['item']['id'] = 'S-9'
            return response

        before = sync.additions()
        with patch.object(sync, '_get', side_effect=invalid), self.assertRaises(ValueError):
            sync.refresh(force=True)
        self.assertEqual(sync.additions(), before)

    def test_gallery_opens_and_recovers_when_network_is_unavailable(self):
        from app_plugins.builtin.batch_text_video.cloud_subtitle_gallery import CloudSubtitleGallery
        with patch.object(sync, '_get', side_effect=OSError('network unavailable')) as fetch:
            gallery = CloudSubtitleGallery('S-1046')
            self.addCleanup(gallery.deleteLater)
            for _ in range(100):
                QtTest.QTest.qWait(10)
                if gallery.refresh_button.toolTip():
                    break
            fetch.assert_called_once()
        self.assertEqual(gallery.refresh_button.toolTip(), 'network unavailable')
        self.assertEqual(gallery.current_code(), 'S-1046')
        self.assertEqual(gallery.list.count(), 951)
        self.assertTrue(gallery.refresh_button.isEnabled())
