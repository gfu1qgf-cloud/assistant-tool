"""Indexed project storage. The old JSON is retained as a migration source."""
from contextlib import closing, contextmanager
import copy
import json
import os
import uuid

from model.AppDataStorage import data_directory, data_file, data_io
from .pools import RESOURCE_KEYS

DATABASE_NAME = 'projects.sqlite3'
SUMMARY_KEY = '_queue_summary'
SCHEMA = (
    'CREATE TABLE workspace (id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER NOT NULL, data TEXT NOT NULL)',
    'CREATE TABLE project (id TEXT PRIMARY KEY NOT NULL, position INTEGER NOT NULL, revision INTEGER NOT NULL, '
    'metadata TEXT NOT NULL, summary TEXT NOT NULL)',
    'CREATE TABLE project_data (id TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL)',
)
QUEUE_FIELDS = frozenset({
    'id', 'name', 'label', 'path', 'status', 'output', 'error', 'render_checked', 'render_dirty',
    'render_dirty_reason', 'render_timing', 'task_id', 'task_dir', 'task_type', 'task_date',
    'task_year', 'task_filename_auto', 'task_audio_name',
})


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _summary(payload):
    if payload is None:
        return None
    rules = payload.get('settings', {}).get('task_naming_rules', {})
    return {
        'jobs': [{key: value for key, value in job.items() if key in QUEUE_FIELDS}
                 for job in payload.get('jobs', ())],
        'settings': {'task_naming_rules': rules},
    }


def queue_data(profile):
    """Data needed for the global queue and filenames."""
    return profile.get('data') or profile.get(SUMMARY_KEY) or {}


@contextmanager
def project_transaction(managed, *, write=False):
    # Keep journal files on the guarded volume, including during migration.
    with closing(managed.connect(read_only=not write, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield db
            if write:
                db.commit()
        finally:
            if db.in_transaction:
                db.rollback()


def import_json(directory, state):
    """Build and check a separate DB before publishing the completed migration."""
    destination = data_file(directory / DATABASE_NAME)
    if destination.exists():
        with project_transaction(destination) as db:
            ProjectTransaction(db).header()
        return
    area = data_directory(directory)
    area.ensure()
    temporary = area.file(f'.projects-{uuid.uuid4().hex}.sqlite3')
    try:
        with project_transaction(temporary, write=True) as db:
            for statement in SCHEMA:
                db.execute(statement)
            db.execute('PRAGMA user_version=1')
            ProjectTransaction(db).save(copy.deepcopy(state))
            if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise ValueError('批量文案视频数据库初始化校验失败。')
        if temporary.storage:
            temporary.storage.check(temporary.path, write=True)
        if destination.storage:
            destination.storage.check(destination.path, write=True)
        try:
            # Neither operation may overwrite a competing successful import.
            if os.name == 'nt':
                data_io.rename(temporary.path, destination.path)
            else:
                data_io.link(temporary.path, destination.path)
        except FileExistsError:
            with project_transaction(destination) as db:
                ProjectTransaction(db).header()
    finally:
        temporary.remove(missing_ok=True)


class ProjectTransaction:
    def __init__(self, db):
        self.db = db
        self.raw_projects = {}
        self.saved_profiles = None

    def header(self):
        version, = self.db.execute('PRAGMA user_version').fetchone()
        row = self.db.execute('SELECT revision, data FROM workspace WHERE id=1').fetchone()
        if version != 1 or row is None:
            raise ValueError('批量文案视频数据库格式异常，原记录已保留。')
        state = json.loads(row[1])
        if state.get('version') != 1 or not isinstance(state.get('active_profile'), str):
            raise ValueError('批量文案视频数据库工作区记录无效。')
        state['revision'] = row[0]
        return state

    def catalog(self):
        if self.saved_profiles is None:
            self.saved_profiles = {
                key: (position, revision, metadata, summary)
                for key, position, revision, metadata, summary in self.db.execute(
                    'SELECT id, position, revision, metadata, summary FROM project ORDER BY position')
            }
        return self.saved_profiles

    def project(self, key):
        if key not in self.raw_projects:
            row = self.db.execute('SELECT data FROM project_data WHERE id=?', (key,)).fetchone()
            if row is None:
                raise ValueError('项目数据不存在，请检查批量文案视频数据库。')
            self.raw_projects[key] = row[0]
        return json.loads(self.raw_projects[key])

    def load(self, project_ids=(), *, all_projects=False):
        state = self.header()
        active = state['active_profile']
        needed = {active, *project_ids}
        state['profiles'] = []
        for key, (_, _, metadata, summary) in self.catalog().items():
            row = json.loads(metadata)
            row[SUMMARY_KEY] = json.loads(summary)
            if all_projects or key in needed:
                row['data'] = self.project(key)
            state['profiles'].append(row)
        active_data = next((row['data'] for row in state['profiles'] if row['id'] == active), None)
        if not isinstance(active_data, dict):
            raise ValueError('当前项目记录无效，未覆盖数据库。')
        state.update(copy.deepcopy(active_data))
        return state

    def hydrate(self, state, *ids):
        needed = set(ids)
        for profile in state['profiles']:
            if profile['id'] in needed and 'data' not in profile:
                profile['data'] = self.project(profile['id'])

    def revision(self, identifier=None):
        if identifier is None:
            row = self.db.execute('SELECT revision FROM workspace WHERE id=1').fetchone()
            if row is None:
                raise ValueError('批量文案视频数据库工作区记录无效。')
            return row[0]
        row = self.db.execute('SELECT revision FROM project WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise ValueError('渲染配置已不存在，请重新加入队列。')
        return row[0]

    def save_header(self, state):
        metadata = {key: value for key, value in state.items()
                    if key not in RESOURCE_KEYS and key not in ('profiles', 'revision')}
        self.db.execute('INSERT OR REPLACE INTO workspace VALUES (1, ?, ?)',
                        (state['revision'], _encoded(metadata)))

    def save_profile(self, identifier, profile_revision, payload):
        result = self.db.execute('SELECT metadata FROM project WHERE id=?', (identifier,)).fetchone()
        record = json.loads(result[0])
        record['revision'] = profile_revision
        self.db.execute('UPDATE project SET revision=?, metadata=?, summary=? WHERE id=?',
                        (profile_revision, _encoded(record), _encoded(_summary(payload)), identifier))
        self.db.execute('UPDATE project_data SET data=? WHERE id=?', (_encoded(payload), identifier))
        self.saved_profiles = None
        self.raw_projects.pop(identifier, None)

    def save(self, state):
        from .pools import snapshot

        self.save_header(state)
        old_rows = self.catalog()
        updated_rows = {}
        for position, profile in enumerate(state['profiles']):
            key = profile['id']
            previous = old_rows.get(key)
            record = {name: value for name, value in profile.items()
                      if name not in ('data', SUMMARY_KEY)}
            payload = snapshot(state) if key == state['active_profile'] else profile.get('data')
            if key == state['active_profile'] or 'data' in profile or previous is None:
                encoded = _encoded(payload)
                previous_payload = self.raw_projects.get(key)
                if encoded != previous_payload:
                    self.db.execute('INSERT OR REPLACE INTO project_data VALUES (?, ?)', (key, encoded))
                    self.raw_projects[key] = encoded
                summary = _encoded(_summary(payload))
            else:
                summary = previous[3]
            current = (position, profile.get('revision', 0), _encoded(record), summary)
            if current != previous:
                self.db.execute('INSERT OR REPLACE INTO project VALUES (?, ?, ?, ?, ?)', (key, *current))
            updated_rows[key] = current
            profile[SUMMARY_KEY] = json.loads(summary)
        removed = old_rows.keys() - updated_rows.keys()
        if removed:
            self.db.executemany('DELETE FROM project_data WHERE id=?', ((key,) for key in removed))
            self.db.executemany('DELETE FROM project WHERE id=?', ((key,) for key in removed))
        self.saved_profiles = updated_rows
