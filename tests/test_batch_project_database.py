"""Indexed storage through the production Store, with isolated project data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import copy
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from model.AppDataStorage import ApplicationStorage
from app_plugins.builtin.batch_text_video.project_database import ProjectTransaction, queue_data
from app_plugins.builtin.batch_text_video.store import ProfileStore, Store


def job(identifier):
    return dict(id=identifier, name=identifier, title='Title', body='Body', path='',
                status='待生成', output='', error='')


class ProjectDatabaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root)
        first = self.store.load()
        first['jobs'] = [job('primary')]
        first = self.store.save(first, first['revision'])
        second = self.store.create_profile(first, '第二项目')
        self.second = second['active_profile']
        second['jobs'] = [job('secondary')]
        second['copy_pool'] = [dict(job('source'), body='Retain this pool')]
        second = self.store.save(second, second['revision'])
        self.store.select_profile(second, 'default')
        self.plan = self.store.add_render_plan(self.second, ['secondary'])
        self.original = self.store.path.read_bytes()

    def test_migration_matches_saved_projects_and_preserves_legacy(self):
        profiles = {key: self.store.read_profile(key) for key in ('default', self.second)}
        old = self.store.load()
        self.store.enable_indexed_storage()
        state = self.store.load()
        self.assertEqual(state['revision'], old['revision'])
        self.assertEqual(state['render_plans'], old['render_plans'])
        self.assertEqual(state['shared_music_pools'], old['shared_music_pools'])
        for key, expected in profiles.items():
            self.assertEqual(self.store.read_profile(key), expected)
        inactive = next(p for p in state['profiles'] if p['id'] == self.second)
        self.assertNotIn('data', inactive)
        self.assertEqual(queue_data(inactive)['jobs'][0]['id'], 'secondary')
        self.assertEqual(self.store.path.read_bytes(), self.original)

    def test_switch_and_stage_load_only_needed_projects(self):
        self.store.enable_indexed_storage()
        editor = self.store.load()
        editor['jobs'][0]['title'] = 'Retained'
        read = ProjectTransaction.project
        read_ids = []

        def traced(db, key):
            read_ids.append(key)
            return read(db, key)

        with patch.object(ProjectTransaction, 'project', traced):
            switched = self.store.commit_editor(editor, switch_to=self.second, stage_queue=True)
        self.assertEqual(read_ids, ['default', self.second])
        self.assertEqual(switched['active_profile'], self.second)
        self.assertEqual(len(switched['render_plans']), 1)
        self.assertEqual(self.store.read_profile('default')[1]['jobs'][0]['title'], 'Retained')

    def test_atomic_queue_edit_and_delete_preserves_other_fields(self):
        self.store.enable_indexed_storage()
        active = self.store.load()
        expected = {p['id']: p.get('revision', 0) for p in active['profiles']}
        active['jobs'][0]['title'] = 'Save with checks'
        with self.assertRaisesRegex(ValueError, '勾选记录已变化'):
            self.store.set_render_checks({self.second: {'missing': True}}, editor=active)
        self.assertEqual(self.store.load()['jobs'][0]['title'], 'Title')
        changed = self.store.set_render_checks(
            {self.second: {'secondary': False}}, expected_profile_revisions=expected, editor=active)
        self.assertEqual(changed['jobs'][0]['title'], 'Save with checks')
        self.assertEqual(changed['render_plans'], [])
        deleted = self.store.delete_render_jobs({self.second: ['secondary']})
        self.assertEqual(deleted['jobs'][0]['id'], 'primary')
        _, data = self.store.read_profile(self.second)
        self.assertEqual(data['jobs'], [])
        self.assertEqual(data['copy_pool'][0]['body'], 'Retain this pool')

    def test_background_completion_persists_through_switch_and_stale_worker_rejects(self):
        self.store.enable_indexed_storage()
        worker = ProfileStore(self.root, self.second)
        submitted = worker.load()
        self.store.update_render_plan(self.plan['id'], 'submitted', 'mock-id')
        editor = self.store.load()
        output = self.root / 'output.mp4'
        output.touch()
        with patch.object(ProjectTransaction, 'project', side_effect=AssertionError('worker read unrelated project')):
            worker.completed(submitted, 'secondary', output, None)
        self.assertGreater(worker.current_revision(), submitted['revision'])
        switched = self.store.commit_editor(editor, switch_to=self.second, stage_queue=True)
        self.assertEqual(switched['jobs'][0]['output'], str(output))
        self.assertEqual(switched['render_plans'][0]['task_id'], 'mock-id')
        with self.assertRaisesRegex(ValueError, '排队期间被修改'):
            worker.completed(submitted, 'secondary', output, None)
        self.assertEqual(self.store.path.read_bytes(), self.original)

    def test_create_delete_and_restart_keeps_indexed_rows_consistent(self):
        self.store.enable_indexed_storage()
        existing = self.store.load()
        cloned = self.store.create_profile(existing, '第三项目', clone=True)
        revision = next(profile for profile in cloned['profiles'] if profile['id'] == self.second)['revision']
        state = self.store.delete_profile(self.second, expected_profile_revision=revision)
        self.assertEqual(state['active_profile'], cloned['active_profile'])
        self.assertEqual(len(state['profiles']), 2)
        self.assertEqual(state['render_plans'], [])
        new = Store(self.root)
        self.assertEqual(new.current_revision(), state['revision'])
        self.assertEqual(new.load()['jobs'][0]['id'], 'primary')
        with self.assertRaisesRegex(ValueError, '配置已不存在'):
            new.read_profile(self.second)
        with closing(new.database.connect(read_only=True)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(db.execute('SELECT count(*) FROM project_data').fetchone(), (2,))

    def test_failed_migration_leaves_source_authoritative(self):
        with patch.object(ProjectTransaction, 'save', side_effect=OSError('simulated disk failure')):
            with self.assertRaisesRegex(OSError, 'disk failure'):
                self.store.enable_indexed_storage()
        self.assertFalse(self.store.database.exists())
        self.assertEqual(self.store.path.read_bytes(), self.original)
        self.store.enable_indexed_storage()
        self.assertEqual(self.store.load()['jobs'][0]['id'], 'primary')

    def test_disconnected_volume_cannot_commit(self):
        class Guard:
            disconnected = False

            def check(self, _path, *, write=False):
                if self.disconnected and write:
                    raise OSError('simulated volume loss')

        self.store.enable_indexed_storage()
        guard = Guard()
        storage = ApplicationStorage(self.root, guard=guard)
        self.store.database = storage.file_at(self.store.database.path)
        state = self.store.load()
        state['jobs'][0]['title'] = 'unsaved'
        write = self.store._write_state

        def disconnect(edited):
            write(edited)
            guard.disconnected = True

        try:
            with patch.object(self.store, '_write_state', side_effect=disconnect):
                with self.assertRaisesRegex(OSError, 'volume loss'):
                    self.store.commit_editor(state, stage_queue=True)
        finally:
            guard.disconnected = False
        self.assertEqual(self.store.load()['jobs'][0]['title'], 'Title')
        self.assertEqual(len(storage.connections), 0)

    def test_concurrent_stale_edit_is_rejected(self):
        self.store.enable_indexed_storage()
        barrier = threading.Barrier(2)

        def edit(title):
            store = Store(self.root)
            state = store.load()
            state['jobs'][0]['title'] = title
            barrier.wait(timeout=10)
            try:
                store.commit_editor(state)
                return title
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(edit, ('first', 'second')))
        winner = [title for title in results if title]
        self.assertEqual(len(winner), 1)
        self.assertEqual(self.store.load()['jobs'][0]['title'], winner[0])

    def test_global_queue_shows_inactive_jobs_without_loading_their_pools(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.batch_text_video.ui import BatchTextVideoDialog
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.store.enable_indexed_storage()
        with patch.object(BatchTextVideoDialog, 'request_background'), patch.object(BatchTextVideoDialog, 'update_preview'):
            window = BatchTextVideoDialog(store=self.store)
            try:
                app.processEvents()
                flat = window.render_queue_panel.flat
                self.assertIn((self.second, 'secondary'), flat.entries)
                self.assertNotIn('copy_pool', flat.entries[(self.second, 'secondary')]['settings'])
                self.assertTrue(flat.commit({self.second: {'secondary': False}}))
                self.assertFalse(flat.is_checked((self.second, 'secondary')))
                self.assertEqual(self.store.read_profile(self.second)[1]['copy_pool'][0]['body'], 'Retain this pool')
            finally:
                window.close()
                window.deleteLater()
                app.processEvents()

    def test_plugin_migrates_on_first_open_only_when_owner_is_idle(self):
        from types import SimpleNamespace
        from app_plugins.builtin.batch_text_video.plugin import BatchTextVideoPlugin

        for settled in (False, True):
            manager = SimpleNamespace(is_owner_settled=lambda owner: settled and owner == 'batch_text_video')
            plugin = BatchTextVideoPlugin()
            plugin.context = SimpleNamespace(background_tasks=manager, parent_widget=None)
            with patch('app_plugins.builtin.batch_text_video.store.Store', return_value=self.store), \
                 patch('app_plugins.builtin.batch_text_video.ui.BatchTextVideoDialog') as window:
                self.assertIs(plugin.open_dialog(), window.return_value)
                self.assertEqual(self.store.database.exists(), settled)
                window.assert_called_once_with(plugin.context, self.store, parent=None)
        self.assertEqual(self.store.path.read_bytes(), self.original)
