"""Share input-only FFprobe results for unchanged media within one export batch."""
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
import os
import stat
from threading import Lock


_batch_cache = ContextVar('batch_video_probe_cache', default=None)
_active_cache = ContextVar('batch_video_input_probe_cache', default=None)
_MAX_ENTRIES = 128
_MAX_RESULT_BYTES = 64 * 1024


@contextmanager
def batch_probe_session():
    token = _batch_cache.set(_InputCache())
    try:
        yield
    finally:
        _batch_cache.reset(token)


@contextmanager
def preparation_probes():
    token = _active_cache.set(_batch_cache.get() or _InputCache())
    try:
        yield
    finally:
        _active_cache.reset(token)


def read_probe(path, ffprobe, read):
    cache = _active_cache.get()
    if cache is None:
        return read(path, ffprobe)
    key = _signature(path, ffprobe)
    return cache.get(key, path, ffprobe, read) if key is not None else read(path, ffprobe)


def _signature(path, ffprobe):
    try:
        name = os.fspath(path)
        info = os.stat(name)
    except (TypeError, OSError, ValueError):
        return None
    if stat.S_ISREG(info.st_mode) and info.st_ino:
        cwd = '' if os.path.isabs(name) else os.getcwd()
        return ffprobe, cwd, name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return None


class _InputCache:
    def __init__(self):
        self.lock = Lock()
        self.ready = OrderedDict()
        self.pending = {}

    def get(self, key, path, ffprobe, read):
        with self.lock:
            if key in self.ready:
                self.ready.move_to_end(key)
                return self.ready[key]
            pending = self.pending.get(key)
            if pending is None:
                owner = True
                pending = self.pending[key] = Future()
            else:
                owner = False
        if not owner:
            result = pending.result()
            return result if _signature(path, ffprobe) == key else read(path, ffprobe)
        try:
            result = read(path, ffprobe)
            if len(result) <= _MAX_RESULT_BYTES and _signature(path, ffprobe) == key:
                with self.lock:
                    self.ready[key] = result
                    if len(self.ready) > _MAX_ENTRIES:
                        self.ready.popitem(last=False)
            pending.set_result(result)
            return result
        except BaseException as error:
            pending.set_exception(error)
            raise
        finally:
            with self.lock:
                del self.pending[key]
