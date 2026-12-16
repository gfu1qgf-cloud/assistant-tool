import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from qt_compat import QtGui, QtWidgets
from app_plugins.builtin.batch_text_video import cloud_subtitles
from app_plugins.builtin.batch_text_video.caption_style_render import render_design, write_style_ass
from app_plugins.builtin.batch_text_video.captions import new_caption
from app_plugins.builtin.batch_text_video.layers import normalize_layers


WORDS = [{'text': 'VIET NAM', 'start': .20, 'end': 2.0}]
SIZE = (320, 568)


def layer_for(direction):
    layer = new_caption()
    layer.update(y=50, width=80, height=45, font_min=30, font_max=80, opacity=100,
                 background_enabled=True, background_opacity=100, background_color='#FF0000',
                 shadow_enabled=False, caption_display_mode='group', caption_effects_version=1,
                 caption_appearance_version=2, caption_effects={
                     'styled_layout':True, 'anim_in_type':'none', 'anim_out_type':'none',
                     'wipe_enabled':True, 'wipe_direction':direction, 'wipe_duration':1.})
    return normalize_layers([layer])[0]


class CaptionWipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_imports_snapshot_wipes(self):
        rows = cloud_subtitles.catalog()
        self.assertEqual(len(cloud_subtitles._SNAPSHOT_WIPES), 59)
        for code in cloud_subtitles._SNAPSHOT_WIPES:
            layer = cloud_subtitles.apply_template(new_caption(), rows[code])
            self.assertTrue(layer['caption_effects']['wipe_enabled'], code)

    def test_preview_and_export_clip_in_the_same_direction(self):
        from PIL import Image
        def extent(image):
            # The saturated red plate is easy to distinguish from the glyph and the black canvas.
            data = image.convert('RGB').getchannel('R').point(lambda v: 255 if v > 115 else 0)
            bounds = data.getbbox()
            self.assertIsNotNone(bounds)
            return bounds[0], bounds[2]

        def preview(layer, time):
            image, _ = render_design(layer, *SIZE, words=WORDS, duration=2., time=time)
            qt = image.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
            return extent(Image.frombytes('RGBA', SIZE, qt.constBits().tobytes()))

        def assert_partial(direction, early, late):
            self.assertLess(early[1]-early[0], .62*(late[1]-late[0]))
            if direction == 'ltr':
                self.assertEqual(early[0], late[0])
            else:
                self.assertEqual(early[1], late[1])

        for direction in ('ltr', 'rtl'):
            with self.subTest(direction=direction):
                layer = layer_for(direction)
                early, late = preview(layer, .40), preview(layer, 1.48)
                assert_partial(direction, early, late)
                with tempfile.TemporaryDirectory() as directory:
                    write_style_ass(Path(directory)/'wipe.ass', WORDS, layer, *SIZE, 2.)
                    ffmpeg = os.environ.get('NODE_FFMPEG', '')
                    if not Path(ffmpeg).is_file():
                        continue
                    captured = []
                    for time in ('.40', '1.48'):
                        output = subprocess.run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'color=black:s=320x568:r=25:d=2',
                            '-vf', 'ass=wipe.ass', '-ss', '0'+time if time.startswith('.') else time,
                            '-frames:v', '1', '-c:v', 'png', '-f', 'image2pipe', 'pipe:1'], cwd=directory,
                            capture_output=True, timeout=20, check=True)
                        captured.append(extent(Image.open(io.BytesIO(output.stdout))))
                    assert_partial(direction, *captured)
                    for reference, rendered in zip((early, late), captured):
                        for a, b in zip(reference, rendered):
                            self.assertLessEqual(abs(a-b), 5)
