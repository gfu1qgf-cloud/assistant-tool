"""Exact-content checks shared by the preview and the bulk sorter."""
import os
from pathlib import Path

from qt_compat import QtCore
from model.AppDataStorage import application_storage, data_directory, data_file
from model.MaterialDuplicateIndex import MaterialDuplicateIndex
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable
from model.TaskFileDrop import local_file_stamp, local_resource_source, move_previewed_file
from model.TaskResultFileGuard import read_without_writer
from model.VideoHelper import VIDEO_EXTS

VIDEO_TYPES = frozenset(VIDEO_EXTS)
RECOVERY_FOLDER = "分拣重复件（可恢复）"


class RecycleUnavailable(OSError):
    """The OS did not confirm a move to its recycle bin."""


def is_recovery_folder(path):
    return any(part.casefold() == RECOVERY_FOLDER.casefold() for part in Path(path).parts)


def media_files(folder, types, check):
    """Walk an approved tree without traversing links/junctions."""
    if is_recovery_folder(folder):
        return
    for root, dirs, names in os.walk(folder, followlinks=False):
        check()
        parent = Path(root)
        safe_dirs = []
        for name in sorted(dirs, key=str.casefold):
            if name.casefold() == RECOVERY_FOLDER.casefold():
                continue
            try:
                no_reparse(parent / name, parent)
            except (OSError, ValueError):
                continue
            safe_dirs.append(name)
        dirs[:] = safe_dirs
        for name in sorted(names, key=str.casefold):
            path = parent / name
            if path.suffix.casefold() in types:
                yield path


def _inspect(path):
    # The inventory index also handles downloaded/remote material; here we
    # restrict it to ordinary local files under link-free paths.
    path = Path(path)
    no_reparse(path, path.anchor)
    return local_resource_source(path)[1]


def _send_to_trash(source):
    file = QtCore.QFile(str(source))
    if not file.moveToTrash():
        raise RecycleUnavailable(file.errorString())


def _fd_stamp(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _recoverable_move(source, stamp, verify, check, storage):
    """Keep a recoverable copy on the same volume instead of deleting it."""
    folder = source.parent / RECOVERY_FOLDER
    no_reparse(folder, source.anchor)
    if storage.check(folder, write=True) != folder:
        raise ValueError('暂存目录已重定向。')
    # Don't rename a still-open download even if Windows would allow it.
    with read_without_writer(source) as fd:
        if _fd_stamp(fd) != stamp:
            raise ValueError('源视频已变化。')
    check()
    verify()
    data_directory(folder).ensure(parents=False, exist_ok=True)
    no_reparse(folder, source.anchor)
    info = folder.stat()
    identity = (info.st_dev, info.st_ino)
    if info.st_dev != stamp[0]:
        raise ValueError('暂存目录不在源视频所在卷。')

    def verify_destination():
        verify()
        no_reparse(folder, source.anchor)
        current = folder.stat()
        if (current.st_dev, current.st_ino) != identity or storage.check(folder, write=True) != folder:
            raise ValueError('暂存目录在操作期间发生变化。')

    path, note = move_previewed_file(source, folder, stamp, verify_destination, check)
    if note:
        raise OSError(note)
    return path


def recycle_duplicate(source, keeper, project, expected_stamp, check, verify=lambda: None):
    """Trash a proven duplicate; return its recoverable path if the bin fails."""
    source, keeper, project = map(Path, (source, keeper, project))
    if (source == keeper or not all(path.is_absolute() for path in (source, keeper, project))
            or source.is_relative_to(project) or not keeper.is_relative_to(project)
            or is_recovery_folder(source.parent)
            or source.suffix.casefold() not in VIDEO_TYPES or keeper.suffix.casefold() not in VIDEO_TYPES):
        raise ValueError('只能清理来源目录的重复视频，必须保留任务目录中的一份。')
    storage = application_storage()

    def stamps():
        no_reparse(source, source.anchor)
        no_reparse(keeper, keeper.anchor)
        if storage.check(source) != source or storage.check(keeper) != keeper:
            raise ValueError('视频路径已变化，未清理。')
        return local_file_stamp(source), local_file_stamp(keeper)

    check()
    verify()
    source_stamp, keeper_stamp = stamps()
    if source_stamp != tuple(expected_stamp) or not source_stamp[2] or source_stamp[2] != keeper_stamp[2]:
        raise ValueError('视频或要保留的副本已变化，未清理。')

    def verify_copies():
        check()
        verify()
        if stamps() != (source_stamp, keeper_stamp):
            raise ValueError('视频在清理前发生变化，原件保留。')
        if storage.check(source, write=True) != source:
            raise ValueError('来源路径已变化，原件保留。')
    # Do not rely on the preview hash for this destructive step. Keep the
    # retained copy open while rechecking and trashing the source.
    with data_file(keeper).open('rb') as kept:
        with data_file(source).open('rb') as incoming:
            if (_fd_stamp(incoming.fileno()), _fd_stamp(kept.fileno())) != (source_stamp, keeper_stamp):
                raise ValueError('视频在清理前发生变化，原件保留。')
            while True:
                check()
                block = incoming.read(4 * 1024 * 1024)
                if block != kept.read(4 * 1024 * 1024):
                    raise ValueError('文件内容已不同，原件保留。')
                if not block:
                    break
        verify_copies()
        try:
            _send_to_trash(source)
        except RecycleUnavailable as error:
            try:
                return _recoverable_move(source, source_stamp, verify_copies, check, storage)
            except StorageUnavailable:
                raise
            except (OSError, ValueError) as fallback_error:
                raise OSError(f'系统回收站不可用（{error}），未能暂存；请检查原位置：{fallback_error}') from fallback_error
    return None


class VideoDuplicates:
    def __init__(self, check):
        self.check = check
        self._batch = self._index()
        self._targets = {}

    def _index(self):
        return MaterialDuplicateIndex((), check=self.check, inspect=_inspect)

    def batch_copy(self, source):
        return self._batch.find_same_content(source, strict=True)

    def target_copy(self, source, target):
        target = Path(target).absolute()
        index = self._targets.get(target)
        if index is None:
            no_reparse(target, target.anchor)
            if not target.is_dir():
                raise ValueError('目标目录不可用，无法完成查重。')
            index = self._index()
            for candidate in media_files(target, VIDEO_TYPES, self.check):
                self.check()
                index.register(candidate)
            self._targets[target] = index
        return index.find_same_content(source, strict=True)

    def remember_candidate(self, path):
        self._batch.register(path)

    def remember_placed(self, target, path):
        self.remember_candidate(path)
        self._targets[Path(target).absolute()].register(path)
