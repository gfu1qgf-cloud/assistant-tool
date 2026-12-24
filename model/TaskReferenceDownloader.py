
from model.AppDataStorage import data_io, data_file, data_directory
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path
from urllib.error import HTTPError, URLError

from qt_compat import QtCore

from app_paths import DATA_ROOT as APP_ROOT
from model.InventoryDownloadPool import completed_downloads
from model.TransferConcurrency import file_workers, transfer_limits
from model.GoogleDriveDownloader import (
    DownloadError,
    AuthenticationRequired,
    download_one,
    parse_drive_link,
)


GOOGLE_DRIVE_URL_PATTERN = re.compile(
    r"https?://(?:drive\.google\.com|drive\.usercontent\.google\.com|docs\.google\.com)"
    r"/[^\s<>\"']+",
    re.IGNORECASE,
)
INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
DEFAULT_EXPORT_FORMATS = {
    "document": "docx",
    "spreadsheets": "xlsx",
    "presentation": "pptx",
    "drawings": "pdf",
}
DEFAULT_REFERENCE_CACHE_FILE = APP_ROOT / "TaskReferenceDownloadState.json"


@dataclass(frozen=True)
class TaskReferenceJob:
    task_id: str
    url: str
    output_dir: Path


class TaskReferenceDownloadCache:
    def __init__(self, path=None):
        self.path = Path(path or DEFAULT_REFERENCE_CACHE_FILE)
        self.warning = ""
        self.dirty = False
        self.state = self._load()

    @staticmethod
    def _default_state():
        return {"version": 1, "entries": {}}

    def _load(self):
        if not self.path.exists():
            return self._default_state()
        try:
            state = json.loads(data_file(self.path).read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as error:
            self.warning = "参考文件下载索引无法读取，将重新核对：{}".format(error)
            return self._default_state()
        if not isinstance(state, dict) or not isinstance(state.get("entries"), dict):
            self.warning = "参考文件下载索引格式不正确，将重新核对。"
            return self._default_state()
        return {"version": 1, "entries": state["entries"]}

    @staticmethod
    def job_key(job):
        link = parse_drive_link(job.url)
        identity = "{}:{}".format(link.google_type or "file", link.file_id)
        raw = "{}\0{}".format(str(job.output_dir.resolve()).casefold(), identity)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def cached_path(self, job):
        try:
            key = self.job_key(job)
        except (DownloadError, OSError, ValueError):
            return None
        entry = self.state["entries"].get(key)
        if not isinstance(entry, dict):
            return None
        path_text = str(entry.get("path", "") or "").strip()
        if not path_text:
            self.state["entries"].pop(key, None)
            self.dirty = True
            return None
        try:
            output_dir = job.output_dir.resolve()
            target = Path(path_text).resolve()
            inside_output = os.path.commonpath((str(output_dir), str(target))) == str(output_dir)
        except (OSError, ValueError):
            inside_output = False
            target = None
        if inside_output and target is not None and target.is_file():
            return target
        self.state["entries"].pop(key, None)
        self.dirty = True
        return None

    def remember(self, job, target):
        target = Path(target).resolve()
        output_dir = job.output_dir.resolve()
        if os.path.commonpath((str(output_dir), str(target))) != str(output_dir):
            raise ValueError("参考文件不在对应任务目录内，不能写入下载索引")
        stat = target.stat()
        self.state["entries"][self.job_key(job)] = {
            "url": job.url,
            "path": str(target),
            "size": stat.st_size,
            "completed_at": time.time(),
        }
        self.dirty = True
        self.save()

    def save(self):
        if not self.dirty:
            return
        data_directory(self.path.parent).ensure(parents=True, exist_ok=True)
        temp_path = self.path.with_name(self.path.name + ".tmp")
        try:
            data_file(temp_path).write_text_direct(
                json.dumps(self.state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            data_io.replace(str(temp_path), str(self.path))
            self.dirty = False
        except OSError:
            try:
                data_file(temp_path).unlink()
            except OSError:
                pass
            raise


def extract_google_drive_urls(value):
    text = str(value or "")
    urls = []
    seen = set()
    for match in GOOGLE_DRIVE_URL_PATTERN.finditer(text):
        url = match.group(0).rstrip(".,;:!?)]}，。；：！？）】}")
        if url and url not in seen:
            urls.append(url)
            seen.add(url)
    return urls


def safe_path_component(value, label):
    component = INVALID_PATH_CHARS.sub("_", str(value or "")).strip().rstrip(". ")
    if component in {"", ".", ".."}:
        raise ValueError("{}为空或不能用作目录名".format(label))
    return component


def task_directory_for(root_dir, task_type, task_id):
    root = Path(root_dir).resolve()
    target = root.joinpath(
        safe_path_component(task_type, "任务类型"),
        safe_path_component(task_id, "任务序号"),
    ).resolve()
    if os.path.commonpath((str(root), str(target))) != str(root):
        raise ValueError("任务目录超出了当天任务目录")
    return target


def build_task_reference_jobs(tasks, root_dir):
    jobs = []
    seen = set()
    warnings = []
    for task in tasks:
        urls = extract_google_drive_urls(
            getattr(task, "task_reference_link", "")
        )
        if not urls:
            continue
        try:
            output_dir = task_directory_for(
                root_dir,
                getattr(task, "task_type", ""),
                getattr(task, "task_id", ""),
            )
        except ValueError as error:
            warnings.append(
                "任务 {} 的参考链接已跳过：{}".format(
                    getattr(task, "task_id", "?"), error
                )
            )
            continue

        for url in urls:
            key = (str(output_dir).casefold(), url)
            if key in seen:
                continue
            seen.add(key)
            jobs.append(TaskReferenceJob(str(task.task_id), url, output_dir))
    return jobs, warnings


def partition_cached_reference_jobs(jobs, cache_path=None):
    cache = TaskReferenceDownloadCache(cache_path)
    pending = []
    cached = []
    for job in jobs:
        target = cache.cached_path(job)
        if target is None:
            pending.append(job)
        else:
            cached.append((job, target))
    warnings = [cache.warning] if cache.warning else []
    try:
        cache.save()
    except OSError as error:
        warnings.append("参考文件下载索引无法更新：{}".format(error))
    return pending, cached, warnings


class TaskReferenceDownloadThread(QtCore.QThread):
    log = QtCore.pyqtSignal(str)
    completed = QtCore.pyqtSignal(object)

    def __init__(self, jobs, parent=None, retries=3, timeout=60, cache_path=None, *,
                 tasks=None, root_dir=None, config_path=None, workers=None):
        super().__init__(parent)
        self.jobs = list(jobs)
        self.retries = max(1, int(retries))
        self.timeout = max(1, int(timeout))
        self.cache_path = cache_path
        self.tasks = None if tasks is None else tuple(SimpleNamespace(
            task_id=getattr(task, 'task_id', ''), task_type=getattr(task, 'task_type', ''),
            task_reference_link=getattr(task, 'task_reference_link', '')) for task in tasks)
        self.root_dir = root_dir
        self.config_path = config_path
        self.workers = workers
        self._stop = threading.Event()
        self._auth_lock = threading.Lock()
        self._lane = threading.local()
        self._reference_pools = []
        self._reference_auth_error = ''

    def requestInterruption(self):
        self._stop.set()
        super().requestInterruption()

    def download_reference_file(self, link, directory, *, authenticated=False):
        private = getattr(self._lane, 'private', None)
        if private is None:
            private = self._lane.private = set()
        if not authenticated and link.file_id not in private:
            try:
                return download_one(link, directory, overwrite=False, timeout=self.timeout, export_formats=DEFAULT_EXPORT_FORMATS)
            except AuthenticationRequired: private.add(link.file_id)
            except HTTPError as error:
                if error.code not in {401, 403, 404}: raise
                private.add(link.file_id)
        from model.ReferenceDriveAuth import ReferenceAccountPool, ReferenceAccessError
        pool = getattr(self._lane, 'accounts', None)
        if pool is None:
            with self._auth_lock:
                if self._reference_auth_error:
                    raise ReferenceAccessError(self._reference_auth_error)
                first = self._reference_pools[0] if self._reference_pools else None
                options = {'manager': first.manager, 'legacy_files': []} if first is not None else {}
                try:
                    pool = self._lane.accounts = ReferenceAccountPool(log=self.log.emit, **options)
                except Exception as error:
                    self._reference_auth_error = str(error)
                    raise ReferenceAccessError(self._reference_auth_error) from None
                self._reference_pools.append(pool)
                if first is None:
                    self.log.emit('参考文件遇到登录限制，将按需尝试已有Drive凭据；不改绑定，不弹登录窗口。')
        return pool.download(link, directory, canceled=self._stop.is_set, export_formats=DEFAULT_EXPORT_FORMATS)

    def run(self):
        try:
            self._run()
        except (Exception, SystemExit) as error:
            # A slow/unavailable reference disk must not escape a QThread slot
            # and abort the whole application, nor break task-table loading.
            self.log.emit('参考文件后台核对失败：{}；已加载的任务不受影响。'.format(error))
            result = getattr(self, '_result', {'total': len(self.jobs), 'downloaded': 0,
                'repaired': 0, 'skipped': 0, 'cached': 0, 'failed': 0})
            result['failed'] += 1
            self.completed.emit(result)
        finally:
            for pool in self._reference_pools:
                for service in pool.services.values():
                    try:
                        service.close()
                    except OSError:
                        pass
            self._reference_pools.clear()

    def _download_job(self, index, job, link):
        from model.ReferenceDriveAuth import ReferenceAccessError

        if self._stop.is_set():
            return None, None
        self.log.emit(f'参考文件 [{index}/{len(self.jobs)}] 任务 {job.task_id}：开始后台下载')
        try:
            data_directory(job.output_dir).ensure(parents=True, exist_ok=True)
        except (OSError, ValueError) as error:
            return 'failed', str(error)
        for attempt in range(1, self.retries + 1):
            if self._stop.is_set():
                return None, None
            try:
                status, target = self.download_reference_file(link, job.output_dir)
                return {'skipped': 'skipped', 'renamed': 'repaired'}.get(status, 'downloaded'), target
            except ReferenceAccessError as error:
                return (None, None) if self._stop.is_set() else ('failed', str(error))
            except (DownloadError, HTTPError, URLError, TimeoutError, OSError) as error:
                if self._stop.is_set():
                    return None, None
                if attempt == self.retries:
                    return 'failed', str(error)
                delay = min(2 ** (attempt - 1), 8)
                self.log.emit(f'任务 {job.task_id} 下载第 {attempt} 次失败：{error}；{delay} 秒后重试')
                if self._stop.wait(delay):
                    return None, None

    def _download_group(self, entries):
        completed_ids, outcomes = set(), []
        for index, job, link in entries:
            if self._stop.is_set():
                break
            key = (link.google_type, link.file_id)
            if key in completed_ids:
                outcomes.append((job, 'cached', None))
                continue
            try:
                status, value = self._download_job(index, job, link)
            except Exception as error:
                status, value = 'failed', str(error)
            if status is None:
                break
            if status != 'failed':
                completed_ids.add(key)
            outcomes.append((job, status, value))
        return outcomes

    def _run(self):
        if self.tasks is not None:
            if self.isInterruptionRequested():
                return
            self.jobs, warnings = build_task_reference_jobs(self.tasks, self.root_dir)
            for warning in warnings:
                self.log.emit(warning)
        result = {
            "total": len(self.jobs),
            "downloaded": 0,
            "repaired": 0,
            "skipped": 0,
            "cached": 0,
            "failed": 0,
        }
        self._result = result
        cache = TaskReferenceDownloadCache(self.cache_path)
        if cache.warning:
            self.log.emit(cache.warning)
        groups = {}
        for index, job in enumerate(self.jobs, 1):
            if self._stop.is_set():
                break
            if cache.cached_path(job) is not None:
                result['cached'] += 1
                continue
            try:
                link = parse_drive_link(job.url)
                directory = os.path.normcase(str(job.output_dir.resolve()))
            except (DownloadError, OSError, ValueError) as error:
                result['failed'] += 1
                self.log.emit(f'任务 {job.task_id} 参考文件失败：{error}')
                continue
            # Names are learned from HTTP headers: no two writers target one directory.
            groups.setdefault(directory, []).append((index, job, link))

        workers = file_workers('references', self.workers)
        if self.workers is None and self.config_path is not None:
            from model.ConfigHotReload import _read_config
            try:
                workers = transfer_limits(_read_config(Path(self.config_path)))['references']
            except (OSError, ValueError):
                self.log.emit('读取参考文件并发设置失败，使用默认路数。')
        if groups:
            self.log.emit(f'参考文件：最多同时处理 {min(workers, len(groups))} 个任务目录。')
        labels = {'downloaded': '已下载', 'skipped': '已存在，跳过', 'repaired': '乱码名已修正'}
        for entries, outcomes, error in completed_downloads(groups.values(), self._download_group,
                workers=min(workers, len(groups)), cancelled=self._stop.is_set):
            if error is not None:
                result['failed'] += len(entries)
                self.log.emit(f'参考文件目录处理失败：{error}')
                continue
            for job, status, value in outcomes:
                result[status] += 1
                if status == 'cached':
                    continue
                if status == 'failed':
                    self.log.emit(f'任务 {job.task_id} 参考文件下载失败：{value}')
                    continue
                self.log.emit(f'任务 {job.task_id} 参考文件{labels[status]}：{value.name}')
                try:
                    cache.remember(job, value)
                except (OSError, ValueError) as error:
                    self.log.emit(f'任务 {job.task_id} 已完成，但下载索引保存失败：{error}')

        if result['cached']:
            self.log.emit('参考文件本地索引命中 {} 个，已跳过 Google 网络请求。'.format(result['cached']))
        try:
            cache.save()
        except OSError as error:
            self.log.emit('参考文件下载索引无法更新：{}'.format(error))
        self.completed.emit(result)
