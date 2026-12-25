"""Shared SQLite persistence with WAL mode and versioned schema migrations."""

from contextlib import contextmanager
from dataclasses import dataclass
import logging
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Callable, Iterable, Sequence

from model.AppDataStorage import application_storage, data_directory


@dataclass(frozen=True)
class Migration:
    """One atomic, forward-only schema migration step."""

    version: int
    name: str
    up: Callable[[sqlite3.Connection], None]


class _TrackedConnection(sqlite3.Connection):
    """Weakref-capable sqlite3.Connection subclass for ApplicationStorage tracking."""


class SqliteStore:
    """Host-managed SQLite database with WAL mode and transactional migrations.

    Resolves paths through ApplicationStorage so VeraCrypt / redirected data
    volumes continue to enforce their storage boundary transparently.
    """

    def __init__(
        self,
        path,
        migrations: Sequence[Migration] = (),
        *,
        storage=None,
        busy_timeout_ms: int = 5000,
    ):
        self.storage = storage or application_storage()
        self.path = self.storage.resolve(path)
        self.busy_timeout_ms = max(100, int(busy_timeout_ms))
        self._lock = threading.RLock()
        self._migrations = self._validate_migrations(migrations)
        self._migrated = False

    @staticmethod
    def _validate_migrations(migrations: Iterable[Migration]):
        ordered = sorted(migrations, key=lambda item: item.version)
        seen = set()
        for item in ordered:
            if not isinstance(item.version, int) or item.version <= 0:
                raise ValueError(f"无效的数据库迁移版本号：{item.version!r}")
            if item.version in seen:
                raise ValueError(f"重复的数据库迁移版本号：{item.version}")
            if not callable(item.up):
                raise TypeError(f"迁移 v{item.version} 缺少可执行函数。")
            seen.add(item.version)
        return tuple(ordered)

    def _open_raw(self, *, write: bool = True) -> sqlite3.Connection:
        self.storage.check(self.path, write=write)
        if write:
            data_directory(self.path.parent).ensure(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            factory=_TrackedConnection,
        )
        try:
            conn.row_factory = sqlite3.Row
            self.storage.connections.add(conn)
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            return conn
        except Exception:
            conn.close()
            raise

    def ensure_migrated(self) -> int:
        """Apply any pending schema migrations atomically and return current version."""
        with self._lock:
            if self._migrated:
                return self.schema_version()
            existed = self.path.is_file() and self.path.stat().st_size > 0
            conn = self._open_raw(write=True)
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version INTEGER PRIMARY KEY,
                        name TEXT NOT NULL,
                        applied_at REAL NOT NULL
                    )
                    """
                )
                applied = {
                    int(row["version"])
                    for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
                }
                pending = [item for item in self._migrations if item.version not in applied]
                if pending and existed:
                    self._backup_before_migration(max(applied, default=0))
                for migration in pending:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        migration.up(conn)
                        conn.execute(
                            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                            (migration.version, str(migration.name), time.time()),
                        )
                        conn.execute("COMMIT")
                    except Exception:
                        conn.execute("ROLLBACK")
                        raise
                self._migrated = True
                row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations").fetchone()
                return int(row["v"]) if row else 0
            finally:
                conn.close()

    def _backup_before_migration(self, current_version: int):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        backup = self.path.with_name(f"{self.path.name}.bak-v{current_version}-{stamp}")
        try:
            shutil.copy2(self.path, backup)
        except OSError:
            logging.getLogger("assistant_tool").warning(
                "SQLite 迁移前备份失败：%s -> %s", self.path, backup
            )

    def connect(self, *, write: bool = True) -> sqlite3.Connection:
        self.ensure_migrated()
        return self._open_raw(write=write)

    @contextmanager
    def transaction(self):
        conn = self.connect(write=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def schema_version(self) -> int:
        if not self.path.is_file():
            return 0
        conn = self._open_raw(write=False)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if not exists:
                return 0
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations").fetchone()
            return int(row["v"]) if row else 0
        finally:
            conn.close()

    def applied_migrations(self):
        if not self.path.is_file():
            return []
        conn = self._open_raw(write=False)
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if not exists:
                return []
            rows = conn.execute(
                "SELECT version, name, applied_at FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()
