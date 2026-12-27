"""Read the batch video plugin's shared music without reserving a track."""

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import math
from numbers import Real
import os
from pathlib import Path
import stat
from subprocess import TimeoutExpired

from model.AppDataStorage import data_file
from model.PrivateDataPaths import remap_path_fields

from . import shared_music
from .store import DEFAULTS, Store

__all__ = ['list_libraries', 'select_music_segment']

_PROBES = ThreadPoolExecutor(max_workers=2, thread_name_prefix='SharedMusicProbe')
_SILENCE_KEYS = ('skip_silence', 'silence_db', 'silence_seconds')


def list_libraries():
    """Return IDs and names of persisted shared music libraries in display order."""
    _, libraries, _ = _snapshot()
    return [{'id': pool['id'], 'name': pool['name']} for pool in libraries]


def select_music_segment(pool_id, duration_seconds, *, avoid_item_ids=()):
    """Select a continuous segment of an original track, starting at zero.

    This synchronous API waits for the metadata worker on a cache miss. Call
    it from the caller's background job when using it from a Qt interface.
    Pass IDs used earlier in a batch to prefer other tracks in the same pool.
    """
    requested = _positive_seconds(duration_seconds)
    if requested is None:
        raise ValueError('请求的音乐时长须为有限正数（秒）。')
    if not shared_music.is_shared(pool_id):
        raise ValueError('共享音乐库已删除或不存在。')
    directory, libraries, settings = _snapshot(include_settings=True)
    pool = next((value for value in libraries if value['id'] == pool_id), None)
    if pool is None:
        raise ValueError('共享音乐库已删除或不存在。')

    items = pool['items']
    start = next((i for i, item in enumerate(items) if item['id'] == pool['next_id']), 0)
    ordered = items[start:] + items[:start]
    avoid = set(avoid_item_ids)
    ordered.sort(key=lambda item: item['id'] in avoid)
    ffprobe = None
    for item in ordered:
        try:
            path = Path(item['path']).resolve(strict=True)
            initial = path.stat()
            if not stat.S_ISREG(initial.st_mode) or initial.st_size == 0:
                continue
            # A valid cache entry can't tell us if access to the original was lost.
            with data_file(path).open('rb') as source:
                if not source.read(1):
                    continue
            duration = _known_duration(path, directory, settings)
            if duration is None:
                if ffprobe is None:
                    from .engine import resolve_tools
                    try:
                        _, ffprobe = resolve_tools(settings['ffmpeg_path'])
                    except (OSError, ValueError):
                        ffprobe = ''
                if not ffprobe:
                    continue
                duration = _PROBES.submit(_probe_duration, path, _signature(initial), ffprobe).result()
            if duration >= requested and _signature(path.stat()) == _signature(initial):
                return {'pool_id': pool_id, 'item_id': item['id'], 'source_path': str(path),
                        'source_in_seconds': 0.0, 'available_seconds': duration,
                        'source_fingerprint': {'size': initial.st_size, 'mtime_ns': initial.st_mtime_ns}}
        except (OSError, RuntimeError, ValueError, TimeoutExpired):
            continue  # Missing, unreadable, changed or invalid original media.
    return None


def _snapshot(*, include_settings=False):
    # Use the canonical store, but read the header directly so an old or missing
    # library field never materializes the default library from Store.load().
    store = Store()
    with store._transaction() as database:
        if database is None:
            source = data_file(store.path)
            state = source.read_json(encoding='utf-8-sig') if source.exists() else {}
        else:
            state = database.header()
        if shared_music.KEY not in state and 'shared_music' not in state:
            return store.directory, [], {}
        libraries = shared_music.normalize(state)
        settings = {}
        if include_settings and libraries:
            project = database.project(state['active_profile']) if database is not None else state
            values = project.get('settings', {})
            settings = {key: values.get(key, DEFAULTS[key]) for key in (*_SILENCE_KEYS, 'output_dir')}
            settings['ffmpeg_path'] = state.get('render_settings', {}).get('ffmpeg_path',
                                                                         values.get('ffmpeg_path', ''))
    return store.directory, remap_path_fields(libraries, {'path'}), settings


def _positive_seconds(value):
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _known_duration(path, directory, settings):
    """Reuse only metadata keyed to the current original file fingerprint."""
    from model.MediaStorage import CACHE_DIRECTORY
    from .music_preparation import music_key

    roots = [directory / 'music-cache']
    output = Path(settings['output_dir'])
    anchors = ([output] if output.is_absolute() else []) + [path.parent]
    roots.extend(anchor / CACHE_DIRECTORY / 'batch-text-video' / 'music-cache' for anchor in anchors)
    options = [settings]
    if settings['skip_silence']:
        options.append({**settings, 'skip_silence': False})
    for key in (music_key(path, option) for option in options):
        for root in dict.fromkeys(roots):
            for suffix in ('.index.json', '.json'):
                try:
                    metadata = data_file(root / (key + suffix)).read_json()
                except (OSError, ValueError):
                    continue
                if not isinstance(metadata, dict):
                    continue
                if suffix == '.index.json' and metadata.get('version') == 1:
                    duration = _positive_seconds(metadata.get('source_duration'))
                elif suffix == '.json' and metadata.get('direct') is True:
                    duration = _positive_seconds(metadata.get('duration'))
                else:
                    continue
                if duration is not None:
                    return duration
    return None


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=512)
def _probe_duration(path, fingerprint, ffprobe):
    from .engine import probe

    info = probe(path, ffprobe, audio_only=True)
    if not info['audio'] or _signature(os.stat(path)) != fingerprint:
        raise ValueError('无法读取稳定的源音轨。')
    return info['duration']
