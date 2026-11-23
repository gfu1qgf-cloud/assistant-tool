import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.batch_text_video.caption_style_render import render_design, write_primitives_ass
from app_plugins.builtin.batch_text_video.captions import new_caption
from app_plugins.builtin.batch_text_video.components import new_text_component
from app_plugins.builtin.batch_text_video.layer_ui import LayerPanel
from app_plugins.builtin.batch_text_video.layers import compose_layers, normalize_layers
from app_plugins.builtin.batch_text_video.layout import ensure_fonts
from app_plugins.builtin.batch_text_video.text_components import render_text_box
from app_plugins.builtin.batch_text_video.watermark_render import alpha_bounds

FFMPEG = os.environ.get('NODE_FFMPEG')


class LayerTransformTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        ensure_fonts()

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def render_native(self, args, filters):
        target = self.folder/'result.png'
        command = [FFMPEG, '-nostdin', '-y', '-hide_banner', '-loglevel', 'error',
                   '-filter_complex_threads', '1', *args, '-filter_complex', ';'.join(filters),
                   '-map', '[out]', '-frames:v', '1', str(target)]
        result = subprocess.run(command, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        return QtGui.QImage(str(target))

    def test_layer_rotation_has_an_independent_saved_value_and_legacy_default(self):
        from app_plugins.builtin.batch_text_video.caption_parameter_window import parameter_targets
        caption = new_caption()
        caption['caption_effects']['rotation'] = 13
        caption.pop('layer_rotation', None)
        self.assertEqual(normalize_layers([caption])[0]['layer_rotation'], 0)
        self.assertNotIn('layer_rotation', caption)
        panel = LayerPanel([caption], str(self.folder))
        self.addCleanup(panel.close)
        panel.select_layer_id(caption['id'])
        editor = panel.editor.geometry_editor
        editor.rotation.setValue(-25.5)
        self.assertEqual(panel.current()['layer_rotation'], -25.5)
        self.assertEqual(panel.current()['caption_effects']['rotation'], 13)
        target = parameter_targets(panel.caption_properties)[('layer', 'layer_rotation')]
        self.assertIs(target[0], editor.rotation)
        for invalid in (181, -181, float('nan')):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                normalize_layers([dict(caption, layer_rotation=invalid)])

    def test_title_and_corner_watermark_render_at_their_rotation(self):
        title = new_text_component()
        title.update(text='WIDE TEXT', width=70, height=55, font_max=100, font_min=100,
                     outline_width=0, shadow_enabled=False, background_enabled=False, align='center')
        title = normalize_layers([title])[0]
        before = alpha_bounds(render_text_box(title, 320, 240)[0])
        turned = dict(title, layer_rotation=90)
        after = alpha_bounds(render_text_box(turned, 320, 240)[0])
        self.assertGreater(before.width(), 3*before.height())
        self.assertGreater(after.height(), 3*after.width())
        corner = dict(turned, _watermark_corner='top_right', watermark_placement='corner',
                      watermark_inset_x=11, watermark_inset_y=7)
        bounds = alpha_bounds(render_text_box(corner, 320, 240)[0])
        self.assertEqual((bounds.right(), bounds.top()), (308, 7))
        self.assertGreater(bounds.height(), 3*bounds.width())

    @unittest.skipUnless(FFMPEG, 'Requires real FFmpeg')
    def test_media_turns_about_its_position_in_qt_and_ffmpeg(self):
        from app_plugins.builtin.batch_text_video.visual_media import add_plane
        image = QtGui.QImage(80, 40, QtGui.QImage.Format.Format_RGBA8888)
        image.fill(QtCore.Qt.GlobalColor.red)
        painter = QtGui.QPainter(image)
        painter.fillRect(40, 0, 40, 40, QtGui.QColor('lime'))
        painter.end()
        path = self.folder/'source.png'
        self.assertTrue(image.save(str(path)))
        layer = next(item for item in normalize_layers([dict(
            id='visual', kind='image', path=str(path), width=40, height=30,
            x=30, y=60, layer_rotation=90)]) if item['kind'] == 'image')
        preview = compose_layers({}, [layer], 200, 160, 0)
        video = self.folder/'source.mp4'
        subprocess.run([FFMPEG, '-nostdin', '-y', '-v', 'error', '-loop', '1', '-i', str(path),
                        '-t', '0.5', '-r', '10', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(video)],
                       check=True, capture_output=True, timeout=30)
        results = [preview]
        for source in (path, video):
            args = ['-f', 'lavfi', '-i', 'color=c=blue:s=200x160:r=10:d=1']
            filters = []
            self.assertEqual(add_plane(args, filters, dict(layer, path=str(source)),
                                       1, '0:v', 'out', 200, 160, 1., 10), 1)
            results.append(self.render_native(args, filters))
        for result in results:
            self.assertGreater(result.pixelColor(60, 65).red(), 240)
            self.assertGreater(result.pixelColor(60, 127).green(), 240)
            self.assertLess(result.pixelColor(94, 96).red(), 15)

    @unittest.skipUnless(FFMPEG, 'Requires real FFmpeg')
    def test_scroll_rotates_the_whole_viewport(self):
        from app_plugins.builtin.batch_text_video.scrolling_text import (
            add_scroll_plane, new_scrolling_component, prepare_scroll_plane, render_scroll_preview,
        )
        layer = new_scrolling_component()
        layer.update(text='Scroll', x=40, y=50, width=50, height=20, layer_rotation=-90,
                     background_enabled=True, background_mode='box',
                     background_color='#ff0000', background_opacity=100)
        layer = normalize_layers([layer])[0]
        preview, _ = render_scroll_preview(layer, 320, 240, duration=1., time=0.)
        assets = prepare_scroll_plane(layer, 320, 240, 1., self.folder)
        args = ['-f', 'lavfi', '-i', 'color=c=blue:s=320x240:r=10:d=1']
        filters = []
        self.assertEqual(add_scroll_plane(args, filters, assets, 1, '0:v', 'out', 1., 10), 2)
        native = self.render_native(args, filters)
        for result in (preview, native):
            self.assertGreater(result.pixelColor(127, 178).red(), 230)
            self.assertLess(result.pixelColor(185, 119).red(), 15)

    @unittest.skipUnless(FFMPEG, 'Requires real FFmpeg')
    def test_caption_rotation_moves_the_plane_about_an_off_center_pivot(self):
        from unittest.mock import patch
        from app_plugins.builtin.batch_text_video.caption_clip import append_caption
        shape = QtGui.QPainterPath()
        shape.addRect(QtCore.QRectF(0, 0, 70, 14))
        primitive = dict(native=shape, x=100., y=100., width=70., height=14., start=0., end=1.,
                         color=['#ffffff'], opacity=1., border=0., border_color='#000000',
                         blur=0., rotation=0., z=0, motion='none', motion_ms=0, out='none', out_ms=0)
        layer = new_caption()
        layer.update(x=25, y=50, layer_rotation=90, opacity=50)
        layer = normalize_layers([layer])[0]
        path = self.folder/'caption.ass'
        write_primitives_ass(path, [primitive], [], layer, 320, 200)
        with patch('app_plugins.builtin.batch_text_video.caption_basic_render.make_primitives',
                   return_value=([primitive], [])):
            preview, _ = render_design(layer, 320, 200, words=[dict(text='Alpha', start=0., end=1.)],
                                       duration=1., time=.2)
        args = ['-f', 'lavfi', '-i', 'color=c=blue:s=320x200:r=10:d=1']
        filters = []
        self.assertEqual(append_caption(args, filters, '0:v', 'out', path, layer, 320, 200, 1., 10, 1), 0)
        native = self.render_native(args, filters)
        self.assertGreater(preview.pixelColor(72, 145).alpha(), 245)
        self.assertAlmostEqual(native.pixelColor(72, 145).red(), 128, delta=8)
        self.assertLess(native.pixelColor(132, 108).red(), 15)
