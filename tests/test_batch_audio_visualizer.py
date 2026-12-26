import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from qt_compat import QtGui, QtWidgets
from app_plugins.builtin.batch_text_video import engine, render_assignment
from app_plugins.builtin.batch_text_video.audio_visualizer import KIND, STYLES, new_visualizer
from app_plugins.builtin.batch_text_video.audio_visualizer_atmosphere import AFTERGLOW, BUFFER, COLORS, PARTICLES
from app_plugins.builtin.batch_text_video import audio_visualizer_particles as particle_styles
from app_plugins.builtin.batch_text_video import audio_visualizer_perspective as perspective
from app_plugins.builtin.batch_text_video.audio_visualizer_spectrum import GRID, RIBBON, RINGS
from app_plugins.builtin.batch_text_video.audio_visualizer_soft_bars import STYLE as BAR_STYLE
from app_plugins.builtin.batch_text_video.components import commit_sequences, resolve_sources
from app_plugins.builtin.batch_text_video.layer_ui import LayerPanel
from app_plugins.builtin.batch_text_video.layers import componentize_layers
from app_plugins.builtin.batch_text_video.layout import render_overlay
from app_plugins.builtin.batch_text_video.playback import PlaybackWorker, preview_key
from app_plugins.builtin.batch_text_video.pools import bind_pool_layers
from app_plugins.builtin.batch_text_video.store import Store, fresh_state

FFMPEG = os.environ.get('NODE_FFMPEG', '')
SIZE = (320, 180)


def layer_settings(state, *values):
    state['settings']['layers'] = componentize_layers(list(values), state['settings'])
    return state['settings']['layers']


def media_item(identifier, path):
    return {'id': identifier, 'path': str(path), 'name': Path(path).name}


class AudioVisualizerModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_layers_menu_inspector_properties_and_design_overlay(self):
        state = fresh_state()
        state['resource_pools'] = [{'id': 'spoken', 'name': '人声素材', 'kind': 'voice', 'items': []},
                                   {'id': 'photos', 'name': '图片素材', 'kind': 'visual', 'items': []}]
        panel = LayerPanel([], '.', settings=state['settings'])
        self.addCleanup(panel.deleteLater)
        panel.set_pool_state(state)
        action = next(action for action in panel.add_button.menu().actions() if action.text() == '添加音频可视化')
        action.trigger()
        editor = panel.editor.audio_visualizer_properties
        self.assertEqual(panel.current()['kind'], KIND)
        self.assertEqual(editor.source.currentData(), 'voice')
        self.assertEqual(editor.style.currentData(), BAR_STYLE)
        editor.bar_controls['visualizer_bar_count'][0].setValue(40)
        self.assertEqual(panel.current()['visualizer_bar_count'], 40)
        editor.bar_controls['visualizer_bar_radius'][0].setValue(73)
        editor.bar_controls['visualizer_bar_attack'][0].setValue(54)
        editor.bar_controls['visualizer_bar_smooth'][0].setValue(5)
        editor.source.setCurrentIndex(editor.source.findData('pool'))
        self.assertGreaterEqual(editor.pool.findData('spoken'), 0)
        self.assertEqual(editor.pool.findData('photos'), -1)
        self.assertGreaterEqual(editor.pool.findData('shared:music'), 0)
        editor.pool.setCurrentIndex(editor.pool.findData('spoken'))
        editor.style.setCurrentIndex(editor.style.findData('spectrum'))
        self.assertTrue(editor.bar_controls['visualizer_bar_count'][0].isHidden())
        editor.style.setCurrentIndex(editor.style.findData(BAR_STYLE))
        self.assertEqual(editor.bar_controls['visualizer_bar_radius'][0].value(), 73)
        self.assertEqual(editor.bar_controls['visualizer_bar_attack'][0].value(), 54)
        self.assertEqual(editor.bar_controls['visualizer_bar_smooth'][0].value(), 5)
        editor.style.setCurrentIndex(editor.style.findData('spectrum'))
        editor.opacity.setValue(72.)
        editor.gain.setValue(225.)
        panel.editor.geometry_editor.rotation.setValue(12.)
        state['settings'].update(layers=panel.values(), darkness=0)
        visualizer = next(item for item in state['settings']['layers'] if item['kind'] == KIND)
        self.assertEqual((visualizer['pool_id'], visualizer['visualizer_style'], visualizer['opacity'],
                          visualizer['visualizer_gain'], visualizer['layer_rotation']), ('spoken', 'spectrum', 72., 225., 12.))
        image, _ = render_overlay('', '', *SIZE, state['settings'])
        self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
        self.assertTrue(any(image.pixelColor(x, y).alpha() for y in range(110, 173) for x in range(30, 290)))
        panel.remove_button.click()
        self.assertFalse(any(item['kind'] == KIND for item in panel.values()))

    def test_pool_rotation_keeps_preview_read_only_and_retry_uses_frozen_file(self):
        state = fresh_state()
        pool = {'id': 'spoken', 'name': '口播音频', 'kind': 'voice', 'next_id': '',
                'items': [media_item('a', 'one.wav'), media_item('b', 'two.wav')]}
        state['resource_pools'] = [pool]
        layer = dict(new_visualizer(), source='pool', pool_id='spoken')
        layer_settings(state, layer)
        state['settings']['layers'] = bind_pool_layers(state['settings']['layers'], state)
        original = copy.deepcopy(state)
        first, plan = resolve_sources(state['settings']['layers'])
        self.assertEqual(first[0]['path'], 'one.wav')
        assignment = render_assignment.capture({'path': ''}, state, first, None, '')
        self.assertEqual(assignment['sources'][layer['id']], {'field': 'path', 'value': 'one.wav'})
        self.assertEqual(state, original)
        state['settings']['layers'] = commit_sequences(state['settings']['layers'], plan)
        second, _ = resolve_sources(state['settings']['layers'])
        self.assertEqual(second[0]['path'], 'two.wav')
        _, retry = render_assignment.apply({'render_assignment': assignment}, state)
        self.assertEqual(retry['settings']['layers'][0]['source'], 'fixed')
        self.assertEqual(retry['settings']['layers'][0]['path'], 'one.wav')
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / 'private')
            saved = store.save(state, 0)
            loaded = store.load()
            self.assertEqual(saved['settings']['layers'][0], loaded['settings']['layers'][0])

    def test_shaped_spectrum_controls_are_independent_of_style_switching(self):
        panel = LayerPanel([], '.', settings=fresh_state()['settings'])
        self.addCleanup(panel.deleteLater)
        panel.add_audio_visualizer()
        editor = panel.editor.audio_visualizer_properties
        editor.style.setCurrentIndex(editor.style.findData(RIBBON))
        fields = editor.spectrum_controls
        fields['visualizer_spectrum_hue'][0].setValue(-42)
        fields['visualizer_spectrum_line'][0].setValue(6)
        self.assertTrue(fields['visualizer_spectrum_rows'][0].isHidden())
        editor.bar_controls['visualizer_bar_attack'][0].setValue(61)
        editor.style.setCurrentIndex(editor.style.findData(GRID))
        fields['visualizer_spectrum_rows'][0].setValue(15)
        self.assertTrue(fields['visualizer_spectrum_line'][0].isHidden())
        editor.style.setCurrentIndex(editor.style.findData(RINGS))
        self.assertEqual(panel.current()['height'], 46)
        self.assertFalse(editor.bar_controls['visualizer_bar_gap'][0].isHidden())
        editor.style.setCurrentIndex(editor.style.findData(RIBBON))
        self.assertEqual(panel.current()['height'], 14)
        self.assertEqual([panel.current()[key] for key in
            ('visualizer_spectrum_hue', 'visualizer_spectrum_line',
             'visualizer_spectrum_rows', 'visualizer_bar_attack')], [-42, 6, 15, 61])
        image, _ = render_overlay('', '', *SIZE, dict(fresh_state()['settings'], layers=panel.values(), darkness=0))
        self.assertTrue(any(image.pixelColor(x, 145).alpha() for x in range(40, 270)))

    def test_atmosphere_settings_survive_style_changes_and_keep_custom_geometry_and_color(self):
        state = fresh_state()
        panel = LayerPanel([], '.', settings=state['settings'])
        self.addCleanup(panel.deleteLater)
        panel.add_audio_visualizer()
        editor = panel.editor.audio_visualizer_properties
        editor.style.setCurrentIndex(editor.style.findData(AFTERGLOW))
        self.assertEqual(panel.current()['visualizer_color'], '#ffbd77')
        self.assertEqual((panel.current()['width'], panel.current()['height']), (100, 100))
        controls = editor.atmosphere_controls
        controls['visualizer_atmosphere_strength'][0].setValue(125)
        controls['visualizer_atmosphere_speed'][0].setValue(180)
        controls['visualizer_atmosphere_trail'][0].setValue(1.45)
        self.assertEqual(controls[BUFFER][0].value(), .28)
        controls[BUFFER][0].setValue(.64)
        panel.editor.geometry_editor.properties['height'].setValue(61)
        editor.color.setText('#b684e7')
        editor.edit()
        editor.style.setCurrentIndex(editor.style.findData(PARTICLES))
        layer = panel.current()
        self.assertEqual((layer['height'], layer['visualizer_color']), (61, '#b684e7'))
        self.assertEqual([layer[field] for field in controls if field not in particle_styles.FIELDS],
                         [125, 180, 1.45, .64])
        editor.style.setCurrentIndex(editor.style.findData(BAR_STYLE))
        self.assertTrue(controls['visualizer_atmosphere_trail'][0].isHidden())
        editor.style.setCurrentIndex(editor.style.findData(AFTERGLOW))
        self.assertEqual(controls['visualizer_atmosphere_trail'][0].value(), 1.45)
        self.assertEqual(controls[BUFFER][0].value(), .64)
        state['settings'].update(layers=panel.values(), darkness=0)
        image, _ = render_overlay('', '', *SIZE, state['settings'])
        self.assertTrue(any(image.pixelColor(6, y).alpha() > 55 for y in range(50, 131)))

    def test_particle_controls_round_trip_across_styles_and_saved_projects(self):
        state = fresh_state()
        panel = LayerPanel([], '.', settings=state['settings'])
        self.addCleanup(panel.deleteLater)
        panel.add_audio_visualizer()
        editor = panel.editor.audio_visualizer_properties
        editor.style.setCurrentIndex(editor.style.findData(particle_styles.STREAM))
        self.assertEqual(panel.current()['visualizer_color'], particle_styles.COLORS[particle_styles.STREAM])
        values = dict(zip((particle_styles.SIZE, particle_styles.DENSITY, *particle_styles.BANDS, BUFFER),
                          (142, 82, 60, 115, 0, .46)))
        for field, value in values.items():
            editor.atmosphere_controls[field][0].setValue(value)
        editor.color.setText('#ded4a6')
        editor.edit()
        editor.style.setCurrentIndex(editor.style.findData(AFTERGLOW))
        self.assertTrue(editor.atmosphere_controls[particle_styles.SIZE][0].isHidden())
        self.assertFalse(editor.atmosphere_controls[BUFFER][0].isHidden())
        editor.style.setCurrentIndex(editor.style.findData(particle_styles.SPHERE))
        self.assertFalse(editor.atmosphere_controls[particle_styles.SIZE][0].isHidden())
        state['settings']['layers'] = panel.values()
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / 'private')
            store.save(state, 0)
            layer = next(layer for layer in store.load()['settings']['layers'] if layer['kind'] == KIND)
        self.assertEqual(layer['visualizer_color'], '#ded4a6')
        self.assertEqual({key: layer[key] for key in values}, values)
        image = particle_styles.poster(layer)
        self.assertFalse(image.isNull())
        self.assertEqual(image.pixelColor(0, 0).alpha(), 0)

    def test_particle_density_and_radius_change_the_static_texture(self):
        style = particle_styles.STREAM
        sparse = particle_styles.dot_mask(style, 0, 256, 256, 50, 100)
        dense = particle_styles.dot_mask(style, 0, 256, 256, 150, 100)
        wide = particle_styles.dot_mask(style, 0, 256, 256, 50, 240)
        self.assertGreater(np.count_nonzero(dense > 24), np.count_nonzero(sparse > 24) * 2)
        self.assertGreater(np.count_nonzero(wide > 24), np.count_nonzero(sparse > 24) * 2)

    def test_perspective_controls_round_trip_and_stay_with_the_layer(self):
        state = fresh_state()
        panel = LayerPanel([], '.', settings=state['settings'])
        self.addCleanup(panel.deleteLater)
        panel.add_audio_visualizer()
        editor = panel.editor.audio_visualizer_properties
        editor.style.setCurrentIndex(editor.style.findData(perspective.STYLE))
        self.assertEqual(panel.current()['width'], 88)
        self.assertEqual(panel.current()[perspective.CROP], 100)
        self.assertEqual(panel.current()[perspective.BEND], 25)
        self.assertEqual(panel.current()[perspective.SEAM], 50)
        self.assertEqual(editor.perspective_controls[perspective.BEND][1].text(), '弯曲程度')
        self.assertNotIn(perspective.LEGACY_WIDTH, editor.perspective_controls)
        self.assertEqual(editor.seam_mode.currentData(), perspective.FIXED)
        self.assertFalse(editor.perspective_controls[perspective.PERIOD][0].isHidden())
        editor.seam_mode.setCurrentIndex(editor.seam_mode.findData(perspective.SWEEP))
        self.assertFalse(editor.perspective_controls[perspective.PERIOD][0].isHidden())
        editor.flow_direction.setCurrentIndex(editor.flow_direction.findData(perspective.RIGHT))
        values = {perspective.CROP: 28, perspective.BEND: 39, perspective.SEAM: 36, perspective.PERIOD: 1.6,
                  perspective.DIVIDER: 35, perspective.GUIDE: 0}
        for field, value in values.items():
            editor.perspective_controls[field][0].setValue(value)
        editor.style.setCurrentIndex(editor.style.findData(GRID))
        self.assertTrue(editor.seam_mode.isHidden())
        self.assertTrue(editor.flow_direction.isHidden())
        editor.style.setCurrentIndex(editor.style.findData(perspective.STYLE))
        state['settings']['layers'] = panel.values()
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder)/'private')
            store.save(state, 0)
            layer = next(layer for layer in store.load()['settings']['layers'] if layer['kind'] == KIND)
        self.assertEqual(layer[perspective.MODE], perspective.SWEEP)
        self.assertEqual(layer[perspective.DIRECTION], perspective.RIGHT)
        self.assertEqual({key: layer[key] for key in values}, values)
        self.assertFalse(perspective.poster(layer).isNull())

    def test_perspective_curvature_changes_only_the_baseline(self):
        config = dict(new_visualizer(), visualizer_style=perspective.STYLE, **{perspective.BEND: 55})
        layer = next(layer for layer in componentize_layers([config], fresh_state()['settings'])
                     if layer['kind'] == KIND)
        wide = perspective._geometry(layer, 400, 200)
        flatter = perspective._geometry(dict(layer, **{perspective.BEND: 25}), 400, 200)
        narrow = perspective._geometry(layer, 280, 200)
        self.assertGreater(wide[3](wide[2])[1], flatter[3](flatter[2])[1])
        self.assertEqual(wide[3](0.)[:2], flatter[3](0.)[:2])
        self.assertAlmostEqual(wide[3](wide[2])[0], 200, places=2)
        self.assertAlmostEqual(wide[3](wide[2])[1], narrow[3](narrow[2])[1], places=2)
        self.assertGreater(wide[3](0.)[0], narrow[3](0.)[0])
        bars = list(perspective._bars(layer, 200, wide))
        shallow_bars = list(perspective._bars(layer, 200, flatter))
        self.assertEqual([(bar[1], bar[4:]) for bar in bars], [(bar[1], bar[4:]) for bar in shallow_bars])
        cut, _ = perspective._maps(layer, 400, 200)
        full, _ = perspective._maps(dict(layer, **{perspective.CROP: 0}), 400, 200)
        partly, _ = perspective._maps(dict(layer, **{perspective.CROP: 63}), 400, 200)
        self.assertEqual(cut.shape, (200, 400))
        self.assertEqual(full.shape, (400, 400))
        self.assertGreater(np.count_nonzero(full[:200] != 65535), np.count_nonzero(partly[:200] != 65535))
        self.assertGreater(np.count_nonzero(partly[:200] != 65535), 0)
        phases = set(np.unique(cut)) - {65535}
        self.assertLess(min(phases), 8)
        self.assertIn(perspective.STRIP_WIDTH, phases)
        self.assertGreater(len(phases), 180)
        flat = dict(layer, **{perspective.BEND: 0, perspective.CROP: 0})
        xmap, ymap = perspective._maps(flat, 400, 200)
        rails = (xmap < perspective.STRIP_WIDTH) & (ymap == perspective.ROWS-1)
        self.assertEqual(xmap.shape, (200, 400))
        self.assertEqual(np.nonzero(rails.any(axis=1))[0].tolist(), [152])
        tiny, _ = perspective._maps(layer, 2, 2)
        self.assertEqual(tiny.shape, (2, 2))

    def test_perspective_old_ellipse_width_is_folded_into_transform_once(self):
        config = dict(new_visualizer(), visualizer_style=perspective.STYLE,
                      width=88, height=32, **{perspective.LEGACY_WIDTH: 80, perspective.BEND: 55})
        state = fresh_state()
        for _ in range(2):
            config = next(layer for layer in componentize_layers([config], state['settings'])
                          if layer['kind'] == KIND)
            self.assertAlmostEqual(config['width'], 70.4)
            self.assertEqual(config['height'], 32)
            self.assertEqual(config[perspective.BEND], 55)
            self.assertNotIn(perspective.LEGACY_WIDTH, config)
        from app_plugins.builtin.batch_text_video.audio_visualizer import box
        normal = box(config, 1000, 600)
        expanded = box(dict(config, width=100), 1000, 600)
        self.assertGreater(expanded.width(), normal.width())
        self.assertEqual(expanded.height(), normal.height())

    def test_shared_pool_rebind_and_reservation_use_the_same_live_items(self):
        state = fresh_state()
        shared = state['shared_music_pools'][0]
        shared['items'] = [media_item('a', 'one.wav'), media_item('b', 'two.wav')]
        layer = dict(new_visualizer(), source='pool', pool_id=shared['id'])
        layer_settings(state, layer)
        state['jobs'] = [dict(id='job')]
        rebound = bind_pool_layers(state['settings']['layers'], state)
        _, plan = resolve_sources(rebound)
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / 'private')
            advanced = store.completion_state(state, 'job', 'output.mp4', None, plan)
            self.assertEqual(advanced['settings']['layers'][0]['sequence_cursor'], 1)
            self.assertEqual(advanced['shared_music_pools'][0]['next_id'], '')
            self.assertNotIn('sequence_items', layer)
            store.save(fresh_state(), 0)
            library = store.create_shared_music('测试音频库')
            saved = store.load()
            layer_settings(saved, dict(layer, pool_id=library['id']))
            store.save(saved, saved['revision'])
            with self.assertRaisesRegex(ValueError, '仍在使用'):
                store.delete_shared_music(library['id'], library['revision'])


@unittest.skipUnless(FFMPEG, 'Real FFmpeg required')
class AudioVisualizerExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = fresh_state()
        self.state['settings'].update(ffmpeg_path=FFMPEG, output_dir=str(self.root), darkness=0,
            unvoiced_duration_mode='fixed', unvoiced_duration_seconds=1.6,
            music_enabled=False, fade_seconds=0.0)
        self.job = {'id': 'job', 'name': 'viz-export', 'path': '', 'title': '', 'body': '',
                    'status': '待生成', 'voice_override': True, 'voice_path': ''}

    def ffmpeg(self, *args):
        result = subprocess.run([FFMPEG, '-nostdin', '-v', 'error', '-y', *map(str, args)],
            capture_output=True, timeout=40, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf8', 'replace'))
        return result.stdout

    def source(self, name, frequency, duration=1.6):
        path = self.root / (name + '.wav')
        # An irregular envelope makes distinct frame output easy to verify.
        self.ffmpeg('-f', 'lavfi', '-i',
            f'aevalsrc=0.36*(0.2+0.8*abs(sin(6*t)))*sin(2*PI*{frequency}*t):s=48000:d={duration}', path)
        return str(path)

    def encode(self, *layers, name='test', preview=False, limit=None, report=None):
        layer_settings(self.state, *layers)
        job = dict(self.job, name=name)
        with patch.object(engine, 'output_size', return_value=SIZE):
            output, _ = engine.render_static_text(job, self.state, self.root / 'private',
                preview=preview, preview_limit=limit, report=report)
        return output

    def frames(self, path):
        return np.frombuffer(self.ffmpeg('-i', path, '-an', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'),
                             dtype=np.uint8).reshape(-1, SIZE[1], SIZE[0], 3)

    def decoded_audio(self, path):
        return self.ffmpeg('-i', path, '-vn', '-f', 's16le', 'pipe:1')

    def test_voice_taps_preserve_audio_and_respect_visibility_and_color(self):
        self.job['voice_path'] = self.source('voice', 277)
        self.state['settings']['use_voice'] = True
        red = dict(new_visualizer(), visualizer_style='wave', visualizer_color='#ff0000',
                   show_start=.23, show_end=.93, x=50, y=34, height=25)
        green = dict(new_visualizer(), visualizer_style='amplitude', visualizer_color='#00ff00',
                     x=50, y=70, layer_rotation=10, height=24)
        output = self.encode(red, green)
        baseline = self.encode(dict(red, source='music'), name='baseline')
        self.assertTrue(self.decoded_audio(baseline))
        self.assertEqual(self.decoded_audio(output), self.decoded_audio(baseline))
        frames = self.frames(output)
        red_region = frames[:, 30:86, :, 0]
        self.assertLess(int(red_region[0].max()), 50)
        self.assertGreater(int(red_region[17].max()), 140)
        self.assertLess(int(red_region[35].max()), 50)
        self.assertGreater(int(frames[15, 98:150, :, 1].max()), 140)
        self.assertFalse(np.array_equal(frames[14], frames[18]))

    def test_music_uses_the_prepared_audio_clock_in_preview_and_export(self):
        for style in ('spectrum', BAR_STYLE, *COLORS, *particle_styles.COLORS, RIBBON, RINGS, perspective.STYLE):
            with self.subTest(style=style):
                self.check_music_preview(style)

    def check_music_preview(self, style):
        music = self.source('music', 1160, 3.5)
        self.state['settings'].update(music_enabled=True, skip_silence=False)
        self.state['music'] = [dict(media_item('song', music), cursor=1.1, audio_key='')]
        self.state['next_music_id'] = 'song'
        layer = dict(new_visualizer(), source='music', visualizer_style=style)
        if style in COLORS or style in particle_styles.COLORS:
            layer.update(y=50, width=100, height=100, visualizer_atmosphere_strength=155)
        elif style in {RINGS, perspective.STYLE}:
            layer.update(y=50, width=85, height=70)
        result = self.encode(layer)
        reference = self.encode(dict(layer, source='voice'), name='music-baseline')
        self.assertEqual(self.decoded_audio(result), self.decoded_audio(reference))
        layer_settings(self.state, layer)
        before = copy.deepcopy(self.state)
        key = preview_key(self.job, self.state, preview_limit=.8)
        worker = PlaybackWorker(self.job, self.state, self.root / 'private', key, preview_limit=.8)
        data = []
        worker.ready.connect(data.append)
        with patch.object(engine, 'output_size', return_value=SIZE):
            worker.run()
        self.assertEqual(self.state, before)
        self.assertIn('path', data[0], data)
        preview = self.frames(data[0]['path'])
        final = self.frames(result)
        soft = style in COLORS or style in particle_styles.COLORS or style in {RIBBON, RINGS, perspective.STYLE}
        self.assertGreater(int(preview[12].max()), 55 if soft else 120)
        level = 35 if soft else 100
        export_pixels = (final[12, :, :, 1] > level).sum()
        preview_pixels = (preview[12, :, :, 1] > level).sum()
        self.assertGreater(export_pixels, 10)
        self.assertAlmostEqual(preview_pixels, export_pixels, delta=export_pixels*.25 + 10)

    def test_all_styles_have_distinct_animated_frames_and_transparent_edges(self):
        audio = self.root / 'style-voice.wav'
        self.ffmpeg('-f', 'lavfi', '-i',
            'anoisesrc=r=48000:c=pink:a=0.33:d=1.6:seed=77',
            '-af', 'volume=0.55+0.45*sin(18*t):eval=frame', audio)
        self.job['voice_path'] = str(audio)
        self.state['settings']['use_voice'] = True
        visible = []
        for _, style in STYLES:
            with self.subTest(style=style):
                layer = dict(new_visualizer(), visualizer_style=style, width=76, height=62, y=50)
                result = self.encode(layer, name=style)
                frames = self.frames(result)
                first, later = frames[12], frames[17]
                minimum = 24 if style in COLORS or style in particle_styles.COLORS else (
                    80 if style in {RIBBON, GRID, RINGS} else 110)
                self.assertGreater(int(first.max()), minimum)
                self.assertLess(int(first[:28, :, :].max()), 20)
                self.assertFalse(np.array_equal(first, later))
                visible.append(first.tobytes())
                if style in {'radial', RINGS}:
                    self.assertLess(int(first[83:97, 155:165, :].max()), 20)
                if os.environ.get('BATCH_VISUALIZER_QA'):
                    data = first.tobytes()
                    image = QtGui.QImage(data, SIZE[0], SIZE[1], SIZE[0] * 3,
                                         QtGui.QImage.Format.Format_RGB888)
                    self.assertTrue(image.save(str(Path(os.environ['BATCH_VISUALIZER_QA']) / (style + '.png'))))
        self.assertEqual(len(set(visible)), len(STYLES))

    def test_grid_places_treble_peak_to_the_right_of_bass_on_the_same_audio_clock(self):
        self.state['settings']['use_voice'] = True
        layer = dict(new_visualizer(), visualizer_style=GRID, width=92, height=72, y=50,
                     visualizer_bar_glow=0, visualizer_bar_release=0)
        centers = []
        for frequency in (210, 4330):
            self.job['voice_path'] = self.source('band-'+str(frequency), frequency)
            frames = self.frames(self.encode(layer, name='band-'+str(frequency)))
            _, x = np.nonzero(frames[15, :125, :, 0] > 85)
            self.assertGreater(x.size, 20)
            centers.append(x.mean())
        self.assertGreater(centers[1] - centers[0], 35)

    def test_rounded_spectrum_mirrors_and_keeps_audio_and_intermediates_clean(self):
        voice = self.source('bars-voice', 380)
        self.job['voice_path'] = voice
        self.state['settings']['use_voice'] = True
        layer = dict(new_visualizer(), visualizer_style=BAR_STYLE, visualizer_bar_count=24,
                     width=82, height=56, y=50)
        output = self.encode(layer)
        unlit = self.encode(dict(layer, visualizer_bar_glow=0), name='unlit')
        baseline = self.encode(dict(layer, source='music'), name='baseline')
        self.assertEqual(self.decoded_audio(output), self.decoded_audio(baseline))
        sample = self.frames(output)[14]
        without_glow = self.frames(unlit)[14]
        self.assertGreater(np.sum(sample[:, :, 0] > 8), np.sum(without_glow[:, :, 0] > 8))
        mirror = sample[:90, :, 0].astype(np.float32) - sample[90:, :, 0][::-1].astype(np.float32)
        self.assertLess(np.abs(mirror).mean(), 8)
        self.assertGreater(sample[:, :, 0].max(), 140)
        self.assertLess(sample[:30].max(), 18)
        self.assertFalse(list(self.root.glob('.text-video-*')))
        self.assertFalse(list(self.root.glob('*.png')))

    def test_soft_bar_roundness_and_release_reach_the_native_compositor(self):
        audio = self.root / 'short-pulse.wav'
        self.ffmpeg('-f', 'lavfi', '-i',
            'aevalsrc=(0.22*sin(2*PI*285*t)+0.18*sin(2*PI*910*t))*lt(t\\,0.75):s=48000:d=1.6', audio)
        self.state['settings']['use_voice'] = True
        self.job['voice_path'] = str(audio)
        layer = dict(new_visualizer(), visualizer_bar_count=32, visualizer_bar_glow=0,
                     y=50, height=62, visualizer_bar_radius=0, visualizer_bar_release=0)
        sharp = self.frames(self.encode(layer, name='sharp'))
        soft = self.frames(self.encode(dict(layer, visualizer_bar_radius=95, visualizer_bar_release=97), name='soft'))
        self.assertFalse(np.array_equal(sharp[12], soft[12]))
        self.assertGreater(np.count_nonzero(soft[29, :, :, 0] > 28),
                           np.count_nonzero(sharp[29, :, :, 0] > 28) + 10)

    def test_afterglow_follows_audible_signal_and_trail_without_changing_sound(self):
        audio = self.root / 'afterglow-pulse.wav'
        self.ffmpeg('-f', 'lavfi', '-i',
            'aevalsrc=0.37*sin(2*PI*192*t)*between(t\\,0.24\\,0.75):s=48000:d=1.6', audio)
        self.state['settings']['use_voice'] = True
        self.job['voice_path'] = str(audio)
        shape = dict(new_visualizer(), visualizer_style=AFTERGLOW, visualizer_color='#ff9b50',
                     width=100, height=100, y=50, visualizer_atmosphere_speed=0)
        short = self.encode(dict(shape, visualizer_atmosphere_trail=0), name='quick-fade')
        long = self.encode(dict(shape, visualizer_atmosphere_trail=2), name='long-fade')
        blue = self.frames(self.encode(dict(shape, visualizer_color='#288eff'), name='blue'))[15]
        self.assertEqual(self.decoded_audio(short), self.decoded_audio(long))
        quick, slow = self.frames(short), self.frames(long)
        edge_level = slow[:, :, :70, 0].mean(axis=(1, 2))
        self.assertGreater(edge_level[15], edge_level[2] + 10)
        self.assertGreater(edge_level[27], quick[27, :, :70, 0].mean() + 5)
        self.assertGreater(edge_level[15], slow[15, 60:120, 140:180, 0].mean() * 3)
        self.assertLess(edge_level[-2], edge_level[15])
        self.assertGreater(blue[:, :70, 2].mean(), blue[:, :70, 0].mean() + 10)

    def test_afterglow_buffer_reduces_brightness_jumps_and_keeps_silence_dark(self):
        audio = self.root / 'afterglow-bursts.wav'
        self.ffmpeg('-f', 'lavfi', '-i',
            'aevalsrc=0.60*sin(2*PI*262*t)*lt(mod(t-0.25\\,0.16)\\,0.065)'
            '*between(t\\,0.25\\,1.0):s=48000:d=1.6', audio)
        self.state['settings']['use_voice'] = True
        self.job['voice_path'] = str(audio)
        layer = dict(new_visualizer(), visualizer_style=AFTERGLOW, visualizer_color='#ffbd77',
                     width=100, height=100, y=50, visualizer_atmosphere_speed=0,
                     visualizer_atmosphere_trail=0)
        unbuffered = self.encode(dict(layer, **{BUFFER: 0}), name='unbuffered')
        buffered = self.encode(layer, name='buffered')
        self.assertEqual(self.decoded_audio(unbuffered), self.decoded_audio(buffered))
        raw, smooth = (self.frames(path)[:, :, :65, 0].mean(axis=(1, 2))
                       for path in (unbuffered, buffered))
        self.assertGreater(smooth.max(), 10)
        self.assertLess(abs(np.diff(smooth)).max(), .45*abs(np.diff(raw)).max())
        self.assertLess(smooth[:6].max(), 3)
        self.assertLess(smooth[-6:].max(), 3)

    def test_particles_follow_pool_audio_and_speed_and_strength_are_independent(self):
        path = self.source('particle-cue', 499)
        self.state['resource_pools'] = [{'id': 'dust', 'name': '微粒节奏', 'kind': 'voice',
                                        'items': [media_item('cue', path)], 'next_id': ''}]
        layer = dict(new_visualizer(), visualizer_style=PARTICLES, visualizer_color='#8cd8ff',
                     source='pool', pool_id='dust', width=100, height=100, y=50,
                     visualizer_atmosphere_trail=0)
        fast = self.encode(dict(layer, visualizer_atmosphere_speed=180), name='dust-motion')
        still = self.encode(dict(layer, visualizer_atmosphere_speed=0), name='dust-fixed')
        off = self.encode(dict(layer, visualizer_atmosphere_strength=0), name='dust-off')
        ffprobe = str(Path(FFMPEG).with_name('ffprobe.exe'))
        self.assertFalse(engine.probe(fast, ffprobe)['audio'])
        a, b, c = map(self.frames, (fast, still, off))
        self.assertGreater(int(a[16, :, :, 2].max()), 60)
        self.assertFalse(np.array_equal(a[16], b[16]))
        self.assertLess(int(c.max()), 14)

    def test_frequency_particle_controls_isolate_bands_and_buffer_reduces_jumps(self):
        bass, mid, high = particle_styles.BANDS
        audio = self.root / 'particle-bands.wav'
        self.ffmpeg('-f', 'lavfi', '-i',
            'aevalsrc=0.60*sin(2*PI*70*t)*between(t\\,0.20\\,0.42)'
            '+0.60*sin(2*PI*580*t)*between(t\\,0.66\\,0.91)'
            '+0.60*sin(2*PI*5900*t)*between(t\\,1.13\\,1.37):s=48000:d=1.6', audio)
        self.state['settings']['use_voice'] = True
        self.job['voice_path'] = str(audio)
        base = dict(new_visualizer(), visualizer_style=particle_styles.SPHERE,
                    visualizer_color=particle_styles.COLORS[particle_styles.SPHERE],
                    width=100, height=100, y=50, visualizer_atmosphere_speed=0,
                    visualizer_atmosphere_trail=0, visualizer_atmosphere_strength=160,
                    **{BUFFER: 0, bass: 0, mid: 0, high: 0})
        codec = patch('model.MediaEncoding.video_encoding_args',
                      return_value=['-c:v', 'libx264', '-crf', '0', '-preset', 'ultrafast'])
        codec.start()
        self.addCleanup(codec.stop)
        baseline = self.encode(base, name='particle-no-bands')
        reference = self.frames(baseline).astype(np.float32)
        for band, (start, stop) in zip((bass, mid, high), ((7, 12), (22, 27), (36, 41))):
            with self.subTest(band=band):
                output = self.encode(dict(base, **{band: 175}), name=band)
                delta = abs(self.frames(output) - reference).mean(axis=(1, 2, 3))
                self.assertGreater(delta[start:stop].mean(), .10)
                self.assertLess(delta[:4].max(), .03)
                for left, right in ((7, 12), (22, 27), (36, 41)):
                    if left != start:
                        self.assertLess(delta[left:right].max(), .40*delta[start:stop].max())
                self.assertEqual(self.decoded_audio(baseline), self.decoded_audio(output))
        burst = dict(base, visualizer_style=particle_styles.STREAM, **{bass: 170})
        unbuffered = self.frames(self.encode(burst, name='particle sharp')).astype(np.float32)
        smooth = self.frames(self.encode(dict(burst, **{BUFFER: .35}), name='particle smooth')).astype(np.float32)
        jump = lambda frames: abs(np.diff(frames[:18], axis=0)).mean(axis=(1, 2, 3)).max()
        self.assertLess(jump(smooth), .79*jump(unbuffered))
        self.assertGreater(jump(smooth), .03)

    def test_frequency_particles_use_pool_audio_and_apply_speed_trail_and_visibility(self):
        path = self.source('particle-drive', 560)
        self.state['resource_pools'] = [{'id': 'motion', 'name': '驱动音频', 'kind': 'voice',
                                        'items': [media_item('cue', path)], 'next_id': ''}]
        layer = dict(new_visualizer(), visualizer_style=particle_styles.WAVE,
                     visualizer_color='#85ddf0', source='pool', pool_id='motion',
                     width=100, height=100, y=50, show_start=.16, show_end=1.10,
                     visualizer_atmosphere_trail=0)
        fixed = self.encode(dict(layer, visualizer_atmosphere_speed=0), name='still motion')
        moving = self.encode(dict(layer, visualizer_atmosphere_speed=200), name='fast drift')
        trailing = self.encode(dict(layer, visualizer_atmosphere_speed=200,
                                    visualizer_atmosphere_trail=1.5), name='visible trails')
        probe = str(Path(FFMPEG).with_name('ffprobe.exe'))
        self.assertFalse(engine.probe(trailing, probe)['audio'])
        a, b, c = map(self.frames, (fixed, moving, trailing))
        self.assertFalse(np.array_equal(a[20], b[20]))
        self.assertGreater(np.count_nonzero(c[20] > 25), 1.08*np.count_nonzero(b[20] > 25))
        self.assertLess(c[:4].max(), 10)
        self.assertLess(c[36:].max(), 10)

    def test_perspective_seam_stays_fixed_and_sweep_moves_independently(self):
        self.state['settings']['use_voice'] = True
        self.job['voice_path'] = self.source('perspective-voice', 385)
        base = dict(new_visualizer(), visualizer_style=perspective.STYLE, visualizer_color='#205faf',
                    width=100, height=100, y=50, visualizer_bar_glow=0,
                    **{perspective.CROP: 100, perspective.BEND: 55, perspective.PERIOD: .9})
        fixed_path = self.encode(base, name='fixed seam')
        shift_path = self.encode(dict(base, **{perspective.SEAM: 25}), name='shifted seam')
        sweep_path = self.encode(dict(base, **{perspective.MODE: perspective.SWEEP}),
                                 name='sweep')
        self.assertEqual(self.decoded_audio(fixed_path), self.decoded_audio(sweep_path))
        fixed, shift, moving = map(self.frames, (fixed_path, shift_path, sweep_path))
        for i in (7, 19, 33):
            ys, xs = np.where(fixed[i, :, :, 0] > 100)
            self.assertGreater(xs.size, 2)
            self.assertAlmostEqual(xs.mean(), 160, delta=3)
            self.assertGreater(np.ptp(ys), 55)
            self.assertGreater(ys.max(), 148)
            xs = np.where(shift[i, :, :, 0] > 100)[1]
            self.assertGreater(xs.size, 2)
            self.assertAlmostEqual(xs.mean(), 88, delta=3)
        diff = moving.astype(np.int16) - fixed.astype(np.int16)
        x0 = np.where(diff[9, :, :, 0] > 50)[1]
        x1 = np.where(diff[22, :, :, 0] > 50)[1]
        self.assertGreater(x0.size, 10)
        self.assertGreater(x1.size, 10)
        self.assertGreater(abs(x0.mean()-x1.mean()), 10)

    def test_perspective_history_carries_a_frequency_pulse_forward(self):
        layer = dict(new_visualizer(), visualizer_bar_smooth=1, visualizer_bar_release=0,
                     **{perspective.PERIOD: 1.2})
        filters = []
        perspective._history(filters, '0:a', 'history', layer, 1.6)
        filters.append('[history]crop=iw:1:0:0:exact=1,extractplanes=r[values]')
        raw = self.ffmpeg('-f', 'lavfi', '-i',
            'aevalsrc=0.6*sin(2*PI*285*t)*between(t\\,0.22\\,0.32):s=48000:d=1.6',
            '-filter_complex', ';'.join(filters), '-map', '[values]', '-pix_fmt', 'gray',
            '-f', 'rawvideo', 'pipe:1')
        values = np.frombuffer(raw, dtype=np.uint8).reshape(-1, perspective.STRIP_WIDTH)
        hot = [np.nonzero(values[frame] > 85)[0] for frame in (10, 16, 24)]
        self.assertTrue(all(indices.size for indices in hot))
        self.assertGreater(hot[1].mean() - hot[0].mean(), 65)
        self.assertGreater(hot[2].mean() - hot[1].mean(), 90)
        self.assertLess(values[20, :40].max(), 15)

    def test_perspective_column_positions_move_even_at_constant_level(self):
        layer = dict(new_visualizer(), visualizer_bar_count=16, **{perspective.PERIOD: 2.1})
        width = perspective.STRIP_WIDTH
        profile = perspective._column_profile(layer, perspective.RATE)
        shape = perspective._moving_mask()
        raw = self.ffmpeg('-f', 'lavfi', '-i', f'nullsrc=s={width}x1:r=30:d=0.3,format=gbrp',
                          '-vf', f"geq=r=128:g=128:b=128,{profile},geq=r=128:g=128:b=128:a='{shape}',"
                                 'alphaextract,crop=iw:1:0:ih-6:exact=1',
                          '-pix_fmt', 'gray', '-f', 'rawvideo', 'pipe:1')
        values = np.frombuffer(raw, dtype=np.uint8).reshape(-1, width)
        view = slice(71, 87)
        positions = [np.nonzero(values[frame, view] > 128)[0] for frame in (0, 1)]
        self.assertTrue(all(indices.size for indices in positions))
        self.assertGreater(positions[1].min() - positions[0].min(), 5)

    def test_perspective_pulse_moves_in_either_direction_in_export(self):
        pulse = self.root/'travel.wav'
        self.ffmpeg('-f', 'lavfi', '-i',
            'aevalsrc=0.8*sin(2*PI*250*t)*between(t\\,0.33\\,0.51):s=48000:d=1.6', pulse)
        self.state['settings']['use_voice'] = True
        self.job['voice_path'] = str(pulse)
        layer = dict(new_visualizer(), visualizer_style=perspective.STYLE, visualizer_color='#4ac5ff',
                     width=100, height=100, y=50, visualizer_bar_glow=0, visualizer_bar_count=20,
                     visualizer_bar_smooth=1, visualizer_bar_release=0,
                     **{perspective.PERIOD: 1.65})
        for direction in (perspective.LEFT, perspective.RIGHT):
            with self.subTest(direction=direction):
                frames = self.frames(self.encode(dict(layer, **{perspective.DIRECTION: direction}), name=direction))
                side = frames[:, :135, :145, 2] if direction == perspective.LEFT else frames[:, :135, :-146:-1, 2]
                first = np.where(side[19] > 105)[1]
                later = np.where(side[26] > 105)[1]
                self.assertGreater(first.size, 12)
                self.assertGreater(later.size, 12)
                self.assertGreater(first.mean() - later.mean(), 20)

    def test_perspective_guide_follows_the_spectrum_and_seam_light_travels_down(self):
        path = self.root/'guide-and-seam.wav'
        self.ffmpeg('-f', 'lavfi', '-i',
            'aevalsrc=0.8*sin(2*PI*300*t)*between(t\\,0.25\\,0.8):s=48000:d=1.8', path)
        self.state['settings']['use_voice'] = True
        self.job['voice_path'] = str(path)
        base = dict(new_visualizer(), visualizer_style=perspective.STYLE, visualizer_color='#26a0e8',
                    width=100, height=100, y=50, visualizer_bar_glow=0, visualizer_bar_smooth=1,
                    visualizer_bar_release=0, **{perspective.PERIOD: 1.7})
        for mode in (perspective.FIXED, perspective.SWEEP):
            with self.subTest(mode=mode):
                frames = self.frames(self.encode(dict(base, **{perspective.MODE: mode}), name=mode))
                layer = next(layer for layer in self.state['settings']['layers'] if layer['kind'] == KIND)
                xmap, ymap = perspective._maps(layer, *SIZE)
                rail = (xmap < perspective.STRIP_WIDTH) & (ymap == perspective.ROWS-1)
                near = rail & (xmap >= 40) & (xmap <= 100)
                far = rail & (xmap >= 215) & (xmap <= 275)
                self.assertLess(frames[:6, rail, 2].max(), 12)
                self.assertGreater(frames[17, near, 2].mean(), 20)
                self.assertLess(frames[17, far, 2].mean(), 12)
                self.assertGreater(frames[35, far, 2].mean(), 20)
                _, _, seam, project = perspective._geometry(layer, *SIZE)
                x, y, _ = project(seam)
                left, top, right, bottom = perspective._seam_bar(x, y, *SIZE)
                core = frames[:, round(top)+2:round(bottom)-2, round(x), 0].astype(float)
                ys = np.arange(core.shape[1])
                early = np.maximum(core[11]-core[3]-13, 0)
                late = np.maximum(core[21]-core[3]-13, 0)
                self.assertGreater(early.sum(), 30)
                self.assertGreater(late.sum(), 30)
                self.assertGreater(np.average(ys, weights=late)-np.average(ys, weights=early), 12)

        hidden = dict(base, **{perspective.DIVIDER: 0, perspective.GUIDE: 0})
        frames = self.frames(self.encode(hidden, name='bars only'))
        self.assertLess(frames[:6].max(), 12)
        self.assertGreater(frames[17, :135, :145, 2].max(), 60)
        self.assertLess(frames[17, rail, 2].mean(), 12)

    def test_pool_audio_drives_video_without_adding_audio_and_invalidates_preview(self):
        path = self.source('guide', 499, .76)
        layer = dict(new_visualizer(), source='pool', pool_id='pool', visualizer_style='amplitude')
        self.state['resource_pools'] = [{'id': 'pool', 'name': '驱动音频', 'kind': 'voice',
                                        'items': [media_item('guide', path)], 'next_id': ''}]
        output = self.encode(layer)
        ffprobe = str(Path(FFMPEG).with_name('ffprobe.exe'))
        info = engine.probe(output, ffprobe)
        self.assertFalse(info['audio'])
        self.assertAlmostEqual(info['duration'], 1.6, delta=.06)
        frames = self.frames(output)
        self.assertGreater(int(frames[10].max()), 140)
        self.assertLess(int(frames[40].max()), 14)
        before = preview_key(self.job, self.state)
        self.source('guide', 620, 1.1)
        self.assertNotEqual(preview_key(self.job, self.state), before)
        messages = []
        missing = self.encode(dict(layer, source='voice', path=''), name='missing', report=messages.append)
        self.assertTrue(any('没有可用的来源音轨' in line for line in messages))
        self.assertLess(int(self.frames(missing).max()), 14)


if __name__ == '__main__':
    unittest.main()
