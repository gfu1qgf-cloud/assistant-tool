from collections import Counter
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from qt_compat import QtWidgets
from app_plugins.builtin.batch_text_video import cloud_subtitles as cloud
from app_plugins.builtin.batch_text_video.caption_gallery import CaptionGallery
from app_plugins.builtin.batch_text_video.caption_style_render import render_design, write_style_ass
from app_plugins.builtin.batch_text_video.captions import new_caption
from app_plugins.builtin.batch_text_video.layers import normalize_layers


WORDS = [dict(text=word, start=.35 + .45*i, end=.78 + .45*i)
         for i, word in enumerate('Chúa ban bình an cho con'.split())]


class NativeSubtitleCloudTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def layer(self, code):
        return normalize_layers([cloud.apply_template(new_caption(), cloud.catalog()[code])])[0]

    def test_subpixel_font_outline_does_not_abort_low_resolution_export(self):
        from app_plugins.builtin.batch_text_video.captions import _uncached_glyph
        layer = self.layer('S-1096')
        layer.update(font='Segoe UI', font_weight=700, letter_spacing=0)
        result = _uncached_glyph('an', layer, 3.29784694139087, native=True)
        self.assertFalse(result['_native_path'].isEmpty())
        self.assertGreater(result['width'], 0)
        self.assertLess(result['width'], 12)
        self.assertEqual(result['_cluster_edges'][-1], result['width'])

    def test_catalog_covers_both_classes_and_cross_category_codes(self):
        rows = cloud.catalog()
        self.assertEqual(len(rows), 951)
        self.assertEqual(Counter(row['category'] for row in rows.values()), {'字幕': 642, '覆层': 309})
        self.assertEqual(sum(code.startswith('S-') and row['category'] == '覆层'
                             for code, row in rows.items()), 5)

    def test_previous_cloud_code_migrates_and_preserves_timing_source(self):
        from app_plugins.builtin.batch_text_video.caption_styles import apply_style
        old = new_caption()
        old.update(caption_cloud_style='S-1046', caption_timing='task', caption_language='vi')
        updated = normalize_layers([old])[0]
        self.assertTrue(updated['caption_cloud_native'])
        self.assertEqual(updated['caption_cloud_style'], 'S-1046')
        self.assertEqual((updated['caption_timing'], updated['caption_language']), ('task', 'vi'))
        self.assertTrue(updated['caption_effects']['row_palette'])
        self.assertEqual(apply_style(updated, 'appear')['caption_cloud_style'], '')
        unknown = new_caption()
        unknown.update(caption_cloud_style='C-ZZZZ')
        with self.assertRaisesRegex(ValueError, '暂无原生样式'):
            cloud.require_native_layer(normalize_layers([unknown])[0])

    def test_native_gallery_and_qt_ass_render_without_any_child_process(self):
        from app_plugins.builtin.batch_text_video.cloud_subtitle_gallery import CloudSubtitleGallery
        with tempfile.TemporaryDirectory() as directory, patch.object(CloudSubtitleGallery, 'refresh_catalog'), patch.object(subprocess, 'Popen',
                side_effect=AssertionError('Native catalogue and subtitle rendering must be process-free')):
            picker = CaptionGallery(cloud_style='S-1046')
            picker.close()
            gallery = CloudSubtitleGallery('S-1046')
            self.assertEqual(gallery.list.count(), 951)
            gallery.category.setCurrentText('覆层')
            self.assertEqual(gallery.list.count(), 309)
            gallery.search.setText('O-454')
            gallery.load_preview()
            self.assertFalse(gallery.preview.pixmap().isNull())
            gallery.accept()
            self.assertEqual(gallery.selected, 'O-454')
            for code in ('S-1046', 'S-1100', 'O-454', 'O-461', 'S-1096', 'O-401'):
                with self.subTest(code=code):
                    layer = self.layer(code)
                    preview, _ = render_design(layer, 360, 640, words=WORDS, duration=4., time=1.2)
                    self.assertFalse(preview.isNull())
                    output = Path(directory) / (code+'.ass')
                    write_style_ass(output, WORDS, layer, 360, 640, 4.)
                    self.assertIn('Dialogue:', output.read_text(encoding='utf-8'))

    @unittest.skipUnless(Path(os.getenv('NODE_FFMPEG', '')).is_file(), 'requires explicit test FFmpeg')
    def test_real_export_and_playback_use_native_subtitles(self):
        from PIL import Image, ImageChops
        from io import BytesIO
        from app_plugins.builtin.batch_text_video.engine import render_static_text, probe
        from app_plugins.builtin.batch_text_video.store import fresh_state
        ffmpeg = os.environ['NODE_FFMPEG']
        ffprobe = str(Path(ffmpeg).with_name('ffprobe.exe'))
        start_native = subprocess.Popen

        def start(*args, **kwargs):
            if args and isinstance(args[0], (list, tuple)):
                exe = Path(args[0][0]).name.casefold()
                self.assertIn(exe, {'ffmpeg.exe', 'ffprobe.exe'})
            return start_native(*args, **kwargs)

        def cli(*options):
            result = subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-y', *options],
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', errors='replace'))
            return result.stdout

        def frame(path):
            return Image.open(BytesIO(cli('-ss', '1.2', '-i', str(path), '-frames:v', '1',
                '-f', 'image2pipe', '-vcodec', 'png', '-'))).convert('RGB')

        with tempfile.TemporaryDirectory() as directory, patch.object(subprocess, 'Popen', start):
            root = Path(directory)
            source, voice = root/'background.mp4', root/'task_audio.wav'
            cli('-f', 'lavfi', '-i', 'color=0x24344A:s=360x640:r=20:d=4', '-c:v', 'libx264', str(source))
            cli('-f', 'lavfi', '-i', 'sine=frequency=300:duration=4', str(voice))
            base = frame(source)
            for code in ('S-1046', 'O-454', 'S-1096'):
                with self.subTest(code=code):
                    layer = self.layer(code)
                    layer['caption_timing'] = 'uniform'
                    state = fresh_state()
                    state['settings'].update(aspect='source', use_voice=True, music_enabled=False,
                        auto_crop_black_bars=False, video_encoder='cpu', ffmpeg_path=ffmpeg,
                        output_dir=str(root), layers=[layer]+[dict(item, enabled=False)
                                                             for item in state['settings']['layers']])
                    job = dict(id=code, path=str(source), name=code, title='', body='Chúa ban bình an cho con',
                               voice_path=str(voice), voice_override=True, task_dir=str(root))
                    state['jobs'] = [job]
                    untouched = copy.deepcopy(state)
                    export, _ = render_static_text(job, state, root)
                    preview, _ = render_static_text(dict(job, name=code+'-preview'), state, root,
                                                    preview=True, preview_limit=2.5)
                    self.assertAlmostEqual(probe(export, ffprobe)['duration'], 4, places=1)
                    self.assertAlmostEqual(probe(preview, ffprobe)['duration'], 2.5, places=1)
                    for path in (preview, export):
                        image = frame(path)
                        change = ImageChops.difference(image, base.resize(image.size)).convert('L')
                        self.assertGreater(sum(change.histogram()[28:]), 100)
                    self.assertEqual(state, untouched)
