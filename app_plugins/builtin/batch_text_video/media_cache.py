"""Own disposable media until every renderer/player using it has finished.

Each session gets one unique directory, reused across task output folders.
Cleanup never scans shared caches, user
sources, saved mattes or outputs, so independent batches cannot delete inputs
belonging to another renderer.
"""
from contextlib import ExitStack
import os
from pathlib import Path
import threading

from model.AppDataStorage import data_directory, data_io
from model.MediaStorage import CACHE_DIRECTORY, private_volume_path, require_media_output


def _on_system_drive(path):
    system = os.environ.get('SystemDrive', Path(os.environ.get('SystemRoot', '')).drive)
    return bool(system and path.drive.casefold() == system.casefold())


def choose_root(preferred, settings, *, source='', voice='', destination=None):
    def cache_at(directory):
        path = Path(directory).expanduser().resolve()
        # Playback already writes into this cache. Reuse its top-level root.
        for parent in (path, *path.parents):
            if parent.name == 'batch-text-video' and parent.parent.name == CACHE_DIRECTORY:
                return parent
        return path/CACHE_DIRECTORY/'batch-text-video'

    def open_root(root):
        require_media_output(root)
        data_directory(root).ensure(parents=True, exist_ok=True)
        return root

    configured = settings.get('media_cache_directory', '')
    if configured:
        directory = Path(configured).expanduser()
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError('媒体缓存目录不存在或不可用：'+str(directory))
        return open_root(cache_at(directory))

    # Use the common material folder before per-task output folders when the
    # application's data root is protected. Never stop at a full first choice.
    preferred = Path(preferred).resolve()
    candidates = [preferred]
    for anchor in (Path(source).parent if source else None, settings.get('output_dir'),
                   Path(voice).parent if voice else None, destination):
        if anchor:
            candidates.append(cache_at(anchor))
    roots = sorted(dict.fromkeys(candidates), key=_on_system_drive)
    errors = []
    for root in roots:
        if private_volume_path(root):
            continue
        try:
            return open_root(root)
        except OSError as error:
            errors.append(str(error))
    detail = '\n'.join(errors)
    raise OSError('没有可用的媒体缓存目录，请在渲染设置中选择空间充足的非加密目录。'
                  + ('\n'+detail if detail else ''))


class MediaCacheSession:
    def __init__(self):
        self._scope = ExitStack()
        self._directories = {}
        self._lock = threading.Lock()

    def directory(self, preferred, *, keep=True):
        root = Path(preferred)
        if keep:
            return root
        with self._lock:
            volume = root.resolve().anchor.casefold()
            if volume not in self._directories:
                require_media_output(root)
                data_directory(root).ensure(parents=True, exist_ok=True)
                folder = self._scope.enter_context(data_io.TemporaryDirectory(
                    prefix='temporary-', dir=str(root), ignore_cleanup_errors=True))
                self._directories[volume] = Path(folder)
            return self._directories[volume]

    def close(self):
        with self._lock:
            self._scope.close()
            self._directories.clear()
