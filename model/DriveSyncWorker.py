"""Detached Google Drive sync worker. A GUI process never owns its lifetime."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes as C
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from app_paths import APP_ROOT
from model.AppDataStorage import ApplicationStorage
from model.DriveCloudFiles import Connection, NativeCloud, BLOCK
from model.DriveVideoSync import (AUTHORIZATION, OWNER, PURPOSE, ID, MARGIN, DriveRemote,
                                   apply_changes, identity, matches, project, protect_directory, root_stamp, suffixes)
from model.GoogleAccounts import GoogleAccountManager, load_google_service
from model.GoogleAuthorizationRegistry import GoogleAuthorizationRegistry
from model.OfflineMode import OFFLINE_ENV_KEY, offline_setting

INTERVAL = 10


class StopSync(Exception):
    pass


def directory(storage):
    return storage.for_plugin(OWNER).directory('cloud_sync')


def read(directory, name, default=None):
    file = directory.file(name)
    return file.read_json() if file.exists() else default


def worker_command(data_root, profile_id=None):
    worker = ['--drive-sync-worker', str(data_root)]
    if profile_id is not None:
        worker.append(profile_id)
    return [sys.executable, *([] if getattr(sys, 'frozen', False) else [str(APP_ROOT/'main.py')]), *worker]


def launch(data_root, profile_id=None):
    env = os.environ.copy()
    # PyInstaller must unpack/use independent runtime resources rather than
    # sharing a temporary directory that belongs to the GUI bootloader.
    env['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    command = worker_command(data_root, profile_id) if profile_id is not None else worker_command(data_root)
    return subprocess.Popen(command, cwd=str(APP_ROOT), env=env, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS)


def mutex_api():
    dll = C.WinDLL('kernel32', use_last_error=True, winmode=0x800)
    for name, args, result in (
        ('CreateMutexW', [C.c_void_p, C.c_int, C.c_wchar_p], C.c_void_p),
        ('OpenMutexW', [C.c_uint32, C.c_int, C.c_wchar_p], C.c_void_p),
        ('WaitForSingleObject', [C.c_void_p, C.c_uint32], C.c_uint32),
        ('ReleaseMutex', [C.c_void_p], C.c_int), ('CloseHandle', [C.c_void_p], C.c_int)):
        method = getattr(dll, name)
        method.argtypes, method.restype = args, result
    return dll


def mutex_name():
    return 'Local\\LZX.DriveSync.' + hashlib.sha256(str(APP_ROOT).casefold().encode()).hexdigest()


def worker_running():
    if os.name != 'nt':
        return False
    dll = mutex_api()
    handle = dll.OpenMutexW(0x100000, False, mutex_name())
    if handle:
        dll.CloseHandle(handle)
        return True
    return False


@contextmanager
def singleton():
    dll = mutex_api()
    handle = dll.CreateMutexW(None, False, mutex_name())
    if not handle:
        raise OSError('不能创建后台同步进程锁。')
    owned = dll.WaitForSingleObject(handle, 0) in (0, 0x80)
    try:
        yield owned
    finally:
        if owned:
            dll.ReleaseMutex(handle)
        dll.CloseHandle(handle)


def open_storage(requested, profile_id=None):
    from model.ProtectedStorage import (read_bootstrap, read_marker, VolumeSession, StorageUnavailable,
                                        active_volume_id, same_storage_marker, valid_identity)
    from model.StorageProfiles import read_profiles
    from model.PrivateDataCatalog import PROFILE_INDEX, no_reparse
    from model.VeraCryptVolumes import VeraCryptVolumes
    bootstrap = read_bootstrap(APP_ROOT)
    if profile_id is not None:
        if not valid_identity(profile_id, 32):
            raise ValueError('后台同步的配置身份无效。')
        if bootstrap is None or bootstrap['storage_id'] != profile_id:
            profile = next((p for p in read_profiles(APP_ROOT, bootstrap) if p.storage_id == profile_id), None)
            if profile is None:
                raise StorageUnavailable('后台同步所用的加密配置未登记。')
            bootstrap = profile.binding
    if bootstrap is None:
        if os.path.lexists(APP_ROOT / PROFILE_INDEX):
            raise StorageUnavailable('后台同步未指定加密配置，不能改用程序目录。')
        if requested != APP_ROOT:
            raise ValueError('非加密模式只能使用程序的既有数据目录。')
        return ApplicationStorage(APP_ROOT)
    if requested != Path(requested.anchor) / 'AssistantToolData':
        raise ValueError('后台只接受已绑定的加密数据目录。')
    provider = VeraCryptVolumes()
    volume = provider.verify(requested.anchor, identity=active_volume_id(bootstrap))
    no_reparse(requested, Path(volume.root))
    marker = read_marker(requested)
    if not same_storage_marker(marker, bootstrap):
        raise StorageUnavailable('加密卷身份与原绑定不一致。')
    # Reuse the existing guarded credential file, not a copy or a token in IPC.
    return ApplicationStorage(requested, guard=VolumeSession(provider, volume, requested, marker=marker))


def settings(value, storage):
    if not isinstance(value, dict) or not isinstance(value.get('google'), dict):
        raise ValueError('本地同步配置缺失。')
    if value['google'].get('authorization_id') != OWNER+'.'+PURPOSE:
        raise ValueError('本地同步缺少专用 Google 只读授权。')
    if (not isinstance(value.get('folder'), str) or not ID.fullmatch(value['folder']) or
            not isinstance(value.get('id'), str) or len(value['id']) != 32 or
            not all(char in '0123456789abcdef' for char in value['id'])):
        raise ValueError('本地同步配置中的标识不正确。')
    root = Path(value['root'])
    if root.is_relative_to(storage.root) or storage.root.is_relative_to(root):
        raise ValueError('同步目录必须与程序数据目录隔离。')
    if root_stamp(root) != value.get('root_stamp'):
        raise ValueError('同步目录所在磁盘或目录身份已变化；未接管新目录。')
    return root, suffixes(value.get('suffixes', ''))


def concise(error):
    # SDK exception bodies often include URLs and tokens. Never log them to disk.
    from google.auth.exceptions import GoogleAuthError
    from googleapiclient.errors import HttpError
    if isinstance(error, HttpError):
        status = int(error.resp.status)
        return {401:'Google 登录已失效，请在网盘助手重新授权。',
                403:'Google 拒绝读取；请检查账号权限及 Drive API 配额。',
                404:'云端文件或目录无法访问；本地内容保留。'}.get(status, f'Google 请求失败（HTTP {status}），稍后重试。')
    if isinstance(error, GoogleAuthError):
        return '无法核对 Google 授权，请检查网络或重新登录。'
    from requests import RequestException
    if isinstance(error, RequestException):
        return '连接 Google Drive 超时或中断，稍后重试。'
    return str(error)[:220] if isinstance(error, (OSError, ValueError, RuntimeError)) else type(error).__name__


class Guard:
    def __init__(self, disk, store, profile):
        self.disk, self.store, self.profile = disk, store, profile
        self.mode_file = disk.file_at(disk.root/'config.json')
        self.checked = 0.

    def check(self, force=False):
        self.disk.check()
        if not force and time.monotonic()-self.checked < .5:
            return
        saved = read(self.store, 'settings.json')
        if not saved or not saved.get('enabled') or saved.get('id') != self.profile:
            raise StopSync()
        if offline_setting(os.environ.get(OFFLINE_ENV_KEY)) or (
                self.mode_file.exists() and offline_setting(self.mode_file.read_json(encoding='utf-8-sig').get('offline_mode'))):
            raise ValueError('程序处于离线模式，后台暂不联网。')
        self.checked = time.monotonic()


def synchronize(storage, cfg, native=None, *, request=load_google_service, interval=INTERVAL, cycle_limit=None):
    store = directory(storage)
    root, _ = settings(cfg, storage)
    guard = Guard(storage, store, cfg['id'])
    guard.check(force=True)
    native = native or NativeCloud()
    native.register(root, ('lzx-sync:'+cfg['id']).encode('ascii'))
    journal = read(store, 'index.json', {})
    if journal.get('profile') != cfg['id']:
        journal = {}
    rows, published = journal.get('rows', {}), journal.get('published', {})
    cursor, shared = journal.get('cursor'), journal.get('shared', '')
    state = {'active': rows, 'errors': [], 'cached': set(), 'read_error': ''}

    def status(message, *, running=True, pending=None):
        problems = ([state['read_error']] if state['read_error'] else []) + state['errors']
        store.file('status.json').write_json(dict(profile=cfg['id'], pid=os.getpid(), running=running,
            message=message, files=sum(not row['folder'] for row in state['active'].values()),
            problems=problems[:8], updated=time.time(), pending=pending))

    registry = GoogleAuthorizationRegistry()
    registry.register(OWNER, AUTHORIZATION)
    accounts = GoogleAccountManager(storage, registry=registry)

    @contextmanager
    def cloud():
        guard.check(force=True)
        service = request(cfg['google'], manager=accounts)
        try:
            yield DriveRemote(service)
        finally:
            http = service._http
            http.close()

    @contextmanager
    def range_for(raw, size):
        guard.check(force=True)
        key, _, _digest = raw.decode('ascii').partition(':')
        row = state['active'].get(key)
        if row is None or row['folder'] or row['link'] or identity(row) != raw or row['size'] != size:
            raise OSError('旧版、已移除或无权读取的文件不会继续下载。')
        def check():
            guard.check()
            new_row = state['active'].get(key)
            if not new_row or new_row['link'] or identity(new_row) != raw:
                raise OSError('文件已撤出同步范围或发生版本变化，停止下载。')
            if shutil.disk_usage(root).free < MARGIN:
                raise OSError('同步盘可用空间不足（保留 256 MiB），已暂停下载。')
        with cloud() as remote, remote.ranges(row, check) as read_range:
            yield read_range
        state['read_error'] = ''

    def record_read_error(error):
        if not isinstance(error, StopSync):
            state['read_error'] = concise(error)

    connection = Connection(native, root, range_for, record_read_error)
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='drive-prefetch')
    queue, future, waiting = {}, None, {}

    def prefetch(key, record, row):
        path = root / record['path']
        remote_id = identity(row)
        guard.check(force=True)
        with protect_directory(root, path.parent, native, cfg['root_stamp']):
            current, disk, clean, pin = native.file_info(path)
            if remote_id != current or not clean:
                raise OSError('本地文件已变化或被修改；没有覆盖。')
            size = row['size']
            if disk < size:
                if shutil.disk_usage(root).free < max(MARGIN, size-disk + MARGIN):
                    raise OSError('同步盘空间不足，保留现有文件；请调整本地目录或后缀。')
                for offset in range(0, size, 16 * BLOCK):
                    guard.check()
                    native.hydrate(path, remote_id, offset, min(16 * BLOCK, size-offset))
            if pin != 1:
                guard.check()
                native.pin(path, remote_id)
        return key

    command, failures, cycles, next_poll = None, 0, 0, 0.
    next_projection = 0.
    status('后台已启动，正在核对目录…')
    try:
        while cycle_limit is None or cycles < cycle_limit:
            guard.check(force=True)
            current = read(store, 'settings.json')
            root_now, filters = settings(current, storage)
            if root_now != root or current['folder'] != cfg['folder'] or current['google'] != cfg['google']:
                raise StopSync()
            if future and future[1].done():
                key, result = future
                future = None
                try:
                    result.result()
                    state['cached'].add(key)
                    waiting.pop(key, None)
                except StopSync:
                    raise
                except Exception as error:
                    waiting[key] = time.monotonic() + 60
                    state['errors'] = [concise(error)] + state['errors'][:7]
            now = time.monotonic()
            if current.get('command') != command or now >= next_poll:
                command = current.get('command')
                cycles += 1
                try:
                    original = rows
                    with cloud() as remote:
                        if not cursor:
                            folder = remote.get(cfg['folder'])
                            if not folder['folder'] or folder['trashed']:
                                raise ValueError('所选 Drive 目录不可用。')
                            shared = folder['drive']
                            initial = remote.start(shared)  # snapshot before directory scan
                            rows = remote.tree(cfg['folder'], shared, guard.check)
                            next_cursor = initial
                        else:
                            changes, next_cursor = remote.changes(cursor, shared, guard.check)
                            if changes:
                                rows = apply_changes(rows, changes, cfg['folder'], remote, shared, guard.check)
                    if rows != original or now >= next_projection:
                        state['active'] = rows
                        published, errors = project(rows, published, cfg['folder'], root, native, guard.check,
                                                    cfg['root_stamp'])
                        state['errors'] = errors
                        next_projection = time.monotonic() + 60 if errors else float('inf')
                    if next_cursor != cursor or rows != original or journal.get('published') != published:
                        journal = dict(profile=cfg['id'], cursor=next_cursor, shared=shared, rows=rows, published=published)
                        store.file('index.json').write_json(journal, separators=(',', ':'))
                    cursor, failures = next_cursor, 0
                    queue = {}
                    for key, record in published.items():
                        row = rows.get(key)
                        if row and not row['folder'] and not row['link'] and record['version'] == row['version'] and matches(row['name'], filters):
                            ref = key, row['version'], record['path']
                            if ref not in state['cached'] and (future is None or future[0] != ref):
                                queue[ref] = (record, row)
                    status('正在同步；未匹配的文件仅在线。', pending=len(queue)+(future is not None))
                    next_poll = time.monotonic()+interval
                except StopSync:
                    raise
                except Exception as error:
                    failures += 1
                    # Do not claim downloads are current if the cloud scan failed.
                    queue.clear()
                    status(concise(error))
                    next_poll = time.monotonic()+min(120, interval*(2**min(4, failures)))
            if future is None:
                candidate = next((ref for ref in queue if waiting.get(ref,0) <= now), None)
                if candidate is not None:
                    record, row = queue.pop(candidate)
                    future = candidate, pool.submit(prefetch, candidate, record, row)
            if cycle_limit is None:
                time.sleep(.4)
    finally:
        connection.stop.set()
        try:
            pool.shutdown(cancel_futures=True)
        finally:
            connection.close()


def main(args):
    if os.name != 'nt' or len(args) not in (1, 2):
        return 2
    requested = Path(args[0]).absolute()
    profile_id = args[1] if len(args) == 2 else None
    with singleton() as first:
        if not first:
            return 0
        from model.ProtectedStorage import BOOTSTRAP, StorageUnavailable
        from model.VeraCryptVolumes import VolumeError
        from model.PrivateDataCatalog import PROFILE_INDEX
        protected = (profile_id is not None or os.path.lexists(APP_ROOT / BOOTSTRAP)
                     or os.path.lexists(APP_ROOT / PROFILE_INDEX))
        while True:
            storage = None
            try:
                storage = open_storage(requested, profile_id)
                store = directory(storage)
                cfg = read(store, 'settings.json')
                if not cfg or not cfg.get('enabled'):
                    return 0
                try:
                    synchronize(storage, cfg)
                except StopSync:
                    store.file('status.json').write_json(dict(profile=cfg['id'], running=False, message='后台同步已停止，文件保留。'))
                    return 0
                except StorageUnavailable:
                    raise
                except Exception as error:
                    # The error itself might be a failed OS call after the
                    # volume disappeared. Do not try to write a status elsewhere.
                    storage.check()
                    store.file('status.json').write_json(dict(profile=cfg['id'], running=False, message=concise(error)))
                    return 1
            except (StorageUnavailable, VolumeError, FileNotFoundError):
                if not protected:
                    return 1
                # Wait for the very same configured encrypted data volume.
                # Never use an old plaintext config or a replacement drive.
            finally:
                if storage is not None:
                    storage.close()
            time.sleep(3)
