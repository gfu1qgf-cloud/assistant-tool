from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app_plugins.builtin.batch_text_video import engine, export_destination, layout
from app_plugins.builtin.batch_text_video.probe_metadata import batch_probe_session, preparation_probes
from app_plugins.builtin.batch_text_video.source_identities import source_identities
from app_plugins.builtin.batch_text_video.store import file_identity
from qt_compat import QtWidgets
from test_batch_video_background_speed import ffmpeg_run, video_fixture


class ExportOverheadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        layout.ensure_fonts()

    def test_dense_directory_matches_full_resolution_and_skips_regular_file_resolves(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            paths = [root / f'素材{i}.mp4' for i in range(24)]
            for path in paths:
                path.touch()
            paths.extend([root / '不存在.mp4', root / 'other' / '..' / 'missing.mp4'])
            expected = {file_identity(path) for path in paths}
            with patch.object(engine, 'file_identity', wraps=file_identity) as resolve:
                self.assertEqual(source_identities(paths, identify=resolve), expected)
                self.assertLess(resolve.call_count, 5)
            with self.assertRaisesRegex(ValueError, '覆盖源文件'):
                engine.safe_output(root, '素材2', paths)

    def test_publish_checks_link_changed_after_preparation(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            first, second, alias = [root / name for name in ('sources', 'outputs', 'linked')]
            first.mkdir()
            second.mkdir()
            names = [f'asset{i}.mp4' for i in range(24)]
            for name in names:
                (first / name).touch()
            paths = [alias / name for name in names]
            destination = second / names[0]
            target = root / 'staged.tmp'
            destination.write_bytes(b'protected')
            target.write_bytes(b'new')

            def redirect(directory):
                if os.name == 'nt':
                    environment = dict(os.environ, LZX_TEST_LINK=str(alias), LZX_TEST_TARGET=str(directory))
                    subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                                    'New-Item -ItemType Junction -Path $env:LZX_TEST_LINK '
                                    '-Target $env:LZX_TEST_TARGET -ErrorAction Stop | Out-Null'],
                                   check=True, capture_output=True, env=environment, timeout=15)
                else:
                    alias.symlink_to(directory, target_is_directory=True)

            remove_alias = alias.rmdir if os.name == 'nt' else alias.unlink
            redirect(first)
            try:
                self.assertEqual(source_identities(paths), {file_identity(path) for path in paths})
                self.assertEqual(engine.safe_output(second, destination.name, paths), destination)
            finally:
                remove_alias()
            redirect(second)
            try:
                with self.assertRaisesRegex(ValueError, '覆盖源文件'):
                    export_destination.publish(SimpleNamespace(overwrite=True, source_paths=paths,
                                                              output=destination, target=target))
                self.assertEqual(destination.read_bytes(), b'protected')
            finally:
                remove_alias()

    def test_input_metadata_is_shared_but_replacement_and_output_checks_are_fresh(self):
        raw = json.dumps({'streams': [dict(codec_type='video', duration='2', width=1080),
                                       dict(codec_type='audio', duration='3')]}).encode()
        with TemporaryDirectory() as folder, patch.object(engine, '_probe_media', return_value=raw) as read:
            source = Path(folder) / 'material.mp4'
            source.write_bytes(b'original')
            gate = Barrier(6)

            def worker(index):
                gate.wait(timeout=5)
                with preparation_probes():
                    return engine.probe(source, 'ffprobe', audio_only=index % 2 == 1)

            with batch_probe_session():
                with ThreadPoolExecutor(6) as pool:
                    pending = [pool.submit(copy_context().run, worker, i) for i in range(6)]
                    results = [future.result(timeout=10) for future in pending]
                self.assertEqual([item['duration'] for item in results], [2., 3.] * 3)
                self.assertEqual(read.call_count, 1)
                # Nested stream dictionaries are private to callers.
                results[0]['video']['width'] = 999
                self.assertEqual(results[2]['video']['width'], 1080)
                replacement = source.with_suffix('.tmp')
                replacement.write_bytes(b'replacement')
                os.replace(replacement, source)
                with preparation_probes():
                    engine.probe(source, 'ffprobe')
                    engine.probe(source, 'ffprobe', audio_only=True)
                self.assertEqual(read.call_count, 2)
                # The same probe API outside preparation always reads the actual file.
                engine.probe(source, 'ffprobe')
                self.assertEqual(read.call_count, 3)

    def test_failed_probe_can_be_retried(self):
        raw = b'{"streams":[{"codec_type":"video","duration":"1"}]}'
        with TemporaryDirectory() as folder:
            source = Path(folder) / 'sample.mp4'
            source.touch()
            with patch.object(engine, '_probe_media', side_effect=[ValueError('offline drive'), raw]) as probe:
                with batch_probe_session(), preparation_probes():
                    with self.assertRaisesRegex(ValueError, 'offline drive'):
                        engine.probe(source, 'ffprobe')
                    self.assertEqual(engine.probe(source, 'ffprobe')['duration'], 1.)
                    self.assertEqual(engine.probe(source, 'ffprobe')['duration'], 1.)
                self.assertEqual(probe.call_count, 2)

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Explicit FFmpeg required')
    def test_reused_text_does_not_change_export_pixels_or_audio(self):
        ffmpeg = os.environ['NODE_FFMPEG']
        with TemporaryDirectory() as folder:
            root = Path(folder)
            state, job = video_fixture(root, ffmpeg, 360, 640, 1.75, 4.2)
            digests, draws = [], []
            from app_plugins.builtin.batch_text_video import captions
            actual = captions.static_planes

            def uncached_planes(*args, **kwargs):
                return actual(*args)

            for split in (uncached_planes, actual):
                with patch.object(captions, 'static_planes', side_effect=split), \
                     patch.object(layout, '_render_component', wraps=layout._render_component) as raster:
                    with engine.prepare_static_text(job, state, root / 'scratch') as prepared:
                        prepared.encode()
                        output = prepared.publish()
                    draws.append(sum(call.args[0]['id'] == 'synthetic-title' for call in raster.call_args_list))
                digests.append([ffmpeg_run(ffmpeg, '-i', output, '-map', f'0:{kind}', '-f', 'framemd5', '-')
                                for kind in ('v', 'a')])
            self.assertEqual(digests[0], digests[1])
            self.assertEqual(draws, [2, 1])
