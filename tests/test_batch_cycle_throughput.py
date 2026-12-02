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
            settings.update(duration_strategy='loop', loop_transition='fade', transition_seconds=.4)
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
