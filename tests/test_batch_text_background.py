"""Measured line backgrounds, asymmetric expansion and shared render parity."""
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.batch_text_video.layers import normalize_layers, DEFAULT_LAYERS
from app_plugins.builtin.batch_text_video.components import new_text_component
from app_plugins.builtin.batch_text_video.text_components import render_text_box
from app_plugins.builtin.batch_text_video.layout import _text_layout, ensure_fonts
from app_plugins.builtin.batch_text_video.text_background import text_rectangles, background_path, draw_background
from app_plugins.builtin.batch_text_video.scrolling_text import (
    new_scrolling_component, render_scroll_assets, render_scroll_preview, scroll_timing,
)
from app_plugins.builtin.batch_text_video.scroll_growing_background import GrowingBackground
from app_plugins.builtin.batch_text_video.store import fresh_state, Store
from app_plugins.builtin.batch_text_video.layer_ui import LayerPanel

FFMPEG = os.environ.get('NODE_FFMPEG','')


class TextBackgroundTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        ensure_fonts()

    def tearDown(self):
        for widget in self.app.topLevelWidgets():
            if isinstance(widget,LayerPanel): widget.deleteLater()
        self.app.sendPostedEvents(None,QtCore.QEvent.Type.DeferredDelete); self.app.processEvents()

    def layer(self,**values):
        layer = new_text_component()
        layer.update(id='text',text='MODLITBA, V KTOREJ ZLO\nSTRÁCA MOC PANE\nAmen. 🙏🌹',
            font='Open Sans',font_min=48,font_max=48,x=50,y=50,width=90,height=85,
            color='#00ffff',outline_width=0,vertical='center',background_enabled=True,
            background_color='#7f2732',background_opacity=100,background_radius=10,
            background_mode='text')
        layer.update(values)
        return normalize_layers([layer])[0]

    def groups(self,layer):
        return _text_layout(layer['text'],layer['font'],48,800,layer['align'],layer['line_spacing'],layer)[0]

    def test_each_line_tracks_actual_width_and_alignment_not_whole_frame(self):
        for align in ('left','center','right'):
            layer = self.layer(text='Dlhšia modlitba\nAmen.',align=align)
            rects = text_rectangles(self.groups(layer),10,20)
            self.assertEqual(len(rects),2); self.assertGreater(rects[0].width(),rects[1].width()*1.5)
            if align=='left': self.assertAlmostEqual(rects[0].left(),rects[1].left(),delta=1)
            elif align=='center': self.assertAlmostEqual(rects[0].center().x(),rects[1].center().x(),delta=1)
            else: self.assertAlmostEqual(rects[0].right(),rects[1].right(),delta=1)

    def test_unicode_and_empty_lines_have_measured_background_not_character_guesses(self):
        layer = self.layer(text='Á Ľ Š Ť Ž\n\n🙏🌹\n  ')
        self.assertEqual(len(text_rectangles(self.groups(layer),0,0)),2)

    def test_four_extensions_are_independent_and_do_not_reflow_or_resize_text(self):
        layer = self.layer(); groups = self.groups(layer)
        base = background_path(layer,groups,0,0,1,QtCore.QRectF(0,0,800,900)).boundingRect()
        expanded = {**layer,'background_extra_left':12,'background_extra_right':31,
                    'background_extra_top':5,'background_extra_bottom':19}
        rect = background_path(expanded,groups,0,0,1,QtCore.QRectF(0,0,800,900)).boundingRect()
        self.assertAlmostEqual(base.left()-rect.left(),12); self.assertAlmostEqual(rect.right()-base.right(),31)
        self.assertAlmostEqual(base.top()-rect.top(),5); self.assertAlmostEqual(rect.bottom()-base.bottom(),19)
        a,sa = render_text_box(layer,1080,1500); b,sb = render_text_box(expanded,1080,1500)
        self.assertEqual(sa,sb); self.assertNotEqual(a,b)
        text_only,_ = render_text_box({**layer,'background_enabled':False},1080,1500)
        for x in range(0,1080,3):
            for y in range(0,1500,3):
                pixel = text_only.pixelColor(x,y)
                if pixel.alpha()==255 and pixel.name()=='#00ffff':
                    self.assertEqual(a.pixelColor(x,y),b.pixelColor(x,y))

    def test_joining_and_opacity_do_not_darken_overlap_or_fill_blank_paragraph(self):
        layer = self.layer(text='Amen.\nAmen.',background_opacity=50,background_extra_top=10,background_extra_bottom=10)
        groups = self.groups(layer)
        image = QtGui.QImage(900,300,QtGui.QImage.Format.Format_ARGB32_Premultiplied); image.fill(0)
        painter = QtGui.QPainter(image)
        draw_background(painter,layer,groups,20,20,1,QtCore.QRectF(0,0,900,300)); painter.end()
        self.assertLessEqual(max(image.pixelColor(x,y).alpha() for x in range(0,900,3) for y in range(0,300,3)),128)
        layer = self.layer(text='Amen.\n\nAmen.',background_extra_top=6,background_extra_bottom=6)
        rects = text_rectangles(self.groups(layer),0,0)
        path = background_path(layer,self.groups(layer),0,0,1,QtCore.QRectF(0,0,800,900))
        middle = QtCore.QPointF(rects[0].center().x(),(rects[0].bottom()+rects[1].top())/2)
        self.assertFalse(path.contains(middle))

    def test_whole_group_background_wraps_all_text_with_one_expanded_box(self):
        layer = self.layer(text='A much longer first row\n\nShort', align='left', background_radius=4)
        groups = self.groups(layer)
        viewport = QtCore.QRectF(0,0,800,900)
        rows = text_rectangles(groups, 0, 0)
        self.assertEqual(len(rows), 2)
        between = QtCore.QPointF(rows[0].center().x(), (rows[0].bottom()+rows[1].top())/2)
        per_line = background_path(layer, groups, 0, 0, 1, viewport)
        grouped = dict(layer, background_mode='group', background_extra_left=12, background_extra_right=31,
                       background_extra_top=5, background_extra_bottom=19)
        whole = background_path(grouped, groups, 0, 0, 1, viewport)
        self.assertFalse(per_line.contains(between))
        self.assertTrue(whole.contains(between))
        bounds = whole.boundingRect()
        expected = rows[0].united(rows[1]).adjusted(-12,-5,31,19)
        self.assertEqual(bounds, expected)
        self.assertLess(bounds.width(), viewport.width())
        self.assertTrue(background_path(grouped, [], 0, 0, 1, viewport).isEmpty())

    def test_vertical_mode_follows_columns_and_supports_asymmetric_extents(self):
        from app_plugins.builtin.batch_text_video.vertical_text import text_layout
        layer = self.layer(text='主赐平安\n祷告',writing_mode='vertical_rl')
        groups,*_ = text_layout(layer['text'],layer['font'],48,800,900,layer['align'],layer['line_spacing'],layer)
        rects = text_rectangles(groups,0,0)
        self.assertEqual(len(rects),2); self.assertNotEqual(rects[0].height(),rects[1].height())
        before = background_path(layer,groups,0,0,1,QtCore.QRectF(0,0,800,900)).boundingRect()
        after = background_path({**layer,'background_extra_right':20},groups,0,0,1,QtCore.QRectF(0,0,800,900)).boundingRect()
        self.assertAlmostEqual(after.right()-before.right(),20)

    def test_old_box_background_pixels_are_preserved_and_can_expand(self):
        layer = self.layer(background_mode='box')
        old = {key:value for key,value in layer.items() if key not in {
            'background_mode','background_join_lines','background_extra_left','background_extra_right','background_extra_top','background_extra_bottom'}}
        before,_ = render_text_box(old,540,750); after,_ = render_text_box(layer,540,750)
        self.assertEqual(before,after)
        expanded,_ = render_text_box({**layer,'background_extra_left':40},540,750)
        self.assertNotEqual(expanded,after)

    def test_scroll_background_moves_with_text_and_extensions_leave_timing_unchanged(self):
        layer = self.layer(text='Amen.\nBožia láska\n'*10,text_animation='up',height=30)
        a = render_scroll_assets(layer,360,640)
        expanded = {**layer,'background_extra_left':12,'background_extra_top':30,'background_extra_bottom':20}
        b = render_scroll_assets(expanded,360,640)
        self.assertEqual(a['text_height'],b['text_height']); self.assertEqual(a['font_size'],b['font_size'])
        self.assertEqual(scroll_timing(layer,10,a['height'],a['text_height']),scroll_timing(expanded,10,b['height'],b['text_height']))
        self.assertGreater(b['strip'].height(),a['strip'].height())
        self.assertEqual(b['strip_top'],10)
        early,_ = render_scroll_preview(expanded,360,640,duration=10,time=0)
        middle,_ = render_scroll_preview(expanded,360,640,duration=10,time=5)
        self.assertNotEqual(early,middle)

    def test_ui_and_save_keep_mode_extensions_and_node_reuses_same_controls(self):
        with tempfile.TemporaryDirectory() as root:
            layer = self.layer(); panel = LayerPanel([layer],root); panel.select_layer_id('text')
            controls = panel.text_properties.controls
            self.assertEqual(controls['background_mode'].currentData(),'text')
            for side,n in (('left',12),('right',30),('top',6),('bottom',9)):
                controls['background_extra_'+side].setValue(n)
                self.assertEqual(panel.current()['background_extra_'+side],n)
            state = fresh_state(); state['settings']['layers'] = panel.values()
            store = Store(root); store.save(state,0)
            saved = next(item for item in store.load()['settings']['layers'] if item['id']=='text')
            self.assertEqual(saved['background_extra_right'],30)
            from app_plugins.builtin.batch_text_video.workflow_layer_ui import LayerNodeEditor
            editor = LayerNodeEditor({'layer':saved,'pool_mode':'rotate','offset':0},lambda _v:None)
            self.assertEqual(editor.panel.text_properties.controls['background_mode'].currentData(),'text')
            editor.deleteLater()

    def test_scroll_background_is_configured_only_in_appearance(self):
        self.assertEqual(new_scrolling_component()['background_mode'], 'text')
        legacy = self.layer(text_animation='up')
        legacy.pop('background_mode')
        self.assertEqual(normalize_layers([legacy])[0]['background_mode'], 'box')
        with tempfile.TemporaryDirectory() as root:
            panel = LayerPanel([dict(legacy, background_extra_right=31)], root)
            panel.select_layer_id('text')
            style = panel.text_properties.controls['background_mode']
            self.assertFalse(hasattr(panel.scroll_properties, 'background_mode'))
            self.assertEqual(style.currentText(), '固定在文字框')
            style.setCurrentIndex(style.findData('text'))
            self.assertEqual(style.currentData(), 'text')
            self.assertEqual(panel.current()['background_extra_right'], 31)
            style.setCurrentIndex(style.findData('growing_group'))
            self.assertEqual(style.currentText(), '增长整组底框')
            for side in ('top', 'bottom'):
                panel.text_properties.controls['background_extra_'+side].setValue(100)
                self.assertEqual(panel.current()['background_extra_'+side], 100)
            panel.scroll_properties.controls['scroll_start_offset'].setValue(15)
            self.assertEqual(panel.current()['background_mode'], 'growing_group')
            state = fresh_state()
            state['settings']['layers'] = panel.values()
            store = Store(root)
            store.save(state, 0)
            saved = next(layer for layer in store.load()['settings']['layers'] if layer['id'] == 'text')
            self.assertEqual(saved['background_mode'], 'growing_group')
            self.assertEqual((saved['background_extra_top'], saved['background_extra_bottom']), (100, 100))

    def test_scrolling_line_background_width_and_movement_in_preview(self):
        layer = self.layer(text='Much longer first row\nShort', align='left', height=60, text_animation='up',
                           scroll_start_anchor='first_top', scroll_start_offset=35, scroll_edge_fade=0,
                           background_extra_right=27, background_extra_bottom=8)
        initial, _ = render_scroll_preview(layer, 540, 540, duration=4., time=0)
        moving, _ = render_scroll_preview(layer, 540, 540, duration=4., time=.4)
        box, _ = render_scroll_preview(dict(layer, background_mode='box'), 540, 540, duration=4., time=.4)

        def bands(image):
            marked = []
            for y in range(540):
                pixels = [x for x in range(540) if image.pixelColor(x, y).name() == '#7f2732']
                if pixels:
                    marked.append((y, max(pixels)))
            return marked

        before, after = bands(initial), bands(moving)
        self.assertGreater(before[0][0], after[0][0]+15)
        self.assertGreater(max(end for _, end in before), before[-5][1]+50)
        self.assertGreater(max(end for _, end in bands(box)), max(end for _, end in before)+80)

    def test_growing_box_rebuilds_both_edges_from_visible_rows(self):
        layer = self.layer(background_mode='growing_group', background_radius=12)
        rows = [QtCore.QRectF(40, 40, 100, 40), QtCore.QRectF(60, 120, 60, 35)]
        box = GrowingBackground(layer, rows, 200, 100, 1.)
        bottom, top = box.rect_at(50), box.rect_at(-65)
        self.assertEqual(bottom, (40, 90, 140, 100))
        self.assertEqual(top, (40, 0, 140, 90))
        # Continuous text envelope keeps both width and top/bottom edges stable across blank-line gaps.
        self.assertEqual(box.rect_at(-90), (40, 0, 140, 65))
        self.assertIsNone(box.rect_at(65))
        self.assertIsNone(box.rect_at(-160))
        self.assertFalse(box.path(bottom).contains(QtCore.QPointF(40.2, 99.8)))
        self.assertFalse(box.path(top).contains(QtCore.QPointF(40.2, .2)))

    def test_growing_box_expands_from_the_visible_part_of_the_text(self):
        layer = self.layer(background_mode='growing_group', background_extra_top=100,
                           background_extra_bottom=100, background_extra_left=30,
                           background_extra_right=60)
        box = GrowingBackground(layer, [QtCore.QRectF(-5, 40, 210, 30)], 200, 100, .5)
        self.assertEqual(box.rect_at(-60), (-15, -50, 230, 60))
        self.assertEqual(box.rect_at(50), (-15, 40, 230, 150))
        self.assertIsNone(box.rect_at(-70))
        self.assertIsNone(box.rect_at(60))

    def test_growth_timeline_matches_sampled_positions_in_both_directions(self):
        box = GrowingBackground(self.layer(), [QtCore.QRectF(12, 10, 55, 44)], 90, 100, 1.)
        for first, last, stop in ((170., -205., -10.), (-205., 170., 46.),
                                  (-24., -205., -24.), (-55., -205., -55.), (80., 170., 80.)):
            timing = (.2, .8, first, last)
            intervals = list(box.intervals(timing, 1., 120., None))
            compiled = {frame: bounds for start, end, bounds in intervals for frame in range(start, end)}
            for frame in range(120):
                fraction = min(1., max(0., (frame/120-.2)/.6))
                y = first+(last-first)*fraction
                if abs(y-round(y)) > 1e-6:
                    held = max(y, stop) if last < first else min(y, stop)
                    self.assertEqual(compiled.get(frame), box.rect_at(held), (first, last, frame))

    def test_growth_never_shrinks_as_successive_rows_scroll_out(self):
        layer = self.layer(background_mode='growing_group', background_extra_top=100,
                           background_extra_bottom=100)
        rows = [QtCore.QRectF(x, y, w, 20.5) for x, y, w in
                ((10, 4.5, 120), (40, 30, 75), (18, 60, 100), (28, 130.75, 106))]
        box = GrowingBackground(layer, rows, 160, 100, .5)
        for first, last in ((112., -160.), (-160., 112.)):
            with self.subTest(first=first, last=last):
                intervals = list(box.intervals((0., .9, first, last), 1., 120., None))
                heights = [bounds[3]-bounds[1] for _, _, bounds in intervals]
                self.assertEqual(heights, sorted(heights))
                self.assertEqual(intervals[-1][1], 120)
                self.assertGreater(intervals[-1][1]-intervals[-1][0], 20)

    def test_growth_precomputes_full_width_and_bridges_blank_line_gaps(self):
        layer = self.layer(background_mode='growing_group')
        rows = [QtCore.QRectF(45, 0, 20, 10), QtCore.QRectF(10, 125, 100, 30)]
        box = GrowingBackground(layer, rows, 160, 100, 1.)
        intervals = box.intervals((0., 1., 40., -160.), 1., 100., None)
        compiled = {frame: bounds for start, end, bounds in intervals for frame in range(start, end)}
        self.assertEqual(compiled[32], (10, 0, 110, 100))
        self.assertEqual(compiled[60], (10, 0, 110, 100))
        self.assertEqual(compiled[99], compiled[60])

    def test_invalid_values_are_rejected_before_rendering(self):
        for change in ({'background_mode':'bad'},{'background_mode':[]},{'background_extra_left':float('nan')},
                       {'background_extra_top':-1},{'background_extra_right':301},{'background_join_lines':'true'}):
            with self.subTest(change=change),self.assertRaises(ValueError): self.layer(**change)


@unittest.skipUnless(FFMPEG and Path(FFMPEG).is_file(),'FFmpeg not configured')
class TextBackgroundMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([]); ensure_fonts()

    def test_growth_export_matches_rounded_preview_at_both_edges(self):
        from app_plugins.builtin.batch_text_video.engine import render_static_text
        from app_plugins.builtin.batch_text_video.scrolling_text import scroll_position

        with tempfile.TemporaryDirectory() as root:
            width, height, fps = 300, 300, 120
            source = Path(root)/'black.mp4'
            def ffmpeg(*args):
                command = [FFMPEG, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', *map(str, args)]
                return subprocess.run(command, check=True, capture_output=True, timeout=45).stdout
            ffmpeg('-f','lavfi','-i',f'color=c=black:s={width}x{height}:r={fps}:d=1','-c:v','libx264',source)
            layer = TextBackgroundTests.layer(self, text='Much longer line\nShort', align='left',
                x=48, y=48, width=80, height=58, font_max=110, text_animation='up',
                scroll_start_anchor='outside', scroll_end_anchor='outside', scroll_edge_fade=0,
                background_mode='growing_group', background_radius=50, background_color='#f03815',
                background_extra_left=35, background_extra_right=30, background_extra_top=100,
                background_extra_bottom=100)
            assets = render_scroll_assets(layer,width,height)
            viewport = render_scroll_assets(dict(layer, background_extra_top=0, background_extra_bottom=0),
                                            width, height)['growing_background']
            state = fresh_state()
            state['settings'].update(ffmpeg_path=FFMPEG, video_encoder='cpu', aspect='source', music_enabled=False,
                darkness=0, layers=normalize_layers([layer]+[dict(item,enabled=False) for item in DEFAULT_LAYERS]))
            output, _ = render_static_text(dict(id='job', path=str(source), title='', body='', task_dir=root,
                                                  name='growth-check'), state, root)

            def bounds_of_red(rgb):
                z, x = np.nonzero((rgb[...,0]>140) & (rgb[...,1]<105) & (rgb[...,2]<80))
                return (int(x.min()),int(z.min()),int(x.max()),int(z.max())) if x.size else None

            edges = {}
            for frame in range(fps):
                t = frame/fps
                y = scroll_position(layer, 1., assets['height'], assets['text_height'], t,
                                    line_bounds=assets['line_bounds'])
                rect = viewport.rect_at(y)
                if rect and 13 < rect[3]-rect[1] < 35:
                    if rect[3] == assets['height']:
                        edges.setdefault('bottom', frame)
                    if rect[1] == 0:
                        edges.setdefault('top', frame)
            self.assertEqual(set(edges), {'top','bottom'})
            edges['after_text'] = fps-1
            exported = {}
            for edge, frame in edges.items():
                with self.subTest(edge=edge):
                    t = frame/fps
                    preview, _ = render_scroll_preview(layer, width, height, duration=1., time=t)
                    rgb = preview.convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
                    expected = bounds_of_red(np.frombuffer(rgb.constBits(), np.uint8).reshape(height,width,4))
                    raw = ffmpeg('-i',output,'-vf',f'select=eq(n\\,{frame})','-frames:v','1',
                                 '-pix_fmt','rgb24','-f','rawvideo','pipe:1')
                    actual = np.frombuffer(raw,np.uint8).reshape(height,width,3)
                    actual_bounds = bounds_of_red(actual)
                    self.assertIsNotNone(expected)
                    self.assertIsNotNone(actual_bounds)
                    exported[edge] = actual_bounds
                    for a, b in zip(actual_bounds, expected):
                        self.assertAlmostEqual(a,b,delta=3)
                    x, top, _, bottom = actual_bounds
                    padding = 100*width/1080
                    if edge != 'bottom':
                        self.assertAlmostEqual(assets['y']-top, padding, delta=2)
                    else:
                        self.assertAlmostEqual(bottom-(assets['y']+assets['height']), padding, delta=2)
                    self.assertLess(actual[(bottom if edge=='bottom' else top),x,0], 140)
                    if edge == 'after_text':
                        self.assertFalse(np.any(np.all(actual > 220, axis=-1)))
            self.assertIn('after_text', exported)
            for held, start in zip(exported['after_text'], exported['top']):
                self.assertAlmostEqual(held, start, delta=2)

    def test_real_preview_export_and_scroll_use_the_same_background(self):
        from app_plugins.builtin.batch_text_video.engine import render_static_text
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'source.mp4'
            result = subprocess.run([FFMPEG,'-nostdin','-hide_banner','-loglevel','error','-y','-f','lavfi','-i',
                'color=c=0x304050:s=160x284:r=10:d=1','-c:v','libx264',str(path)],capture_output=True,timeout=30,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(result.returncode,0)
            layer = TextBackgroundTests.layer(self,background_extra_left=12,background_extra_right=12,
                                             background_extra_top=6,background_extra_bottom=6)
            state = fresh_state(); state['settings'].update(ffmpeg_path=FFMPEG,music_enabled=False,darkness=0,
                layers=normalize_layers([layer]+[dict(item,enabled=False) for item in DEFAULT_LAYERS]))
            job = {'id':'job','path':str(path),'title':'','body':'','task_dir':root,'name':'final'}; state['jobs']=[job]
            for animation, mode in (('none','text'), ('up','text'), ('up','group'), ('up','growing_group')):
                state['settings']['layers'][0].update(text_animation=animation, background_mode=mode)
                if animation=='up': state['settings']['layers'][0]['scroll_start_offset']=-25
                if mode in ('group', 'growing_group'):
                    state['settings']['layers'][0].update(scroll_start_anchor='first_top', scroll_start_offset=25,
                                                         scroll_edge_fade=0)
                final,_ = render_static_text({**job,'name':f'final-{animation}-{mode}'},state,root)
                played,_ = render_static_text({**job,'name':f'preview-{animation}-{mode}'},state,root,preview=True)
                frames = []
                for source in (final,played):
                    result = subprocess.run([FFMPEG,'-nostdin','-hide_banner','-loglevel','error','-i',str(source),
                        '-vf','scale=540:960:flags=lanczos','-frames:v','1','-f','rawvideo','-pix_fmt','rgb24','pipe:1'],
                        capture_output=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    self.assertEqual(result.returncode,0,result.stderr.decode('utf8','replace'))
                    frames.append(np.frombuffer(result.stdout,np.uint8).astype(float))
                self.assertLess(np.abs(frames[0]-frames[1]).mean(),3)
                if mode in ('group', 'growing_group'):
                    def top_of_box(frame):
                        pixels = frame.reshape(960,540,3)
                        red = (pixels[...,0] > 103) & (pixels[...,1] < 76) & (pixels[...,2] < 90)
                        rows = np.flatnonzero(red.sum(axis=1) > 15)
                        self.assertGreater(len(rows), 5)
                        return rows[0]
                    def at(time):
                        later = subprocess.run([FFMPEG,'-nostdin','-hide_banner','-loglevel','error','-ss',str(time),
                            '-i',str(final),'-vf','scale=540:960:flags=lanczos','-frames:v','1',
                            '-f','rawvideo','-pix_fmt','rgb24','pipe:1'], check=True, capture_output=True, timeout=30)
                        return np.frombuffer(later.stdout,np.uint8)
                    self.assertGreater(top_of_box(frames[0])-top_of_box(at(.3)), 15)
                    self.assertFalse(np.array_equal(at(.3), at(.8)))
