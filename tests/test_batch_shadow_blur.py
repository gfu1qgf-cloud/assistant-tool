"""Soft shadows stay separate from crisp typography across render routes."""
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.batch_text_video.components import new_text_component
from app_plugins.builtin.batch_text_video.layers import normalize_layers
from app_plugins.builtin.batch_text_video.layout import ensure_fonts
from app_plugins.builtin.batch_text_video.text_components import render_text_box
from app_plugins.builtin.batch_text_video.layer_ui import LayerPanel
from app_plugins.builtin.batch_text_video.store import Store
from app_plugins.builtin.batch_text_video.captions import new_caption, write_caption_ass, filter_path
from app_plugins.builtin.batch_text_video.caption_styles import apply_style, PREFIX
from app_plugins.builtin.batch_text_video.caption_style_render import make_primitives, motion_at, render_design


def component(**values):
    layer = new_text_component()
    layer.update(text='Božia nádej', font='Segoe UI', font_min=64, font_max=64,
        width=90, height=70, align='center', vertical='center', outline_width=0,
        color='#ffffff', shadow_enabled=True, shadow_color='#ff00ff', shadow_opacity=80,
        shadow_x=0, shadow_y=60, shadow_blur=0)
    layer.update(values)
    return normalize_layers([layer])[0]


def pixels(image):
    return [image.pixelColor(x,y) for y in range(image.height()) for x in range(image.width())]


class ShadowBlurTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        ensure_fonts()

    def test_schema_default_validation_and_catalog_legacy_value(self):
        self.assertEqual(normalize_layers([new_text_component()])[0]['shadow_blur'], 0)
        for value in (-1, 151, float('nan'), float('inf')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                component(shadow_blur=value)
        layer = apply_style(new_caption(), PREFIX+'默认白字')
        layer.pop('shadow_blur')
        layer['caption_effects']['shadow_blur'] = 13
        self.assertEqual(normalize_layers([layer])[0]['shadow_blur'], 13)
        layer['shadow_blur'] = 0
        self.assertEqual(normalize_layers([layer])[0]['shadow_blur'], 0)

    def test_shadow_control_is_nested_enabled_and_persists_between_selection(self):
        with tempfile.TemporaryDirectory() as root:
            layer = component(shadow_enabled=False)
            panel = LayerPanel([layer], root)
            self.addCleanup(panel.deleteLater)
            panel.select_layer_id(layer['id'])
            controls = panel.text_properties.controls
            blur = controls['shadow_blur']
            self.assertFalse(blur.isEnabled())
            controls['shadow_enabled'].setChecked(True)
            self.assertTrue(blur.isEnabled())
            blur.setValue(16.5)
            panel.select_layer_id('title'); panel.select_layer_id(layer['id'])
            self.assertEqual(panel.current()['shadow_blur'], 16.5)
            self.assertEqual(panel.text_properties.controls['shadow_blur'].value(), 16.5)
            store = Store(Path(root)/'state')
            state = store.load(); state['settings']['layers'] = panel.values()
            store.save(state, 0)
            self.assertEqual(store.load()['settings']['layers'][0]['shadow_blur'], 16.5)
            self.assertTrue(panel.text_properties.style_sections.sections['shadow'].content.isAncestorOf(blur))

    def test_soft_shadow_spreads_alpha_without_blurring_foreground_or_changing_hue(self):
        hard, _ = render_text_box(component(), 360, 640)
        soft, _ = render_text_box(component(shadow_blur=15), 360, 640)
        hard_pixels, soft_pixels = pixels(hard), pixels(soft)
        white = lambda p: p.alpha()>200 and min(p.red(),p.green(),p.blue())>245
        hard_core, soft_core = sum(map(white,hard_pixels)), sum(map(white,soft_pixels))
        self.assertLessEqual(abs(hard_core-soft_core), max(5, hard_core*.01))
        colored = lambda p: p.alpha()>0 and p.green()<5 and p.red()>80 and p.blue()>80
        self.assertGreater(sum(map(colored,soft_pixels)), sum(map(colored,hard_pixels))*1.3)
        self.assertTrue(all(abs(p.red()-p.blue())<=1 for p in soft_pixels if colored(p)))
        if os.environ.get('LZX_SHADOW_SAMPLE'):
            sample = QtGui.QImage(720,640,QtGui.QImage.Format.Format_ARGB32_Premultiplied)
            sample.fill(QtGui.QColor('#263748'))
            painter = QtGui.QPainter(sample)
            painter.drawImage(0,0,hard); painter.drawImage(360,0,soft)
            painter.setPen(QtGui.QColor('white'))
            painter.drawText(150,200,'Hard'); painter.drawText(510,200,'Soft')
            painter.end()
            self.assertTrue(sample.save(os.environ['LZX_SHADOW_SAMPLE']))

    def test_disabled_shadow_and_zero_blur_keep_existing_rendering(self):
        plain, _ = render_text_box(component(shadow_enabled=False), 360, 640)
        unused, _ = render_text_box(component(shadow_enabled=False,shadow_blur=80), 360, 640)
        self.assertEqual(plain, unused)

    def test_vertical_and_scrolling_text_use_same_soft_shadow(self):
        from app_plugins.builtin.batch_text_video.scrolling_text import render_scroll_preview
        for writing_mode in ('horizontal','vertical_rl'):
            layer = component(writing_mode=writing_mode, text='Božia\nnádej', shadow_blur=9)
            image, _ = render_text_box(layer, 360, 640)
            self.assertFalse(image.isNull())
        layer = component(text_animation='up', shadow_blur=12)
        image, _ = render_scroll_preview(layer, 360, 640, duration=15, time=8)
        self.assertFalse(image.isNull())

    def test_catalog_preview_and_ass_share_shadow_blur(self):
        layer = apply_style(new_caption(), PREFIX+'默认白字')
        layer.update(shadow_enabled=True, shadow_color='#ff00ff', shadow_opacity=80,
            shadow_blur=18, shadow_x=0, shadow_y=40, width=90, height=80)
        layer = normalize_layers([layer])[0]
        words = [dict(text='Božia',start=.2,end=1),dict(text='nádej',start=1,end=2)]
        primitives, _ = make_primitives(words,layer,360,640,2.5)
        self.assertEqual({p['blur'] for p in primitives if p['z']==-2},{6})
        self.assertEqual({p['blur'] for p in primitives if p['z']==0},{0})
        design = {**layer,'text':'Božia nádej'}
        soft, _ = render_design(design,360,640)
        hard, _ = render_design({**design,'shadow_blur':0},360,640)
        self.assertNotEqual(soft,hard)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'style.ass'
            write_caption_ass(path,words,layer,360,640,2.5)
            shadow = [line for line in path.read_text('utf8').splitlines() if line.startswith('Dialogue: -2,')]
            self.assertTrue(shadow)
            self.assertTrue(any('\\blur6.000' in line for line in shadow))

    def test_basic_caption_blurs_only_separate_shadow_not_text_or_outline(self):
        layer = new_caption()
        layer.update(shadow_enabled=True,shadow_blur=18,shadow_color='#ff00ff',
            shadow_x=0,shadow_y=50,width=90,height=80)
        layer = normalize_layers([layer])[0]
        words = [dict(text='Božia',start=.2,end=1),dict(text='nádej',start=1,end=2)]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'style.ass'
            write_caption_ass(path,words,layer,360,640,2.5)
            lines = path.read_text('utf8').splitlines()
            shadows = [line for line in lines if line.startswith('Dialogue: -2,')]
            glyphs = [line for line in lines if line.startswith('Dialogue: 0,')]
            self.assertEqual(len(shadows),len(words)*3)
            self.assertEqual(sum('\\fscx72.000' in line and '\\blur4.320' in line for line in shadows),len(words))
            self.assertEqual(sum('\\fscx108.000' in line and '\\blur6.480' in line for line in shadows),len(words)*2)
            self.assertEqual(sum('\\fscx100.000' in line and '\\blur6.000' in line for line in shadows),len(words)*2)
            self.assertTrue(all('\\blur0.000' in line and '\\shad0' in line for line in glyphs))
            self.assertTrue(all('\\fscx72' in line for line in glyphs))

    def test_pop_shadow_offsets_follow_glyph_through_entrance_and_exit(self):
        for mode in ('pop', 'lzx_word_pop'):
            with self.subTest(mode=mode):
                primitive = dict(start=0., end=2., motion=mode, motion_ms=500, out='pop', out_ms=200,
                                 blur=18., glyph_offset=(30., -12.))
                for when in (0., .09, .275, .5, 1.9):
                    size, dx, dy, _alpha, blur = motion_at(primitive, when)
                    self.assertAlmostEqual(30+dx, size*30)
                    self.assertAlmostEqual(-12+dy, -size*12)
                    self.assertEqual(blur, 18., 'Qt applies the scale when drawing the blur surface')

    def test_short_highlighted_word_keeps_same_scale_as_shadow_after_color_switch(self):
        layer = apply_style(new_caption(), PREFIX+'黄线框高亮_逐词弹出')
        layer.update(caption_display_mode='word', caption_words=12, caption_per_line=4,
                     font_min=50, font_max=120, width=93, height=28, outline_width=0,
                     shadow_enabled=True, shadow_color='#000000', shadow_blur=4,
                     shadow_x=0, shadow_y=2, shadow_opacity=75, background_enabled=False)
        layer = normalize_layers([layer])[0]
        words = [dict(text='o', start=.10, end=.15), dict(text='láska', start=.40, end=.95)]
        primitives, _ = make_primitives(words, layer, 1080, 1920, 1.5)
        shadow = next(item for item in primitives if item['z'] == -2 and item['start'] == .10)
        for when in (.14, .15, .17, .26):
            foreground = next(item for item in primitives if item['z'] == 0 and item['start'] <= when < item['end'])
            self.assertAlmostEqual(motion_at(foreground, when)[0], motion_at(shadow, when)[0], places=6)

    def test_ass_scales_soft_outline_border_trail_and_word_glow(self):
        layer = new_caption()
        layer.update(font_min=90, font_max=90, width=95, height=80, outline_width=10,
                     shadow_enabled=False, background_enabled=False,
                     caption_effects={'anim_in_type':'pop','pop_start':.5,'pop_peak':1.2,
                         'anim_in_duration':.3,'speed_trail_enabled':True,'speed_trail_step':12,
                         'stroke_expand_enabled':True,'stroke_expand_layers':1,'stroke_expand_step':6,
                         'stroke_expand_feather':10})
        words = [dict(text='o', start=0., end=1.4)]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'stroke.ass'
            for position in ('center', 'outside'):
                with self.subTest(position=position):
                    value = normalize_layers([dict(layer, outline_position=position, outline_blur=20 if position=='outside' else 0)])[0]
                    write_caption_ass(path, words, value, 1080, 640, 1.5)
                    rows = path.read_text('utf8').splitlines()
                    foreground = next(row for row in rows if row.startswith('Dialogue: 0,'))
                    self.assertIn('\\bord5.000' if position=='center' else '\\bord0.000', foreground)
                    self.assertTrue(any('\\blur5.000' in row for row in rows if row.startswith('Dialogue: -2,')))
                    if position == 'outside':
                        outline = next(row for row in rows if row.startswith('Dialogue: -1,'))
                        self.assertIn('\\blur10.000', outline)
                    primitives, _ = make_primitives(words, value, 1080, 640, 1.5)
                    trail = next(p for p in primitives if p.get('glyph_offset'))
                    self.assertAlmostEqual(motion_at(trail, 0.)[1], -.5*trail['glyph_offset'][0])

            style = {'anim_in_type':'holy_glow', 'holy_glow_radius':20,
                     'anim_out_type':'pop', 'anim_out_duration':.3}
            value = normalize_layers([dict(layer, caption_effects=style, outline_width=0)])[0]
            write_caption_ass(path, words, value, 1080, 640, 1.5)
            glow = next(row for row in path.read_text('utf8').splitlines() if row.startswith('Dialogue: -2,'))
            self.assertIn('\\blur20.000', glow)
            self.assertIn('\\blur10.000\\bord10.000', glow)

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Set NODE_FFMPEG for native renderer check')
    def test_rendered_word_glow_shrinks_with_pop_exit(self):
        import numpy as np

        layer = new_caption()
        layer.update(font_min=140, font_max=140, width=90, height=68, outline_width=0,
                     color='#ffffff', shadow_enabled=False, background_enabled=False, caption_hold_ms=0,
                     caption_effects={'anim_in_type':'holy_glow','holy_glow_color':'#ff00ff',
                         'holy_glow_radius':30,'anim_out_type':'pop','anim_out_duration':.35})
        layer = normalize_layers([layer])[0]
        words = [dict(text='O', start=0., end=1.4)]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'glow.ass'
            write_caption_ass(path, words, layer, 540, 480, 1.5)
            result = subprocess.run([os.environ['NODE_FFMPEG'], '-nostdin', '-v', 'error', '-f', 'lavfi',
                '-i', 'color=c=black:s=540x480:r=100:d=1.5', '-vf',
                'format=rgba,ass=filename='+filter_path(path)+",select='eq(n\\,80)+eq(n\\,138)'",
                '-fps_mode', 'passthrough', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'],
                capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr.decode('utf8', 'replace'))
            halos = []
            for frame in np.frombuffer(result.stdout, np.uint8).reshape(2,480,540,3).astype(int):
                red, green, blue = frame.transpose(2,0,1)
                glow_x = np.where((red-green>6) & (blue-green>6))[1]
                ink_x = np.where(green>210)[1]
                self.assertGreater(len(glow_x), 0)
                self.assertGreater(len(ink_x), 0)
                halos.append((glow_x.max()-glow_x.min())-(ink_x.max()-ink_x.min()))
            self.assertGreater(halos[0], 20)
            self.assertLess(halos[1], halos[0]*.72)

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Set NODE_FFMPEG for native renderer check')
    def test_rendered_pop_keeps_early_shadow_close_and_softness_scaled(self):
        import numpy as np

        layer = new_caption()
        layer.update(font='Segoe UI', font_min=150, font_max=150, width=92, height=72, outline_width=0,
                     color='#ffffff', shadow_enabled=True, shadow_color='#ff00ff', shadow_opacity=100,
                     shadow_x=75, shadow_y=0, shadow_blur=22, caption_words=1, caption_per_line=1,
                     caption_effects={'anim_in_type':'pop','pop_start':.3,'pop_peak':1.2,'anim_in_duration':.4})
        words = [dict(text='O', start=0., end=1.4)]
        width, height = 540, 480

        def measure(frame):
            red, green, blue = frame.transpose(2,0,1)
            ink_x = np.where(green>210)[1]
            shadow_x = np.where((red-green>4) & (blue-green>4))[1]
            self.assertGreater(len(ink_x), 0)
            self.assertGreater(len(shadow_x), 0)
            return shadow_x.max()-ink_x.max(), shadow_x.max()-shadow_x.min()

        for rotation in (0, 85):
            with self.subTest(rotation=rotation), tempfile.TemporaryDirectory() as root:
                value = normalize_layers([dict(layer, caption_effects={**layer['caption_effects'], 'rotation': rotation})])[0]
                path = Path(root)/'pop.ass'
                write_caption_ass(path, words, value, width, height, 1.5)
                args = [os.environ['NODE_FFMPEG'], '-nostdin', '-v', 'error', '-f', 'lavfi',
                        '-i', f'color=c=black:s={width}x{height}:r=100:d=1.5', '-vf',
                        'format=rgba,ass=filename='+filter_path(path)+",select='eq(n\\,0)+eq(n\\,80)'",
                        '-fps_mode', 'passthrough', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-']
                result = subprocess.run(args, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr.decode('utf8', 'replace'))
                early, settled = np.frombuffer(result.stdout, np.uint8).reshape(2,height,width,3).astype(int)
                early_extent, early_width = measure(early)
                settled_extent, settled_width = measure(settled)
                self.assertGreater(settled_extent, 35)
                self.assertLess(early_extent, settled_extent*.5)
                self.assertLess(early_width, settled_width*.55)

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Set NODE_FFMPEG for native renderer check')
    def test_real_ffmpeg_retains_soft_colored_shadow_and_sharp_text(self):
        words = [dict(text='Božia',start=.2,end=2)]
        images = []
        with tempfile.TemporaryDirectory() as root:
            for radius in (0,18):
                layer = new_caption()
                layer.update(caption_preset='appear',caption_words=1,caption_per_line=1,
                    caption_random_size=False,font_min=90,font_max=90,width=95,height=90,
                    outline_width=0,color='#ffffff',shadow_enabled=True,shadow_color='#ff00ff',
                    shadow_opacity=100,shadow_x=0,shadow_y=80,shadow_blur=radius)
                layer = normalize_layers([layer])[0]
                path = Path(root)/'style.ass'
                write_caption_ass(path,words,layer,360,640,2.5)
                result = subprocess.run([os.environ['NODE_FFMPEG'],'-hide_banner','-loglevel','error',
                    '-f','lavfi','-i','color=c=black:s=360x640:r=24:d=2.5',
                    '-vf','format=rgba,ass=filename='+filter_path(path),'-ss','1',
                    '-frames:v','1','-f','image2pipe','-vcodec','png','-'],capture_output=True,timeout=20)
                self.assertEqual(result.returncode,0,result.stderr.decode('utf8','replace'))
                image = QtGui.QImage.fromData(result.stdout)
                self.assertFalse(image.isNull()); images.append(image)
        hard,soft = map(pixels,images)
        white = lambda p:min(p.red(),p.green(),p.blue())>240
        self.assertEqual(sum(map(white,hard)),sum(map(white,soft)))
        magenta = lambda p:p.red()>5 and p.blue()>5 and p.green()<5
        self.assertGreater(sum(map(magenta,soft)),sum(map(magenta,hard)))
