"""Bounded file-level concurrency and per-thread Google Drive clients."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import copy
import threading

DOWNLOAD_WORKERS = 4


class FileProgress:
    """Thread-safe count of completed transfer attempts, not summed percentages."""
    def __init__(self, total, label, message=None, numeric=None):
        self.total, self.done, self.label = total, 0, label
        self.message, self.numeric = message, numeric
        self.lock = threading.Lock()
        self.emit()

    def emit(self):
        label = f"{self.label} {self.done}/{self.total}"
        if self.numeric is not None:
            self.numeric(label, 100 * self.done // max(1, self.total))
        elif self.message is not None:
            self.message(label)

    def advance(self):
        with self.lock:
            self.done += 1
            self.emit()


def completed_downloads(items, transfer, *, workers=DOWNLOAD_WORKERS, cancelled=None):
    """Yield (item, value, error). Never leave a worker on a caller's staging tree."""
    items = iter(items)
    stopped = cancelled or (lambda: False)
    if workers <= 1:
        for item in items:
            if stopped():
                break
            try:
                value = transfer(item)
            except Exception as error:
                yield item, None, error
            else:
                yield item, value, None
        return

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="inventory-download") as pool:
        pending = {}

        def fill():
            while len(pending) < workers and not stopped():
                try:
                    item = next(items)
                except StopIteration:
                    break
                pending[pool.submit(transfer, item)] = item

        try:
            fill()
            while pending:
                done, _running = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    item = pending.pop(future)
                    try:
                        value = future.result()
                    except Exception as error:
                        yield item, None, error
                    else:
                        yield item, value, None
                fill()
        finally:
            for future in pending:
                future.cancel()


class DriveDownloadClients:
    """One independent transport per worker, pinned to the initial account."""

    def __init__(self, factory, *, seed=None):
        self.factory = factory
        self.seed = seed
        self.local = threading.local()
        self.lock = threading.Lock()
        self.clients = []
        self.custom_locks = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for client in self.clients:
            try:
                client.close()
            except OSError:
                pass

    def limit(self, workers):
        """Non-SDK adapters with one shared client must keep their serial order."""
        from google_auth_httplib2 import AuthorizedHttp
        if workers <= 1 or self.seed is None:
            return workers
        if isinstance(getattr(self.seed, "_http", None), AuthorizedHttp):
            return workers
        return 1 if self.factory() is self.seed else workers

    def get(self):
        from google_auth_httplib2 import AuthorizedHttp
        from model.GoogleAccounts import _build_google_service

        client = getattr(self.local, "client", None)
        if client is not None:
            return client
        with self.lock:
            if self.seed is None:
                self.seed = self.factory()
                if isinstance(getattr(self.seed, "_http", None), AuthorizedHttp):
                    self.clients.append(self.seed)
            transport = getattr(self.seed, "_http", None)
            if isinstance(transport, AuthorizedHttp):
                client = _build_google_service("drive", "v3", copy(transport.credentials))
                self.clients.append(client)
            else:
                client = self.factory()
            self.custom_locks.setdefault(id(client), threading.Lock())
        self.local.client = client
        return client

    def call(self, transfer, *args, **kwargs):
        client = self.get()
        # Some injected factories return the very same object. Even those
        # clients must never be used concurrently.
        with self.custom_locks[id(client)]:
            return transfer(client, *args, **kwargs)
