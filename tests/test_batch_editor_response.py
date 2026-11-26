import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app_plugins.builtin.batch_text_video.pools import apply_pairs
from app_plugins.builtin.batch_text_video.store import ProfileStore, Store, file_identity


class EditorResponseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = Store(self.root)
        original = self.store.load()
        original['jobs'] = [self.job('a')]
        original = self.store.save(original, original['revision'])
        incoming = self.store.create_profile(original, '第二项目')
        self.other = incoming['active_profile']
        incoming['jobs'] = [self.job('b')]
        incoming = self.store.save(incoming, incoming['revision'])
        self.editor = self.store.select_profile(incoming, 'default')

    @staticmethod
    def job(identifier):
        return dict(id=identifier, path='', title='Title', body='Body',
                    name=identifier, status='待生成', output='', error='')

    def test_clean_save_does_not_write_and_dirty_switch_stages_with_one_write(self):
        with patch.object(self.store, '_write_state', wraps=self.store._write_state) as write:
            clean = self.store.commit_editor(self.editor)
            self.assertEqual(clean['revision'], self.editor['revision'])
            write.assert_not_called()
            self.editor['jobs'][0]['title'] = 'Edited title'
            self.editor['settings']['export_workers'] = 6
            result = self.store.commit_editor(self.editor, switch_to=self.other, stage_queue=True)
            write.assert_called_once()
        self.assertEqual(result['active_profile'], self.other)
        self.assertEqual(result['settings']['export_workers'], 6)
        self.assertEqual(result['jobs'][0]['id'], 'b')
        self.assertEqual(result['render_plans'][0]['ids'], ['b'])
        self.assertEqual(ProfileStore(self.root, 'default').load()['jobs'][0]['title'], 'Edited title')

    def test_queue_commit_preserves_other_profile_and_does_not_publish_partial_changes(self):
        plan = self.store.add_render_plan(self.other, ['b'])
        worker = ProfileStore(self.root, self.other)
        other = worker.load()
        other['jobs'][0]['title'] = 'Background update'
        worker.save(other, other['revision'])
        self.editor['jobs'][0]['title'] = 'Queued title'
        with patch.object(self.store, '_write_state', wraps=self.store._write_state) as write:
            with self.assertRaisesRegex(ValueError, '已变化'):
                self.store.commit_editor(self.editor, stage_queue=True, selected_ids=['missing'])
            write.assert_not_called()
            result = self.store.commit_editor(self.editor, stage_queue=True)
            write.assert_called_once()
        self.assertEqual(result['jobs'][0]['title'], 'Queued title')
        self.assertEqual([entry['id'] for entry in result['render_plans'][:1]], [plan['id']])
        self.assertEqual(result['render_plans'][1]['ids'], ['a'])
        self.assertEqual(worker.load()['jobs'][0]['title'], 'Background update')
        with self.assertRaisesRegex(ValueError, '已被其他窗口'):
            self.store.commit_editor(self.editor, switch_to=self.other)

    def test_total_list_combines_pending_editor_and_check_changes(self):
        expected = {profile['id']: profile.get('revision', 0) for profile in self.editor['profiles']}
        self.editor['jobs'][0]['body'] = 'Edited before toggle'
        with patch.object(self.store, '_write_state', wraps=self.store._write_state) as write:
            result = self.store.set_render_checks(
                {'default': {'a': False}, self.other: {'b': True}},
                expected_profile_revisions=expected, editor=self.editor)
            write.assert_called_once()
        self.assertEqual(result['jobs'][0]['body'], 'Edited before toggle')
        self.assertIs(result['jobs'][0]['render_checked'], False)
        self.assertEqual([plan['ids'] for plan in result['render_plans']], [['b']])

    def test_pairing_checks_repeated_media_once_and_reuses_original_jobs(self):
        media = self.root / 'shared.mp4'
        media.touch()
        pairs = [{'copy': self.job(str(i)), 'path': str(media)} for i in range(100)]
        for entry in pairs:
            entry['copy']['name'] = '共同名称'
        state = copy.deepcopy(self.editor)
        state['jobs'] = []
        with patch('app_plugins.builtin.batch_text_video.pools.file_identity', wraps=file_identity) as resolve:
            self.assertEqual(apply_pairs(state, pairs), (100, 0))
            resolve.assert_called_once_with(str(media))
        self.assertEqual(state['jobs'][99]['name'], '共同名称_100')
        ids = [job['id'] for job in state['jobs']]
        self.assertEqual(apply_pairs(state, pairs), (0, 0))
        self.assertEqual([job['id'] for job in state['jobs']], ids)

    def test_large_pairing_only_creates_pickers_for_visible_rows(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.batch_text_video.pool_ui import PairingDialog
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        dialog = PairingDialog([self.job(str(i)) for i in range(500)], [])
        try:
            dialog.show()
            app.processEvents()
            self.assertGreater(len(dialog.table.editors), 0)
            self.assertLess(len(dialog.table.editors), 100)
            self.assertNotIn((499, 4), dialog.table.editors)
            dialog.apply_row_voices('', [499])
            self.assertNotIn((499, 4), dialog.table.editors)
            dialog.table.scrollToBottom()
            app.processEvents()
            self.assertIn((499, 4), dialog.table.editors)
            self.assertEqual(dialog.table.editors[499, 4].currentData(), '')
        finally:
            dialog.close()
            dialog.deleteLater()
