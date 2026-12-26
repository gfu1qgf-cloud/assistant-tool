"""Managed, transactional job state. Keys are never written to this database."""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from model.AppDataStorage import data_directory, data_file
from .prompts import validate_spec, variant_prompt
from .reference_inputs import snapshot_reference


_INIT_LOCK = threading.RLock()
_INITIALIZED_DBS = set()


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.database = data_file(self.root / 'jobs.sqlite3')
        self.lock = threading.RLock()
        db_key = str(self.database.path)
        with _INIT_LOCK:
            if db_key not in _INITIALIZED_DBS or not self.database.path.exists():
                data_directory(self.root).ensure()
                with self.connection() as db:
                    version = db.execute('PRAGMA user_version').fetchone()[0]
                    if version not in (0, 1, 2, 3, 4, 5):
                        raise ValueError('图片翻版记录来自更新版本，不能覆盖。')
                    db.executescript('''CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY, value TEXT NOT NULL, created REAL NOT NULL);
                        CREATE TABLE IF NOT EXISTS drafts (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);''')
                    if version == 0:
                        db.execute('PRAGMA user_version=1')
                    try:
                        db.execute('PRAGMA journal_mode=WAL')
                        db.execute('PRAGMA synchronous=NORMAL')
                    except sqlite3.Error:
                        pass
                _INITIALIZED_DBS.add(db_key)

    @contextmanager
    def connection(self, *, read_only=False):
        with self.lock:
            db = self.database.connect(timeout=5, read_only=read_only)
            try:
                db.execute('PRAGMA busy_timeout=5000')
                if read_only:
                    yield db
                else:
                    with db:
                        yield db
            finally:
                db.close()

    def all(self):
        with self.connection(read_only=True) as db:
            return [json.loads(row[0]) for row in db.execute('SELECT value FROM jobs ORDER BY created DESC')]

    @contextmanager
    def runtime_lock(self):
        # The host serializes its own workers. This additionally protects two
        # application processes sharing a data volume from double submission.
        import os
        managed = data_file(self.root / '.runtime.lock')
        with managed.open('a+b') as handle:
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b'0'); handle.flush()
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def get(self, identifier):
        with self.connection(read_only=True) as db:
            row = db.execute('SELECT value FROM jobs WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise ValueError('该生成记录已不存在。')
        return json.loads(row[0])

    def save(self, job):
        with self.connection() as db:
            self._save_job(db, job)

    @staticmethod
    def _save_job(db, job):
        db.execute('INSERT INTO jobs(id,value,created) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                   (job['id'], json.dumps(job, ensure_ascii=False), job['created']))
        target_version = 5 if job.get('safety_repair') or job['spec'].get('auto_safety_repair') else 4 if job.get('skill') else 3 if job.get('planning') else 2 if job['spec'].get('mode', 'batch') == 'instant' else 1
        if target_version > db.execute('PRAGMA user_version').fetchone()[0]:
            # Older clients must reject records they cannot safely interpret.
            db.execute('PRAGMA user_version=' + str(target_version))

    def draft(self, value=None):
        if value is None:
            with self.connection(read_only=True) as db:
                row = db.execute('SELECT value FROM drafts WHERE id=1').fetchone()
            return json.loads(row[0]) if row else {}
        with self.connection() as db:
            self._save_draft(db, value)
            row = db.execute('SELECT value FROM drafts WHERE id=1').fetchone()
        return json.loads(row[0]) if row else {}

    @staticmethod
    def _save_draft(db, value):
        db.execute('INSERT INTO drafts VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                   (json.dumps(value, ensure_ascii=False),))

    def latest_spec(self):
        with self.connection(read_only=True) as db:
            row = db.execute('SELECT value FROM jobs ORDER BY created DESC LIMIT 1').fetchone()
        return json.loads(row[0])['spec'] if row else {}

    def create(self, spec, credential, *, identifier=None, defer_snapshot=False):
        spec = validate_spec(spec)
        if not credential:
            raise ValueError('请先在程序设置的OpenAI密钥列表选择一个Key。')
        output = Path(str(spec.get('output', '')))
        if not output.is_absolute() or not output.is_dir():
            raise ValueError('请选择存在的绝对输出目录。')
        identifier = identifier or uuid4().hex
        if len(identifier) != 32 or any(c not in '0123456789abcdef' for c in identifier):
            raise ValueError('本地作业ID无效。')
        # A repeated GUI delivery must not create another paid job.
        try:
            return self.get(identifier)
        except ValueError:
            pass
        job = self._build_job(spec, credential, output, identifier, defer_snapshot)
        data_directory(job['output']).ensure(exist_ok=False)
        self.save(job)
        return job

    def create_many(self, specs, credential, *, draft_after=None):
        if not credential:
            raise ValueError('请先在程序设置的OpenAI密钥列表选择一个Key。')
        jobs = []
        for spec in specs:
            spec = validate_spec(spec)
            output = Path(str(spec.get('output', '')))
            if not output.is_absolute() or not output.is_dir():
                raise ValueError('请选择存在的绝对输出目录。')
            jobs.append(self._build_job(spec, credential, output, uuid4().hex, True))

        directories = []
        try:
            for job in jobs:
                directory = data_directory(job['output'])
                directory.ensure(exist_ok=False)
                directories.append(directory)
            with self.connection() as db:
                for job in jobs:
                    self._save_job(db, job)
                # A close/crash after committing the jobs must not restore the
                # submitted rows as a fresh draft and risk double submission.
                if draft_after is not None:
                    self._save_draft(db, draft_after)
        except Exception:
            for directory in directories:
                try:
                    directory.remove()
                except (OSError, ValueError, RuntimeError):
                    pass
            raise
        return jobs

    def _build_job(self, spec, credential, output, identifier, defer_snapshot):
        from .skill_rules import load_snapshot
        skill=load_snapshot(spec.get('prompt_skill','none'))
        destination = output.resolve() / ('图片翻版_' + time.strftime('%Y%m%d_%H%M%S') + '_' + identifier[:8])
        refs = [] if defer_snapshot else self._snapshot_references(identifier, spec['references'])
        job = {'schema': 1, 'id': identifier, 'created': time.time(), 'credential': credential,
               'spec': deepcopy(spec), 'references': refs, 'output': str(destination),
               'snapshot_pending': defer_snapshot,
               'status': 'ready', 'error': '', 'attempts': [], 'cancel_requested': False,
               'items': [{'id': f'{identifier}-{i:04d}', 'index': i, 'prompt': '' if defer_snapshot else variant_prompt(spec, i),
                          'status': 'pending', 'error': '', 'path': ''} for i in range(spec['count'])]}
        if skill:
            job['skill']=skill
            job['schema']=4
        if spec.get('rewrite_enabled'):
            from .planning import initial_plan
            job['planning'] = initial_plan(spec['count'], spec['rewrite_model'])
            job['status'] = 'planning'
            for item in job['items']: item['prompt'] = ''
        return job

    def prepare_snapshot(self, job):
        if not job.get('snapshot_pending'):
            return
        refs = self._snapshot_references(job['id'], job['spec']['references'])
        if not job.get('planning'):
            for item in job['items']:
                item['prompt'] = variant_prompt(job['spec'], item['index'])
        job.update(references=refs, snapshot_pending=False)
        self.save(job)

    def _snapshot_references(self, identifier, sources):
        refs = []
        assets = data_directory(self.root / identifier / 'references')
        assets.ensure()
        for source in sources:
            raw, ref = snapshot_reference(self.root, source)
            assets.file(ref['file']).write_bytes(raw)
            refs.append(ref)
        return refs

    def asset(self, job, ref):
        filename = ref['file']
        if Path(filename).name != filename or len(filename.split('.')[0]) != 64:
            raise ValueError('参考图片记录无效。')
        managed = data_directory(self.root / job['id'] / 'references').file(filename)
        raw = managed.read_bytes()
        if hashlib.sha256(raw).hexdigest() != filename.split('.')[0]:
            raise ValueError('已保存的人物参考图损坏，不会改用其他图片。')
        return raw

    def request_stop(self, identifier):
        job = self.get(identifier)
        if job['spec'].get('mode', 'batch') != 'instant':
            raise ValueError('停止后续图片仅适用于即时模式。')
        data_directory(self.root / identifier).file('stop.json').write_json({'stop': True})

    def stop_requested(self, identifier):
        return data_directory(self.root / identifier).file('stop.json').exists()

    def clear_stop(self, identifier):
        data_directory(self.root / identifier).file('stop.json').remove(missing_ok=True)

    def delete(self, identifier):
        job = self.get(identifier)
        if job['status'] not in ('done', 'partial', 'failed', 'cancelled'):
            raise ValueError('云端批次尚未结束，请先取消并核对结果，不能丢弃活动批次记录。')
        with self.connection() as db:
            db.execute('DELETE FROM jobs WHERE id=?', (identifier,))
        # User output and reference snapshots are deliberately retained.


def summary(job):
    done = sum(item['status'] == 'done' for item in job['items'])
    failed = sum(item['status'] == 'failed' for item in job['items'])
    counts = (job.get('attempts') or [{}])[-1].get('counts') or {}
    return done, failed, counts
