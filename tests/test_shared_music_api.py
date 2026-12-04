import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import get_ident
import unittest
from unittest.mock import patch
import wave

from app_plugins.builtin.batch_text_video import engine, shared_music, shared_music_api
from app_plugins.builtin.batch_text_video.music_preparation import music_key
from app_plugins.builtin.batch_text_video.store import Store, fresh_state


class SharedMusicAPITests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = Store(self.root / 'private')
        binding = patch.object(shared_music_api, 'Store', return_value=self.store)
        binding.start()
        self.addCleanup(binding.stop)

    def audio(self, name, seconds):
        path = self.root / f'{name}.wav'
        with wave.open(str(path), 'wb') as stream:
            stream.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            stream.writeframes(b'\x11\x00' * round(seconds * 8000))
        return path

    def save(self, records, *, next_id='', indexed=False, skip_silence=False):
        state = fresh_state()
        state['settings'].update(ffmpeg_path=os.environ.get('NODE_FFMPEG', ''), skip_silence=skip_silence)
        self.store.save(state, 0)
        pool = shared_music.fresh()
        pool['next_id'] = next_id
        pool['items'] = [{'id': name, 'path': str(path), 'cursor': .75, 'audio_key': 'owned-by-export'}
                         for name, path in records]
        pool = self.store.save_shared_music(pool, 0)
        if indexed:
            self.store.enable_indexed_storage()
        return pool

    def test_missing_store_has_no_libraries_and_does_not_create_directory(self):
        self.assertEqual(shared_music_api.list_libraries(), [])
        with self.assertRaises(ValueError):
            shared_music_api.select_music_segment(shared_music.ID, 1)
        self.assertFalse(self.store.directory.exists())

    def test_legacy_saved_library_and_explicit_empty_list(self):
        state = fresh_state()
        self.store.save(state, 0)
        raw = json.loads(self.store.path.read_text(encoding='utf-8'))
        legacy = raw.pop(shared_music.KEY)[0]
        raw['shared_music'] = legacy
        self.store.path.write_text(json.dumps(raw), encoding='utf-8')
        before = self.store.path.read_bytes()
        self.assertEqual(shared_music_api.list_libraries(), [{'id': legacy['id'], 'name': legacy['name']}])
        self.assertEqual(self.store.path.read_bytes(), before)

        raw[shared_music.KEY] = []
        self.store.path.write_text(json.dumps(raw), encoding='utf-8')
        self.assertEqual(shared_music_api.list_libraries(), [])

        raw.pop(shared_music.KEY)
        raw.pop('shared_music')
        self.store.path.write_text(json.dumps(raw), encoding='utf-8')
        self.assertEqual(shared_music_api.list_libraries(), [])

    def test_invalid_duration_and_unknown_id(self):
        for value in (True, 0, -1, float('inf'), float('nan'), 10**400, '2', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                shared_music_api.select_music_segment(shared_music.ID, value)
        self.save([])
        with self.assertRaises(ValueError):
            shared_music_api.select_music_segment('shared:music:unknown', 1)
        self.assertIsNone(shared_music_api.select_music_segment(shared_music.ID, 1))

    @unittest.skipUnless(os.environ.get('NODE_FFMPEG'), 'Explicit FFmpeg required')
    def test_selects_existing_original_in_rotation_and_avoids_recent_items(self):
        a, b = self.audio('a', 4), self.audio('b', 5)
        short = self.audio('short', 1)
        broken = self.root / 'bad.wav'
        broken.write_bytes(b'invalid file')
        missing = self.root / 'missing.wav'
        pool = self.save([('a', a), ('short', short), ('missing', missing), ('broken', broken), ('b', b)],
                         next_id='short', indexed=True)
        extra = self.store.create_shared_music('第二库')
        database_before = self.store.database.path.read_bytes()
        state_before = copy.deepcopy(self.store.load())
        expected_libraries = [{'id': value['id'], 'name': value['name']} for value in (pool, extra)]
        self.assertEqual(shared_music_api.list_libraries(), expected_libraries)

        first = shared_music_api.select_music_segment(pool['id'], 2)
        info = b.stat()
        self.assertEqual(first, {'pool_id': pool['id'], 'item_id': 'b', 'source_path': str(b),
                                 'source_in_seconds': 0., 'available_seconds': 5.,
                                 'source_fingerprint': {'size': info.st_size, 'mtime_ns': info.st_mtime_ns}})
        second = shared_music_api.select_music_segment(pool['id'], 4, avoid_item_ids=(first['item_id'],))
        self.assertEqual((second['item_id'], second['available_seconds']), ('a', 4.))
        repeat = shared_music_api.select_music_segment(pool['id'], 4.5, avoid_item_ids=('b',))
        self.assertEqual(repeat['item_id'], 'b')
        self.assertIsNone(shared_music_api.select_music_segment(pool['id'], 8))
        self.assertEqual(self.store.load(), state_before)
        self.assertEqual(self.store.database.path.read_bytes(), database_before)
        self.assertFalse(list(self.root.rglob('*.flac')))
        self.assertFalse(list(self.root.rglob('music-cache')))

    def test_existing_duration_uses_original_not_edited_length_and_skips_unreadable(self):
        a, b = self.audio('a', 4), self.audio('b', 4)
        pool = self.save([('a', a), ('b', b)], skip_silence=True)
        settings = self.store.load()['settings']
        cache = self.store.directory / 'music-cache'
        cache.mkdir()
        for path in (a, b):
            key = music_key(path, settings)
            metadata = {'version': 1, 'source_duration': 4., 'ranges': [[.5, 1.5], [3., 4.]]}
            (cache / (key + '.index.json')).write_text(json.dumps(metadata), encoding='utf-8')
        real_open = Path.open

        def deny_first(path, *args, **kwargs):
            if path == a:
                raise PermissionError(path)
            return real_open(path, *args, **kwargs)

        before = self.store.path.read_bytes()
        with patch.object(Path, 'open', deny_first), \
             patch.object(engine, 'resolve_tools', side_effect=AssertionError('probe should not be needed')):
            segment = shared_music_api.select_music_segment(pool['id'], 3)
        self.assertEqual((segment['item_id'], segment['source_in_seconds'], segment['available_seconds']), ('b', 0., 4.))
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_probes_on_background_thread_and_rechecks_replaced_source(self):
        path = self.audio('sample', 4)
        pool = self.save([('x', path)])
        caller = get_ident()
        workers = []

        def probe(source, _ffprobe, *, audio_only):
            self.assertEqual(source, path)
            self.assertTrue(audio_only)
            workers.append(get_ident())
            with wave.open(str(source), 'rb') as stream:
                return {'audio': True, 'duration': stream.getnframes() / stream.getframerate()}

        with patch.object(engine, 'resolve_tools', return_value=('ffmpeg', 'fake-ffprobe')), \
             patch.object(engine, 'probe', side_effect=probe):
            self.assertIsNotNone(shared_music_api.select_music_segment(pool['id'], 3))
            self.assertIsNotNone(shared_music_api.select_music_segment(pool['id'], 3))
            self.audio('sample', 1)
            self.assertIsNone(shared_music_api.select_music_segment(pool['id'], 3))
        self.assertEqual(len(workers), 2)
        self.assertNotIn(caller, workers)
