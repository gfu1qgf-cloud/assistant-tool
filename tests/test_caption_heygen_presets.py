import copy
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.batch_text_video.caption_clip import append_caption
from app_plugins.builtin.batch_text_video.caption_gallery import CaptionGallery, sample
from app_plugins.builtin.batch_text_video.caption_heygen_presets import CATEGORY, PRESETS
from app_plugins.builtin.batch_text_video.caption_styles import apply_style, effects, preset_choices
from app_plugins.builtin.batch_text_video.captions import new_caption, write_caption_ass
from app_plugins.builtin.batch_text_video.layers import normalize_layers
from app_plugins.builtin.batch_text_video.layout import ensure_fonts


WORDS = [
    {'text': word, 'start': index * .65, 'end': index * .65 + .6}
    for index, word in enumerate(('Každý', 'deň', 'nová', 'nádej'))
]


class HeyGenCaptionPresetsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        ensure_fonts()

    def test_gallery_can_filter_search_and_apply_the_visible_preset(self):
        gallery = CaptionGallery('appear')
        self.addCleanup(gallery.close)
        gallery.families.setCurrentIndex(gallery.families.findData(CATEGORY))
        role = QtCore.Qt.ItemDataRole.UserRole
        items = [gallery.list.item(index) for index in range(gallery.list.count())]
        self.assertEqual({item.data(role) for item in items if not item.isHidden()}, set(PRESETS))
        gallery.search.setText('霓虹')
        self.assertEqual(gallery.list.currentItem().data(role), 'heygen:neon_glow')
        gallery.search.setText('no matching preset')
        gallery.accept()
        self.assertEqual(gallery.selected, 'appear')
        gallery.search.setText('打字')
        gallery.accept()
        self.assertEqual(gallery.selected, 'heygen:terminal')

    def test_presets_materialize_as_editable_settings_and_keep_content_and_layout(self):
        self.assertEqual(len(PRESETS), 12)
        self.assertTrue(set(PRESETS).issubset(key for _label, key in preset_choices()))
        before = dict(new_caption(), text='Každý deň!', caption_file='timing.srt',
                      x=42, y=68, width=74, height=22, caption_per_line=5, caption_words=10)
        original = copy.deepcopy(before)
        for key in PRESETS:
            with self.subTest(preset=key):
                layer = normalize_layers([apply_style(before, key)])[0]
                for field in ('text', 'caption_file', 'x', 'y', 'width', 'height',
                              'caption_per_line', 'caption_words'):
                    self.assertEqual(layer[field], before[field])
                self.assertEqual(layer['caption_effects_version'], 1)
                layer['caption_preset'] = 'appear'
                layer['caption_effects']['anim_in_duration'] = .31
                self.assertEqual(effects(layer)['anim_in_duration'], .31)
        self.assertEqual(before, original)

    def test_each_gallery_sample_is_distinct_and_visible(self):
        signatures = set()
        background = QtGui.QImage(320, 180, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        background.fill(QtGui.QColor('#263748'))
        qa = os.environ.get('HEYGEN_CAPTION_QA')
        for key in PRESETS:
            with self.subTest(preset=key):
                image = sample(key, 320, 180)
                self.assertNotEqual(image, background)
                signatures.add(hashlib.sha256(image.constBits()[:image.sizeInBytes()]).hexdigest())
                if qa:
                    self.assertTrue(image.save(str(Path(qa) / (key.split(':')[1] + '.png'))))
        self.assertEqual(len(signatures), len(PRESETS))

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Requires real FFmpeg')
    def test_all_presets_render_in_the_export_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            for key in PRESETS:
                with self.subTest(preset=key):
                    folder = Path(directory) / key.split(':')[1]
                    folder.mkdir()
                    layer = normalize_layers([apply_style(new_caption(), key, reset_layout=True)])[0]
                    ass = folder / 'caption.ass'
                    write_caption_ass(ass, WORDS, layer, 360, 640, 3.)
                    args = [os.environ['NODE_FFMPEG'], '-nostdin', '-hide_banner', '-loglevel', 'error',
                            '-filter_complex_threads', '1', '-f', 'lavfi', '-i',
                            'color=c=black:s=360x640:r=10:d=3']
                    filters = []
                    append_caption(args, filters, '0:v', 'out', ass, layer, 360, 640, 3., 10, 1)
                    result = subprocess.run(
                        args + ['-filter_complex', ';'.join(filters), '-map', '[out]', '-ss', '1',
                                '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'png', 'pipe:1'],
                        cwd=folder, capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stderr.decode('utf8', 'replace'))
                    image = QtGui.QImage.fromData(result.stdout, 'PNG')
                    self.assertFalse(image.isNull())
                    light_pixels = sum(
                        max(color.red(), color.green(), color.blue()) > 170
                        for y in range(300, image.height())
                        for x in range(image.width())
                        for color in (image.pixelColor(x, y),))
                    self.assertGreater(light_pixels, 40)


if __name__ == '__main__':
    unittest.main()
