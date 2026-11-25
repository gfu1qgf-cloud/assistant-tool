from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from time import sleep
import unittest
from unittest.mock import patch

from qt_compat import QtGui, QtWidgets
from app_plugins.builtin.batch_text_video import background_framing, engine
from app_plugins.builtin.batch_text_video.captions import new_caption
from app_plugins.builtin.batch_text_video.components import new_text_component
from app_plugins.builtin.batch_text_video.layers import normalize_layers
from app_plugins.builtin.batch_text_video.layout import ensure_fonts
from app_plugins.builtin.batch_text_video.store import fresh_state


def ffmpeg_run(binary, *args, timeout=90):
    return subprocess.run([binary, '-nostdin', '-hide_banner', '-loglevel', 'error', *map(str, args)],
                          check=True, capture_output=True, timeout=timeout).stdout


def video_fixture(folder, ffmpeg, width, height, length, duration, fps=24):
    source = folder/'background.mp4'
    ffmpeg_run(ffmpeg, '-y', '-f', 'lavfi', '-i', f'testsrc2=s={width}x{height}:r={fps}:d={length}',
               '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '3', source)
    voice = folder/'voice.wav'
    ffmpeg_run(ffmpeg, '-y', '-f', 'lavfi', '-i', f'sine=frequency=447:duration={duration}', voice)
    subtitle = folder/'voice.srt'
    subtitle.write_text('1\n00:00:00,300 --> 00:00:00,820\nSvetlo\n\n'
                        '2\n00:00:01,000 --> 00:00:01,360\nPokoj\n', encoding='utf8')
    emblem = folder/'emblem.png'
    image = QtGui.QImage(56, 24, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QtGui.QColor(221, 108, 31, 150))
    assert image.save(str(emblem))
    state = fresh_state()
    settings = state['settings']
    caption = dict(new_caption(), caption_timing='file', caption_file=str(subtitle), outline_width=4,
                   caption_preset='appear', enabled=True)
    title = dict(new_text_component(), id='synthetic-title', y=15.4, x=49.3, width=84., height=20.,
                 text='Nádej a pokoj', font_min=54, font_max=62, shadow_enabled=True, shadow_y=5.,
                 shadow_blur=2., shadow_opacity=72., opacity=86.)
    timed = dict(id='emblem', kind='image', source='fixed', path=str(emblem), enabled=True,
                 x=85.4, y=9.3, width=15., height=7., show_start=.83, show_end=-.32, opacity=79.)
    settings.update(ffmpeg_path=ffmpeg, video_encoder='cpu', encoder_fallback=False, export_workers=4,
                    output_dir=str(folder/'output'), overwrite=True, darkness=0, background_tint_strength=0,
                    music_enabled=False, use_voice=True, duration_strategy='loop', loop_transition='fade',
                    transition_seconds=.4, auto_crop_black_bars=False, aspect='source',
                    layers=normalize_layers([caption, title, timed]))
    active = {caption['id'], title['id'], timed['id']}
    for layer in settings['layers']:
        if layer['id'] not in active:
            layer['enabled'] = False
    job = dict(id='fixture', path=str(source), name='fixture', title='', body='',
               voice_path=str(voice), voice_override=True)
    state['jobs'] = [job]
    return state, job


class VideoBackgroundSpeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        ensure_fonts()

    def test_compact_overlay_keeps_fractional_alpha_and_even_origin(self):
        image = QtGui.QImage(360, 640, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        cut, x, y = engine._compact_video_overlay(image)
        self.assertEqual((cut.width(), cut.height(), x, y), (2, 2, 0, 0))
        image.setPixelColor(73, 119, QtGui.QColor(90, 70, 130, 1))
        image.setPixelColor(151, 170, QtGui.QColor(38, 92, 215, 127))
        cut, x, y = engine._compact_video_overlay(image)
        self.assertEqual((x, y), (68, 114))
        self.assertEqual((cut.width() % 2, cut.height() % 2), (0, 0))
        self.assertEqual(cut.pixel(73-x, 119-y), image.pixel(73, 119))
        self.assertEqual(cut.pixel(151-x, 170-y), image.pixel(151, 170))
        image.fill(QtGui.QColor(11, 22, 31, 36))
        self.assertEqual(engine._compact_video_overlay(image), (image, 0, 0))

    def test_concurrent_jobs_share_first_background_crop_scan(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            source = folder/'background.mp4'
            source.touch()
            media = {'duration': 5., 'video': {'width': 360, 'height': 640}}
            gate = Barrier(8)

            def scan(*_args, **_kwargs):
                sleep(.08)
                return '[cropdetect] crop=360:640:0:0'

            def detect(index):
                gate.wait(timeout=5)
                return background_framing.detect_background_crop(source, media, 'ffmpeg', folder/str(index))

            with patch.object(engine, '_run', side_effect=scan) as scan_process, ThreadPoolExecutor(8) as executor:
                self.assertEqual(list(executor.map(detect, range(8))), [None]*8)
            self.assertEqual(scan_process.call_count, 1)

    def test_video_decode_budget_uses_actual_batch_lanes_and_only_applies_to_tested_inputs(self):
        from app_plugins.builtin.batch_text_video.export_preparation import PreparationWorker, current_encoding_workers

        self.assertEqual(current_encoding_workers(), 1)
        with PreparationWorker(None, None, None, None, None, None, encoding_workers=8) as worker, \
             patch.object(worker, 'prepare', side_effect=lambda *_: current_encoding_workers()):
            worker.start(0, {'id': 'fixture'}, {}, Event())
            self.assertEqual(worker.pending['future'].result(timeout=5), 8)
            worker.pending = None
        stream = dict(codec_name='h264', width=1080, height=1920)
        with patch.object(engine.os, 'cpu_count', return_value=32):
            self.assertEqual(engine._background_decoder_args(stream, 1080, 1920, 8), ['-threads:v', '2'])
        self.assertEqual(engine._background_decoder_args(stream, 1080, 1920, 1), [])
        self.assertEqual(engine._background_decoder_args(stream, 2160, 3840, 8), [])
        self.assertEqual(engine._background_decoder_args(dict(stream, codec_name='hevc'), 1080, 1920, 8), [])

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Explicit FFmpeg required')
    def test_real_looping_video_with_caption_and_timed_overlay_matches_full_canvas(self):
        ffmpeg = os.environ['NODE_FFMPEG']
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            state, job = video_fixture(folder, ffmpeg, 360, 640, 1.75, 4.2)
            for transition in ('fade', 'none'):
                with self.subTest(transition=transition):
                    state['settings']['loop_transition'] = transition
                    checksums = []
                    for optimized in (False, True):
                        compact = engine._compact_video_overlay if optimized else lambda image: (image, 0, 0)
                        with patch.object(engine, '_compact_video_overlay', side_effect=compact), \
                             patch('app_plugins.builtin.batch_text_video.export_preparation.current_encoding_workers',
                                   return_value=8 if optimized else 1):
                            with engine.prepare_static_text(job, state, folder/'private') as prepared:
                                pngs = [QtGui.QImage(value) for value in prepared.args if value.endswith('.png')
                                        and Path(value).name.startswith('layer-')]
                                self.assertTrue(pngs)
                                self.assertEqual(any(image.height() < 640 for image in pngs), optimized)
                                graphs = [Path(value) for value in prepared.args if value.endswith('render.filter')]
                                self.assertEqual('concat=n=2:v=1:a=0' in graphs[0].read_text(encoding='utf8'),
                                                 transition == 'fade')
                                expected_decoders = (2 if transition == 'fade' else 1) if optimized else 0
                                self.assertEqual(prepared.args.count('-threads:v'), expected_decoders)
                                prepared.encode()
                                output = prepared.publish()
                        checksums.append((ffmpeg_run(ffmpeg, '-i', output, '-map', '0:v', '-f', 'framemd5', '-'),
                                          ffmpeg_run(ffmpeg, '-i', output, '-map', '0:a', '-f', 'framemd5', '-')))
                    self.assertEqual(checksums[0], checksums[1])
