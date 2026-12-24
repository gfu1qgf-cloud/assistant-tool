"""Bounded Drive upload pipeline; preparation and record writes stay on the caller."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from threading import Lock

from model.BackgroundTasks import BackgroundTaskCanceled
from model.InventoryDownloadPool import DriveDownloadClients
from model.ProtectedStorage import StorageUnavailable

UPLOAD_WORKERS_KEY = "task_delivery_upload_workers"
DEFAULT_UPLOAD_WORKERS = 3
MAX_UPLOAD_WORKERS = 6


def upload_workers(config):
    try:
        return min(MAX_UPLOAD_WORKERS, max(1, int(config.get(UPLOAD_WORKERS_KEY, DEFAULT_UPLOAD_WORKERS))))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_UPLOAD_WORKERS


class DriveUploadQueue:
    def __init__(self, service, workers, observer, worker_service_factory=None):
        self.service = service
        self.clients = DriveDownloadClients(worker_service_factory or (lambda: service), seed=service)
        self.workers = self.clients.limit(workers)
        self.observer = observer
        self.context = None if observer is None else observer["context"]
        self.pool = None
        self.pending = {}
        self.fractions = {}
        self.done = 0
        self.progress_lock = Lock()
        self.canceled_worker = False
        self.next_index = 0

    def __enter__(self):
        if self.workers > 1:
            self.pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="drive-upload")
        return self

    def __exit__(self, *_):
        try:
            self.drain_all()
        finally:
            try:
                if self.pool is not None:
                    self.pool.shutdown(wait=True, cancel_futures=True)
            finally:
                self.clients.__exit__()

    def check(self):
        if self.canceled_worker:
            raise BackgroundTaskCanceled("上传已取消。")
        if self.context is not None:
            self.context.check_canceled()

    def _progress(self, index, label, fraction=0, *, finished=False):
        if self.context is None:
            return
        with self.progress_lock:
            if finished:
                self.fractions.pop(index, None)
                self.done += 1
            else:
                self.fractions[index] = max(self.fractions.get(index, 0), fraction)
            total = self.observer["total"]
            try:
                self.context.report(f"已处理 {self.done}/{total} · 上传中 {len(self.fractions)} · {label}",
                    min(90, int(90 * (self.done + sum(self.fractions.values())) / total)))
            except (BackgroundTaskCanceled, StorageUnavailable):
                # Returning a known successful response still takes priority
                # over progress when cancellation arrives in the last chunk.
                pass

    def _accept(self, record, error, accept, index, label):
        if isinstance(error, BackgroundTaskCanceled):
            self.canceled_worker = True
        else:
            accept(index, record, error)
        if self.pool is not None:
            self._progress(index, label, finished=True)

    def drain(self, *, wait_one=False):
        if not self.pending:
            return
        if wait_one:
            done, _ = wait(self.pending, return_when=FIRST_COMPLETED)
        else:
            done = [future for future in self.pending if future.done()]
        for future in done:
            _key, accept, index, label = self.pending.pop(future)
            try:
                record = future.result()
            except Exception as error:
                self._accept(None, error, accept, index, label)
            else:
                self._accept(record, None, accept, index, label)

    def drain_all(self):
        while self.pending:
            self.drain(wait_one=True)

    def submit(self, key, label, send, accept, *, exclusive=False):
        self.drain()
        if exclusive:
            # Historical IDs can alias a name lookup in another lane.
            self.drain_all()
        while self.pending and (len(self.pending) >= self.workers
                                or any(entry[0] == key for entry in self.pending.values())):
            self.drain(wait_one=True)
        self.check()
        self.next_index += 1
        index = self.next_index
        if self.pool is None:
            try:
                record = send(self.service, None)
            except Exception as error:
                self._accept(None, error, accept, index, label)
            else:
                self._accept(record, None, accept, index, label)
            self.check()
            return

        def run():
            self.check()
            return self.clients.call(send, lambda name, part: self._progress(index, name, part))

        future = self.pool.submit(run)
        self.pending[future] = (key, accept, index, label)
        if exclusive:
            self.drain_all()
            self.check()
