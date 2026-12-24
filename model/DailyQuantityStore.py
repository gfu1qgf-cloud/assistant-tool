"""SQLite persistence for daily quantities; the old JSON is an untouched backup."""
from contextlib import contextmanager
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sqlite3
import threading

from model.AppDataStorage import data_file
from model.PrivateDataCatalog import no_reparse


_VERSION = 1
_BOOT_LOCK = threading.Lock()
_INDEXED = {"external_videos": "videos", "local_previews": "previews", "cells": "cells"}
_SCHEMA = (
    "CREATE TABLE dq_scope (scope TEXT PRIMARY KEY, revision INTEGER NOT NULL)",
    """CREATE TABLE dq_part (scope TEXT, name TEXT, payload TEXT NOT NULL, indexed INTEGER NOT NULL,
                            PRIMARY KEY(scope,name)) WITHOUT ROWID""",
    """CREATE TABLE dq_videos (scope TEXT, ordinal INTEGER, day TEXT NOT NULL, revision_day TEXT NOT NULL,
                              payload TEXT NOT NULL, PRIMARY KEY(scope,ordinal)) WITHOUT ROWID""",
    "CREATE INDEX dq_video_day ON dq_videos(scope,day,ordinal)",
    "CREATE INDEX dq_revision_day ON dq_videos(scope,revision_day,ordinal) WHERE revision_day<>''",
    """CREATE TABLE dq_previews (scope TEXT, creator TEXT, day TEXT, payload TEXT NOT NULL,
                                PRIMARY KEY(scope,creator,day)) WITHOUT ROWID""",
    """CREATE TABLE dq_cells (scope TEXT, identity TEXT, day TEXT NOT NULL, counted INTEGER NOT NULL,
                             payload TEXT NOT NULL, PRIMARY KEY(scope,identity)) WITHOUT ROWID""",
    "CREATE INDEX dq_cell_day ON dq_cells(scope,counted,day)",
)


class QuantityStoreError(ValueError):
    pass


class QuantitySnapshot(dict):
    """An editable snapshot; a competing writer must not overwrite its revision."""
    def __init__(self, contents, versions):
        super().__init__(contents)
        self.versions = versions


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _date(value):
    try:
        if isinstance(value, (int, float)):
            return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
        return date.fromisoformat(str(value or "").strip()[:10]).isoformat()
    except (ValueError, OverflowError):
        return ""


def _cell_day(identity, value):
    if not isinstance(value, dict) or "written" not in value:
        return "", 0
    try:
        key = json.loads(identity)
        day = _date(key[1]) if isinstance(key, list) and len(key) == 5 else ""
        return day, int(bool(day))
    except (TypeError, ValueError):
        return "", 0


class DailyQuantityStore:
    def __init__(self, path):
        self.path = Path(path)
        self.file = data_file(self.path)
        self.legacy = data_file(self.path.with_suffix(".json"))
        storage = self.file.storage
        if storage and storage.protected and (
                not self.file.path.is_relative_to(storage.root) or not self.legacy.path.is_relative_to(storage.root)):
            raise QuantityStoreError("每日数量数据库和原始记录必须位于当前加密数据目录，未回退明文存储。")

    @contextmanager
    def _connection(self, *, read_only):
        if self.file.storage and self.file.storage.protected:
            for suffix in ("-wal", "-shm", "-journal"):
                no_reparse(self.file.path.with_name(self.file.path.name + suffix), self.file.storage.root)
        db = self.file.connect(read_only=read_only, timeout=3)
        try:
            db.execute("PRAGMA temp_store=MEMORY")
            yield db
        finally:
            db.close()

    def _ready(self):
        if not self.file.exists():
            return False
        with self._connection(read_only=True) as db:
            return self._schema_version(db) == _VERSION

    @staticmethod
    def _schema_version(db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, _VERSION):
            raise QuantityStoreError("每日数量数据库版本不兼容，未改写数据库或旧记录。")
        return version

    def _legacy_stamp(self):
        if not self.legacy.exists():
            return None
        info = self.legacy.path.stat()
        return info.st_size, info.st_mtime_ns, info.st_ino

    def _legacy_state(self):
        if not self.legacy.exists():
            return {}, None
        try:
            with self.legacy.open("rb") as stream:
                stamp = os.fstat(stream.fileno())
                raw = stream.read()
            stamp = (stamp.st_size, stamp.st_mtime_ns, stamp.st_ino)
            if stamp != self._legacy_stamp():
                raise ValueError("Legacy file was modified during import")
            value = json.loads(raw)
            if not isinstance(value, dict) or any(not isinstance(scope, dict) for scope in value.values()):
                raise ValueError("Invalid legacy structure")
            return value, stamp
        except (OSError, ValueError, UnicodeError):
            raise QuantityStoreError("旧每日数量记录无法完整读取，未切换数据库；旧 JSON 已保留。") from None

    def _bootstrap(self):
        if self._ready():
            return
        with _BOOT_LOCK:
            if self._ready():
                return
            with self._connection(read_only=False) as db:
                # The data adapter keeps the database and WAL/SHM on the
                # same protected volume. WAL readers see the last commit.
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0].casefold() != "wal":
                    raise QuantityStoreError("每日数量数据库无法启用本地 WAL，未迁移旧记录。")
                db.execute("BEGIN IMMEDIATE")
                if self._schema_version(db) == _VERSION:
                    return
                if db.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone():
                    raise QuantityStoreError("每日数量数据库包含未识别的结构，未覆盖。")
                source, stamp = self._legacy_state()
                for statement in _SCHEMA:
                    db.execute(statement)
                for scope, state in source.items():
                    self._write_scope(db, scope, state, 0)
                    if self._read_scope(db, scope) != state:
                        raise QuantityStoreError("每日数量迁移逐项核对未通过，未启用新数据库。")
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise QuantityStoreError("每日数量数据库完整性检查未通过，旧 JSON 已保留。")
                if stamp != self._legacy_stamp():
                    raise QuantityStoreError("导入时旧记录发生变化，未切换数据库；请关闭旧程序后再试。")
                db.execute(f"PRAGMA user_version={_VERSION}")
                db.commit()

    @contextmanager
    def snapshot(self):
        """A consistent read transaction, independent of cloud-side locks."""
        try:
            if self.file.exists():
                with self._connection(read_only=True) as db:
                    if self._schema_version(db) == _VERSION:
                        db.execute("BEGIN")
                        yield db
                        return
            self._bootstrap()
            with self._connection(read_only=True) as db:
                db.execute("BEGIN")
                yield db
        except sqlite3.Error as exc:
            raise QuantityStoreError(f"每日数量数据库读取失败（{type(exc).__name__}），未退回旧 JSON 或覆盖记录。") from None

    def load(self, scope=None):
        with self.snapshot() as db:
            if scope is None:
                known = dict(db.execute("SELECT scope, revision FROM dq_scope"))
            else:
                known = {scope: self.version(db, scope)}
            return QuantitySnapshot({key: self.read_scope(db, key) for key, revision in known.items() if revision}, known)

    def save(self, state):
        if not isinstance(state, QuantitySnapshot) or any(key not in state.versions for key in state):
            raise QuantityStoreError("每日数量写入缺少对应的读取版本，未覆盖记录。")
        try:
            self._bootstrap()
            with self._connection(read_only=False) as db:
                db.execute("BEGIN IMMEDIATE")
                for scope, previous in state.versions.items():
                    if self.version(db, scope) != previous:
                        raise QuantityStoreError("每日数量记录已被另一个窗口更新，未覆盖；请重新读取后保存。")
                    if scope in state:
                        self._write_scope(db, scope, state[scope], previous)
                    elif previous:
                        raise QuantityStoreError("每日数量不允许清除整个项目记录，未保存。")
                db.commit()
        except sqlite3.Error as exc:
            raise QuantityStoreError(f"每日数量数据库保存失败（{type(exc).__name__}），事务未覆盖旧记录。") from None

    @staticmethod
    def version(db, scope):
        row = db.execute("SELECT revision FROM dq_scope WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else 0

    def save_previews(self, scope, creator, previews, previous, *, manual_review=None):
        """Publish targeted days and an optional manual-review change atomically."""
        if not previews and manual_review is None:
            return
        try:
            self._bootstrap()
            with self._connection(read_only=False) as db:
                db.execute("BEGIN IMMEDIATE")
                if self.version(db, scope) != previous:
                    raise QuantityStoreError("每日数量记录已更新，未覆盖旧预览；请重新刷新。")
                if previews:
                    row = db.execute("SELECT payload,indexed FROM dq_part WHERE scope=? AND name='local_previews'",
                                     (scope,)).fetchone()
                    if row and not row[1]:
                        raise QuantityStoreError("旧预览结构无效，未覆盖旧记录。")
                    owners = json.loads(row[0]) if row else {}
                    if creator not in owners:
                        owners[creator] = {}
                        db.execute("""INSERT INTO dq_part VALUES(?,'local_previews',?,1)
                                         ON CONFLICT(scope,name) DO UPDATE SET payload=excluded.payload""",
                                   (scope, _dump(owners)))
                    db.executemany("""INSERT INTO dq_previews VALUES(?,?,?,?)
                        ON CONFLICT(scope,creator,day) DO UPDATE SET payload=excluded.payload""",
                        ((scope, creator, day, _dump(value)) for day, value in previews.items()))
                if manual_review is not None:
                    db.execute("""INSERT INTO dq_part VALUES(?,'manual_review',?,0)
                                  ON CONFLICT(scope,name) DO UPDATE SET payload=excluded.payload,indexed=0""",
                               (scope, _dump(manual_review)))
                db.execute("INSERT OR REPLACE INTO dq_scope VALUES(?,?)", (scope, previous + 1))
                db.commit()
        except sqlite3.Error as exc:
            raise QuantityStoreError(f"每日数量缓存保存失败（{type(exc).__name__}），未覆盖旧记录。") from None

    def _read_scope(self, db, scope, *, parts=None, video_day=None, revision_only=False, creator=None, preview_day=None):
        params = [scope]
        query = "SELECT name,payload,indexed FROM dq_part WHERE scope=?"
        if parts is not None:
            parts = tuple(parts)
            if not parts:
                return {}
            query += f" AND name IN ({','.join('?' for _ in parts)})"
            params.extend(parts)
        result = {}
        for name, raw, indexed in db.execute(query, params).fetchall():
            value = json.loads(raw)
            if indexed and name == "external_videos":
                args = [scope]
                index = (" INDEXED BY dq_revision_day" if revision_only else
                         " INDEXED BY dq_video_day" if video_day is not None else "")
                query = f"SELECT payload FROM dq_videos{index} WHERE scope=?"
                if revision_only:
                    query += " AND revision_day<>''"
                    if video_day is not None:
                        query += " AND revision_day=?"
                        args.append(video_day)
                elif video_day is not None:
                    query += " AND day=?"
                    args.append(video_day)
                value = [json.loads(row[0]) for row in db.execute(query + " ORDER BY ordinal", args)]
            elif indexed and name == "local_previews":
                args = [scope]
                query = "SELECT creator,day,payload FROM dq_previews WHERE scope=?"
                if creator is not None:
                    query += " AND creator=?"
                    args.append(creator)
                    value = {creator: {}} if creator in value else {}
                if preview_day is not None:
                    query += " AND day=?"
                    args.append(preview_day)
                for owner, day, raw_preview in db.execute(query, args):
                    value.setdefault(owner, {})[day] = json.loads(raw_preview)
            elif indexed and name == "cells":
                value = {identity: json.loads(payload) for identity, payload in db.execute(
                    "SELECT identity,payload FROM dq_cells WHERE scope=?", (scope,))}
            result[name] = value
        return result

    def read_scope(self, db, scope, **filters):
        return self._read_scope(db, scope, **filters)

    def count_committed_dates(self, db, scope, latest):
        indexed = db.execute("SELECT indexed FROM dq_part WHERE scope=? AND name='cells'", (scope,)).fetchone()
        if indexed and not indexed[0]:
            # Preserve tolerance of an older non-dict "cells" section.
            return None
        return list(db.execute("""SELECT day,count(*) FROM dq_cells
                                  WHERE scope=? AND counted=1 AND day<=? GROUP BY day ORDER BY day""", (scope, latest)))

    def _write_scope(self, db, scope, value, previous):
        if not isinstance(value, dict):
            raise QuantityStoreError("每日数量项目记录格式错误，未保存。")
        old = dict(db.execute("SELECT name,indexed FROM dq_part WHERE scope=?", (scope,)))
        removed = old.keys() - value.keys()
        if removed:
            db.executemany("DELETE FROM dq_part WHERE scope=? AND name=?", ((scope, key) for key in removed))
        parts, active = [], set()
        for name, payload in value.items():
            index = 0
            if name == "external_videos" and isinstance(payload, list):
                index = 1
                self._update_videos(db, scope, payload)
                payload = []
            elif name == "local_previews" and isinstance(payload, dict) and all(
                    isinstance(views, dict) for views in payload.values()):
                index = 1
                self._update_previews(db, scope, payload)
                payload = {owner: {} for owner in payload}
            elif name == "cells" and isinstance(payload, dict):
                index = 1
                self._update_cells(db, scope, payload)
                payload = {}
            if index:
                active.add(name)
            parts.append((scope, name, _dump(payload), index))
        db.executemany("""INSERT INTO dq_part VALUES(?,?,?,?)
            ON CONFLICT(scope,name) DO UPDATE SET payload=excluded.payload,indexed=excluded.indexed
            WHERE dq_part.payload<>excluded.payload OR dq_part.indexed<>excluded.indexed""", parts)
        for name, suffix in _INDEXED.items():
            if old.get(name) and name not in active:
                db.execute(f"DELETE FROM dq_{suffix} WHERE scope=?", (scope,))
        db.execute("""INSERT INTO dq_scope VALUES(?,?) ON CONFLICT(scope) DO UPDATE SET revision=excluded.revision""",
                   (scope, previous + 1))

    @staticmethod
    def _update_videos(db, scope, records):
        db.execute("DELETE FROM dq_videos WHERE scope=? AND ordinal>=?", (scope, len(records)))
        def payloads():
            for position, value in enumerate(records):
                fields = value if isinstance(value, dict) else {}
                day = fields.get("batch_date")
                yield (scope, position, day if isinstance(day, str) else "", _date(day) if fields.get("possible_revision") else "",
                       _dump(value))
        db.executemany("""INSERT INTO dq_videos VALUES(?,?,?,?,?)
            ON CONFLICT(scope,ordinal) DO UPDATE SET day=excluded.day,revision_day=excluded.revision_day,payload=excluded.payload
            WHERE dq_videos.payload<>excluded.payload""", payloads())

    @staticmethod
    def _update_previews(db, scope, previews):
        existing = set(db.execute("SELECT creator,day FROM dq_previews WHERE scope=?", (scope,)))
        keys = {(creator, day) for creator, views in previews.items() for day in views}
        if existing - keys:
            db.executemany("DELETE FROM dq_previews WHERE scope=? AND creator=? AND day=?",
                           ((scope, creator, day) for creator, day in existing - keys))
        db.executemany("""INSERT INTO dq_previews VALUES(?,?,?,?)
            ON CONFLICT(scope,creator,day) DO UPDATE SET payload=excluded.payload
            WHERE dq_previews.payload<>excluded.payload""",
            ((scope, creator, day, _dump(previews[creator][day])) for creator, day in keys))

    @staticmethod
    def _update_cells(db, scope, cells):
        existing = {row[0] for row in db.execute("SELECT identity FROM dq_cells WHERE scope=?", (scope,))}
        if existing - cells.keys():
            db.executemany("DELETE FROM dq_cells WHERE scope=? AND identity=?",
                           ((scope, identity) for identity in existing - cells.keys()))
        db.executemany("""INSERT INTO dq_cells VALUES(?,?,?,?,?)
            ON CONFLICT(scope,identity) DO UPDATE SET day=excluded.day,counted=excluded.counted,payload=excluded.payload
            WHERE dq_cells.payload<>excluded.payload""",
            ((scope, identity, *_cell_day(identity, value), _dump(value)) for identity, value in cells.items()))
