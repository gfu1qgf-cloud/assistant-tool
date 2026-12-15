from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from qt_compat import QtCore, QtWidgets
from app_plugins.builtin.batch_text_video import cloud_subtitles as cloud
from app_plugins.builtin.batch_text_video.captions import new_caption
from app_plugins.builtin.batch_text_video.layers import normalize_layers


class SubtitleCloudTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.client = cloud.Client(Path(sys.executable), self.root, self.root)

    @staticmethod
    def page(category, offset):
        total = 2 if category == '字幕' else 3
        prefix = 'S' if category == '字幕' else 'O'
        return dict(catalog_version='v1', limit=1, offset=offset, total=total,
            items=[dict(id=f'{prefix}-{offset+10}', category=category, title=f'测试{offset}')])

    def test_all_catalog_pages_and_atomic_failure(self):
        with patch.object(cloud, '_get_page', self.page):
            items = cloud.refresh_catalog(self.client)
        self.assertEqual([item['id'] for item in items], ['S-10', 'S-11', 'O-10', 'O-11', 'O-12'])
        self.assertEqual(cloud.cached_catalog(self.client), items)
        before = self.client.catalog_path.read_bytes()

        def change(category, offset):
            result = self.page(category, offset)
            if offset:
                result['catalog_version'] = 'v2'
            return result

        with patch.object(cloud, '_get_page', change), self.assertRaises(ValueError):
            cloud.refresh_catalog(self.client)
        self.assertEqual(self.client.catalog_path.read_bytes(), before)

    def test_duplicate_codes_and_misplaced_categories_are_rejected(self):
        item = self.page('覆层', 0)['items'][0]
        with self.assertRaises(ValueError):
            cloud._rows([item, item])
        with self.assertRaises(ValueError):
            cloud._rows([{**item, 'category': '字幕'}])

    def test_legacy_caption_switching_and_word_time_export(self):
        from app_plugins.builtin.batch_text_video.caption_styles import apply_style
        original = new_caption()
        del original[cloud.STYLE]
        normal = normalize_layers([original])[0]
        self.assertEqual(normal[cloud.STYLE], '')
        normal[cloud.STYLE] = 'o-454'
        normal = normalize_layers([normal])[0]
        self.assertEqual(normal[cloud.STYLE], 'O-454')
        self.assertEqual(apply_style(normal, 'appear')[cloud.STYLE], '')
        path = self.root / 'timing.srt'
        cloud.write_words(path, [dict(text='Ánh', start=0.099, end=0.4),
                                 dict(text='sáng', start=0.099, end=0.4),
                                 dict(text='hy vọng', start=62.005, end=62.6)])
        self.assertEqual(path.read_text(encoding='utf8'),
            '1\n00:00:00,099 --> 00:00:00,400\nÁnh sáng\n\n2\n00:01:02,005 --> 00:01:02,600\nhy vọng\n')

    def test_catalog_dialog_filter_and_selection(self):
        from app_plugins.builtin.batch_text_video.cloud_subtitle_gallery import CloudSubtitleGallery
        with patch.object(cloud, '_get_page', self.page):
            cloud.refresh_catalog(self.client)
        with patch.object(QtCore.QTimer, 'singleShot'):
            dialog = CloudSubtitleGallery(self.client, 'O-12')
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.list.count(), 5)
        self.assertEqual(dialog.current_code(), 'O-12')
        dialog.category.setCurrentText('覆层')
        self.assertEqual(dialog.list.count(), 3)
        dialog.search.setText('O-11')
        dialog.accept()
        self.assertEqual(dialog.selected, 'O-11')

    def test_renderer_environment_keeps_local_resources_and_drops_inherited_tokens(self):
        with patch.dict(os.environ, {'VN_SUB_TOKEN': 'placeholder', 'NODE_OPTIONS': 'placeholder'}):
            env = self.client.environment()
        self.assertEqual(env['SUB_CLOUD_LOCAL_ALPHA'], '1')
        self.assertNotIn('VN_SUB_TOKEN', env)
        self.assertNotIn('NODE_OPTIONS', env)

    @unittest.skipUnless(os.name == 'nt' and Path(os.getenv('NODE_FFMPEG', '')).is_file(),
                         'requires Windows named pipes and explicit FFmpeg')
    def test_real_ffmpeg_gates_composited_rgba_stream(self):
        from app_plugins.builtin.batch_text_video.engine import _run
        f = self.root / 'sample.srt'
        f.write_text('', encoding='utf-8')
        stream = cloud.CloudInput(self.client, 'S-10', f, 12, 16, 10, .8, .8)
        ffmpeg = os.environ['NODE_FFMPEG']
        args = [ffmpeg, '-y', '-nostdin', '-loglevel', 'error', '-f', 'lavfi', '-i',
                'color=black:s=12x16:r=10:d=0.8']
        filters = []
        cloud.append_overlay(args, filters, stream, 1, '0:v', 'v',
                             dict(opacity=100, show_start=.2, show_end=.6), 12, 16, .8)
        target = self.root / 'frames.rgb'
        args.extend(['-filter_complex', ';'.join(filters), '-map', '[v]', '-pix_fmt', 'rgb24',
                     '-f', 'rawvideo', str(target)])
        child = [sys.executable, '-S', '-c', 'import sys; sys.stdout.buffer.write(bytes([255, 0, 0, 255]) * 1536)']
        with patch.object(cloud.Client, 'args', return_value=child):
            _run(args, timeout=15)
        pixels = target.read_bytes()
        self.assertEqual(len(pixels), 12 * 16 * 3 * 8)
        self.assertEqual(pixels[:3], b'\0\0\0')
        self.assertGreater(pixels[12 * 16 * 3 * 3], 240)
        self.assertEqual(pixels[12 * 16 * 3 * 7:12 * 16 * 3 * 7 + 3], b'\0\0\0')
