from contextlib import ExitStack
from fractions import Fraction
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app_plugins.builtin.batch_text_video import adaptation, engine
from app_plugins.builtin.batch_text_video.probe_metadata import batch_probe_session, preparation_probes
from app_plugins.builtin.batch_text_video.store import fresh_state
from test_batch_video_background_speed import ffmpeg_run


@unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Explicit FFmpeg required')
class CycleThroughputTests(unittest.TestCase):
    def test_parallel_cycle_reuses_recent_metadata_and_preserves_frames(self):
        ffmpeg, ffprobe = engine.resolve_tools(os.environ['NODE_FFMPEG'])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'background.mp4'
            ffmpeg_run(ffmpeg, '-f', 'lavfi', '-i', 'testsrc2=s=360x640:r=30000/1001:d=2',
                       '-c:v', 'libx264', '-threads', '2', source)
            settings = fresh_state()['settings']
            settings.update(duration_strategy='loop', loop_transition='fade', transition_seconds=.4,
                            video_encoder='cpu')
            fps = Fraction(30000, 1001)
            plan = adaptation.adaptation_plan(2, 6, settings, fps)

            def cycle(name):
                return adaptation.prepare_cycle(source, root / name, ffmpeg, ffprobe, 360, 640, settings,
                                                plan, fps, None, lambda _: None)

            serial, _ = cycle('serial')
            with patch('app_plugins.builtin.batch_text_video.export_preparation.current_encoding_workers', return_value=4), \
                 patch.object(engine, '_run', wraps=engine._run) as run:
                parallel, _ = cycle('parallel')
                args = run.call_args.args[0]
                self.assertIn('-filter_complex_threads', args)
                # Independent inputs prevent concat from buffering the middle.
                self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == '-i'], [source]*3)
            self.assertEqual(ffmpeg_run(ffmpeg, '-i', serial, '-map', '0:v', '-f', 'framemd5', '-'),
                             ffmpeg_run(ffmpeg, '-i', parallel, '-map', '0:v', '-f', 'framemd5', '-'))

            old_time = parallel.stat().st_mtime_ns - 120 * 10**9
            os.utime(parallel, ns=(old_time, old_time))
            with ExitStack() as stack:
                stack.enter_context(batch_probe_session())
                read = stack.enter_context(patch.object(engine, '_probe_media', wraps=engine._probe_media))
                with preparation_probes():
                    cycle('parallel')
                recent = parallel.stat().st_mtime_ns
                self.assertGreater(recent, old_time)
                for _ in range(3):
                    with preparation_probes():
                        cycle('parallel')
                self.assertEqual(read.call_count, 2)
                self.assertEqual(parallel.stat().st_mtime_ns, recent)

            # Explicit encoder selection must not reuse the old CPU cycle cache.
            # Simulate unavailability to make this assertion independent of GPU hardware.
            settings['video_encoder'] = 'auto'
            with patch('model.MediaEncoding.probe_nvenc', return_value=(False, 'test')):
                automatic, _ = cycle('parallel')
            self.assertNotEqual(automatic, parallel)
            self.assertTrue(automatic.is_file())
            settings['video_encoder'] = 'cpu'
            self.assertEqual(cycle('parallel')[0], parallel)

    def test_independent_inputs_match_every_frame_of_the_previous_crossfade(self):
        from model.MediaColor import sdr_output_args, sdr_output_filter

        ffmpeg, ffprobe = engine.resolve_tools(os.environ['NODE_FFMPEG'])
        fps = Fraction(30000, 1001)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root/'moving colors.mp4'
            ffmpeg_run(ffmpeg, '-f', 'lavfi', '-i', 'testsrc2=s=180x320:r=30000/1001:d=2',
                       '-c:v', 'libx264', '-threads', '2', source)
            settings = fresh_state()['settings']
            settings['video_encoder'] = 'cpu'
            for strategy, method in (('loop', 'repeat'), ('hybrid', 'blend')):
                with self.subTest(strategy=strategy, method=method):
                    settings.update(duration_strategy=strategy, slow_interpolation=method, min_speed=.75,
                                    loop_transition='fade', transition_seconds=.4)
                    plan = adaptation.adaptation_plan(2, 6, settings, fps)
                    fade, end = plan['fade'], plan['clip_duration']
                    base = adaptation.base_filter(180, 320, settings, plan, fps)
                    reference = (f'[0:v]{base},split=3[head][tail][middle];'
                                 f'[head]trim=end={fade:.9f},setpts=PTS-STARTPTS[h];'
                                 f'[tail]trim=start={end-fade:.9f}:end={end:.9f},setpts=PTS-STARTPTS[t];'
                                 f'[t][h]xfade=transition=fade:duration={fade:.9f}:offset=0,trim=duration={fade:.9f}[join];'
                                 f'[middle]trim=start={fade:.9f}:end={end-fade:.9f},setpts=PTS-STARTPTS[m];'
                                 f'[join][m]concat=n=2:v=1:a=0,{sdr_output_filter()}[out]')
                    baseline = root/f'{strategy}-reference.mp4'
                    ffmpeg_run(ffmpeg, *adaptation._cycle_filter_args(), '-i', source, '-filter_complex', reference, '-map', '[out]', '-an',
                               '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '16', '-pix_fmt', 'yuv420p',
                               *sdr_output_args(), baseline)
                    cycle, duration = adaptation.prepare_cycle(source, root/strategy, ffmpeg, ffprobe,
                                                                180, 320, settings, plan, fps, None, lambda _: None)
                    self.assertAlmostEqual(duration, end-fade, delta=2/float(fps))
                    self.assertEqual(ffmpeg_run(ffmpeg, '-i', baseline, '-f', 'framemd5', '-'),
                                     ffmpeg_run(ffmpeg, '-i', cycle, '-f', 'framemd5', '-'))
