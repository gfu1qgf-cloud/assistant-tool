import copy
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from qt_compat import QtCore, QtGui, QtWidgets
from app_plugins.builtin.batch_text_video.component_inspector import ComponentInspector
from app_plugins.builtin.batch_text_video.engine import render_static_text
from app_plugins.builtin.batch_text_video.layout import ensure_fonts, render_preview_overlay
from app_plugins.builtin.batch_text_video.layers import DEFAULT_LAYERS, normalize_layers
from app_plugins.builtin.batch_text_video.scroll_follow import FirstRowMotion, KEY
from app_plugins.builtin.batch_text_video.scrolling_text import new_scrolling_component
from app_plugins.builtin.batch_text_video.store import Store, fresh_state
from app_plugins.builtin.batch_text_video.visual_media import preview_planes

FFMPEG = os.environ.get('NODE_FFMPEG', '')


class ScrollFollowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        ensure_fonts()

    def fixture(self, directory, *, timed=False):
        image = QtGui.QImage(24, 24, QtGui.QImage.Format.Format_RGB32)
        image.fill(QtGui.QColor('#ff2020'))
        path = Path(directory) / 'marker.png'
        self.assertTrue(image.save(str(path)))
        marker = dict(id='marker', name='红色标记', kind='image', path=str(path),
                      x=79, y=72, width=10, height=10)
        if timed:
            marker.update(show_start=.2, show_end=3.9, blend_mode='screen')
        scroll = new_scrolling_component()
        scroll.update(text='A short line\nSecond\nThird\nFourth\nFifth', font_max=72,
                      width=56, height=60, x=33, y=38, scroll_edge_fade=4, show_end=-.1,
                      scroll_follow_target='marker')
        state = fresh_state()
        state['settings'].update(ffmpeg_path=FFMPEG, aspect='source', darkness=0, music_enabled=False,
                                 overwrite=True, video_encoder='cpu', output_dir=str(directory))
        state['settings']['layers'] = normalize_layers([marker, scroll] + [dict(x, enabled=False) for x in DEFAULT_LAYERS])
        return state, marker, scroll

    def test_position_stops_at_clip_boundary_and_respects_delays(self):
        source = FirstRowMotion((1., 5.), (0., 4., 40., -80.), (0., 20.), 100, 0, 1.)
        self.assertEqual([source.offset_at(t) for t in (0, 1, 2, 3, 4, 5, 7)], [0, 0, -30, -60, -60, -60, -60])
        source = FirstRowMotion((0., 4.), (0., 4., 140., -100.), (0., 20.), 100, 0, 1.)
        self.assertEqual([source.offset_at(t) for t in (0, .5, 1, 4, 8)], [0, 0, -20, -120, -120])

    def test_project_property_selection_persists_without_owning_target_geometry(self):
        with TemporaryDirectory() as directory:
            state, marker, scroll = self.fixture(directory)
            inspector = ComponentInspector()
            self.addCleanup(inspector.deleteLater)
            layer = next(x for x in state['settings']['layers'] if x['id'] == scroll['id'])
            found = []
            inspector.edited.connect(lambda identifier, patch: found.append((identifier, patch)))
            inspector.show_layer(layer, QtCore.QSize(360, 480), state, 'percent')
            control = inspector.active.scroll_properties.follow
            self.assertFalse(control.isHidden())
            self.assertEqual(control.currentData(), marker['id'])
            self.assertEqual(control.findData(layer['id']), -1)
            self.assertEqual(found, [])
            control.setCurrentIndex(control.findData(''))
            self.assertEqual(found[-1][1][KEY], '')
            control.setCurrentIndex(control.findData(marker['id']))
            layer.update(found[-1][1])
            store = Store(Path(directory) / 'project')
            store.save(state, 0)
            saved = {item['id']: item for item in store.load()['settings']['layers']}
            self.assertEqual(saved[layer['id']][KEY], marker['id'])
            self.assertEqual(saved[marker['id']]['y'], marker['y'])

    def marker(self, image):
        hits = [(x, y) for y in range(100, image.height()) for x in range(image.width() // 2, image.width())
                if (c := image.pixelColor(x, y)).red() > 175 and c.green() < 80 and c.blue() < 80]
        self.assertTrue(hits, 'The marker should remain visible after the first row exits.')
        return tuple(sum(c) / len(hits) for c in zip(*hits))

    def ffmpeg(self, *args):
        result = subprocess.run([FFMPEG, '-y', '-nostdin', '-hide_banner', '-loglevel', 'error', *map(str, args)],
                                capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf8', 'replace'))
        return result.stdout

    @unittest.skipUnless(FFMPEG, 'Explicit FFmpeg required')
    def test_design_playback_and_export_move_then_hold_for_both_layer_paths(self):
        with TemporaryDirectory() as directory:
            background = Path(directory) / 'background.mp4'
            self.ffmpeg('-f', 'lavfi', '-i', 'color=c=black:s=360x480:r=20:d=4', '-c:v', 'libx264', background)
            for timed in (False, True):
                with self.subTest(timed=timed):
                    state, _, _ = self.fixture(directory, timed=timed)
                    original = copy.deepcopy(state)
                    job = dict(id='job', name='export', path=str(background), title='', body='', task_dir=directory)
                    play, _ = render_static_text(dict(job, name='playback'), state, directory, preview=True)
                    output, _ = render_static_text(job, state, directory)
                    positions = []
                    for t in (.3, .8, 2.5, 3.6):
                        settings = dict(state['settings'], _editor_timing={'duration': 4., 'time': t})
                        if timed:
                            planes = preview_planes('', '', 360, 480, settings, None)
                            design = next(image for mode, image in planes if mode == 'screen')
                        else:
                            design, _ = render_preview_overlay('', '', 360, 480, settings)
                        reference = self.marker(design)
                        positions.append(reference)
                        for path in (play, output):
                            frame = QtGui.QImage.fromData(self.ffmpeg('-ss', t, '-i', path, '-frames:v', 1,
                                                                      '-f', 'image2pipe', '-c:v', 'png', '-'))
                            actual = self.marker(frame)
                            self.assertAlmostEqual(actual[0], reference[0], delta=2)
                            self.assertAlmostEqual(actual[1], reference[1], delta=2)
                    self.assertGreater(positions[0][1], positions[1][1])
                    self.assertEqual(positions[2], positions[3])
                    self.assertEqual(state, original)
