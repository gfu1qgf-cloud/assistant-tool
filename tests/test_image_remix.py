import base64
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PIL import Image
import requests
from model.AppDataStorage import data_directory, data_file
from model.AIProviderKeys import KEYS_CONFIG_KEY, provider_key_identity
from app_plugins.builtin.image_remix.store import Store, summary
from app_plugins.builtin.image_remix.prompts import validate_spec, variant_prompt, MODELS
from app_plugins.builtin.image_remix.service import (Service, new_attempt, batch_lines,
    credential_config, credential_identity, run_operation)
from app_plugins.builtin.image_remix.client import BatchClient, APIError


def png():
    output = io.BytesIO(); Image.new('RGB', (32, 48), '#1298de').save(output, 'PNG')
    return output.getvalue()


def spec(root, **values):
    return {'prompt': '耶稣抱着白鸽，湖边，柔和晨光，写实风格', 'count': 3,
            'innovation': 20, 'quality': 'medium', 'size': '1024x1536',
            'model': MODELS[0], 'output': str(root), 'references': [], **values}


class FakeClient:
    def __init__(self):
        self.uploads = []; self.creates = []; self.results = {}; self.recovered = None
        self.cloud = {'id': 'batch_test', 'status': 'in_progress', 'request_counts': {'completed': 0}}
        self.create_error = None; self.closed = False; self.cancels = []

    def upload(self, raw, name, purpose):
        self.uploads.append((raw, name, purpose)); return 'file-' + str(len(self.uploads))

    def create(self, identifier, metadata):
        self.creates.append((identifier, metadata))
        if self.create_error: raise self.create_error
        return deepcopy(self.cloud)

    def retrieve(self, identifier): return deepcopy(self.cloud)
    def recover(self, *args): return deepcopy(self.recovered)
    def cancel_batch(self, identifier): self.cancels.append(identifier)
    def lines(self, identifier): yield from self.results[identifier]
    def close(self): self.closed = True


class RemixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / 'private')
        self.client = FakeClient()
        self.service = Service(self.store, self.client)

    def tearDown(self): self.temp.cleanup()
    def create(self, **values): return self.store.create(spec(self.root, **values), 'fingerprint')

    def test_create_many_rolls_back_all_rows_if_save_fails(self):
        specs = [spec(self.root, prompt='山间小屋'), spec(self.root, prompt='海边日落')]
        save = self.store._save_job

        def fail_second(db, job):
            if job['spec']['prompt'] == '海边日落':
                raise OSError('disk full')
            save(db, job)

        with patch.object(self.store, '_save_job', side_effect=fail_second):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.store.create_many(specs, 'fingerprint')
        self.assertEqual(self.store.all(), [])
        self.assertEqual(list(self.root.glob('图片翻版_*')), [])

    def test_create_many_worker_continues_when_one_row_fails(self):
        specs = [spec(self.root, prompt='山间小屋'), spec(self.root, prompt='海边日落')]
        jobs = self.store.create_many(specs, 'fingerprint')
        client = FakeClient()
        payload = {'action': 'create_many', 'root': str(self.store.root), 'ids': [job['id'] for job in jobs]}
        with patch('app_plugins.builtin.image_remix.service.credential_config', return_value={}), \
             patch('app_plugins.builtin.image_remix.service.read_provider_key', return_value='test-key'), \
             patch('app_plugins.builtin.image_remix.service.BatchClient', side_effect=[OSError('offline'), client]):
            result = run_operation(payload, Mock())
        self.assertEqual(len(result['messages']), 1)
        self.assertEqual(self.store.get(jobs[0]['id'])['network_failures'], 1)
        self.assertEqual(self.store.get(jobs[1]['id'])['status'], 'running')
        self.assertEqual(client.creates[0][1]['remix_job'], jobs[1]['id'])

    def test_batch_draft_is_cleared_in_same_transaction_as_jobs(self):
        original = {'prompt': '单条独立', 'batch_rows': [{'prompt': '测试批量'}]}
        self.store.draft(original)
        cleared = {**original, 'batch_rows': []}
        specs = [spec(self.root, prompt='测试批量')]
        with patch.object(self.store, '_save_draft', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                self.store.create_many(specs, 'fingerprint', draft_after=cleared)
        self.assertEqual(self.store.draft(), original)
        self.assertEqual(self.store.all(), [])
        self.assertFalse(list(self.root.glob('图片翻版_*')))
        self.store.create_many(specs, 'fingerprint', draft_after=cleared)
        self.assertEqual(self.store.draft(), cleared)
        self.assertEqual(len(self.store.all()), 1)

    def submitted(self, **values):
        job = self.create(**values); self.service.advance(job); return job

    def row(self, job, index, *, raw=None):
        attempt = job['attempts'][-1]
        return {'custom_id': attempt['token'] + ':' + job['items'][index]['id'],
                'response': {'status_code': 200, 'body': {'data': [
                    {'b64_json': base64.b64encode(raw or png()).decode()}], 'usage': {'total_tokens': 5}}}, 'error': None}

    def finish(self, job, rows=None, status='completed'):
        self.client.cloud.update(status=status, output_file_id='file-output')
        self.client.results['file-output'] = rows if rows is not None else [self.row(job, i) for i in range(len(job['items']))]
        return self.service.advance(self.store.get(job['id']))

    def test_validation_rejects_empty_prompt_and_bad_counts(self):
        for value in ('', ' ' * 10, 'a' * 12001):
            with self.assertRaises(ValueError): validate_spec(spec(self.root, prompt=value))
        for count in (0, 501, True, 2.5):
            with self.assertRaises(ValueError): validate_spec(spec(self.root, count=count))

    def test_no_silent_unsupported_model_or_size_fallback(self):
        for values in ({'model': 'text-model'}, {'size': '100x1'}, {'quality': 'ultra'}, {'innovation': -1}):
            with self.assertRaises(ValueError): validate_spec(spec(self.root, **values))

    def test_creation_is_durable_before_network_and_unique_output(self):
        a = self.create(); b = self.create()
        self.assertNotEqual(a['output'], b['output'])
        self.assertEqual(Store(self.root / 'private').get(a['id'])['spec']['prompt'], a['spec']['prompt'])
        self.assertEqual(self.client.creates, [])
        self.assertNotIn('API_KEY', json.dumps(self.store.all()))

    def test_double_delivery_id_is_idempotent(self):
        a = self.create()
        b = self.store.create(spec(self.root), 'fingerprint', identifier=a['id'])
        self.assertEqual(a, b); self.assertEqual(len(self.store.all()), 1)

    def test_enqueue_is_durable_without_decoding_on_gui_thread(self):
        with patch('app_plugins.builtin.image_remix.reference_inputs.normalize_image', side_effect=AssertionError('GUI decode')):
            job = self.store.create(spec(self.root, references=['not-yet-read.png']), 'identity', defer_snapshot=True)
        self.assertTrue(self.store.get(job['id'])['snapshot_pending'])
        self.assertEqual(job['items'][0]['prompt'], '')

    def test_deferred_snapshot_is_completed_before_upload(self):
        path = self.root / 'person.png'; data_file(path).write_bytes(png())
        job = self.store.create(spec(self.root, references=[str(path)]), 'identity', defer_snapshot=True)
        self.service.advance(job)
        saved = self.store.get(job['id'])
        self.assertFalse(saved['snapshot_pending']); self.assertTrue(saved['items'][0]['prompt'])
        self.assertEqual(len(saved['references']), 1)

    def test_output_requires_explicit_valid_folder(self):
        for folder in ('', 'relative', str(self.root / 'missing')):
            with self.assertRaises(ValueError): self.create(output=folder)

    def test_low_and_high_innovation_are_distinct_visible_recipes(self):
        low = variant_prompt(spec(self.root, innovation=0), 0)
        high = variant_prompt(spec(self.root, innovation=100), 0)
        self.assertIn('不改变主题', low); self.assertIn('自主重构', high)
        self.assertNotEqual(variant_prompt(spec(self.root), 0), variant_prompt(spec(self.root), 1))

    def test_reference_identity_is_protected_even_at_high_innovation(self):
        prompt = variant_prompt(spec(self.root, innovation=100, references=['face.png']), 1)
        self.assertIn('不授权改变人物身份', prompt)

    def test_reference_snapshot_survives_original_change(self):
        path = self.root / 'person.png'; data_file(path).write_bytes(png())
        job = self.create(references=[str(path)])
        raw = self.store.asset(job, job['references'][0])
        data_file(path).write_bytes(b'changed')
        self.assertEqual(self.store.asset(job, job['references'][0]), raw)

    def test_reference_corruption_is_not_silently_ignored(self):
        path = self.root / 'person.png'; data_file(path).write_bytes(png())
        job = self.create(references=[str(path)])
        saved = self.root / 'private' / job['id'] / 'references' / job['references'][0]['file']
        data_file(saved).write_bytes(b'broken')
        with self.assertRaises(ValueError): self.service.advance(job)
        self.assertFalse(self.client.creates)

    def test_text_only_uses_generations_batch(self):
        job = self.submitted()
        endpoint, raw = batch_lines(job, job['attempts'][-1])
        self.assertEqual(endpoint, '/v1/images/generations')
        lines = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(row['body']['n'] == 1 and 'images' not in row['body'] for row in lines))
        self.assertEqual(len(self.client.creates), 1)

    def test_reference_uses_edits_json_file_id_and_uploaded_once(self):
        path = self.root / 'face.png'; data_file(path).write_bytes(png())
        job = self.submitted(references=[str(path)])
        endpoint, raw = batch_lines(job, job['attempts'][-1])
        self.assertEqual(endpoint, '/v1/images/edits')
        self.assertEqual([row[2] for row in self.client.uploads], ['user_data', 'batch'])
        for row in map(json.loads, raw.splitlines()):
            self.assertEqual(row['body']['images'], [{'file_id': 'file-1'}])

    def test_durable_intent_precedes_create_post(self):
        job = self.create()
        original = self.client.create
        def create(*args):
            saved = self.store.get(job['id'])
            self.assertEqual(saved['attempts'][-1]['state'], 'submitting')
            return original(*args)
        self.client.create = create
        self.service.advance(job)

    def test_timeout_never_automatically_reposts(self):
        self.client.create_error = APIError('timeout')
        job = self.submitted()
        self.assertEqual(job['status'], 'unknown')
        for _ in range(3): self.service.advance(self.store.get(job['id']))
        self.assertEqual(len(self.client.creates), 1)
        with self.assertRaises(ValueError): new_attempt(job, retry=True)

    def test_restart_recovers_lost_batch_response_by_token(self):
        self.client.create_error = APIError('timeout')
        job = self.submitted(); self.client.recovered = deepcopy(self.client.cloud)
        resumed = Service(Store(self.root / 'private'), self.client).advance(self.store.get(job['id']))
        self.assertEqual(resumed['attempts'][-1]['batch_id'], 'batch_test')
        self.assertEqual(len(self.client.creates), 1)

    def test_definite_rejection_fails_items_and_requires_explicit_retry(self):
        self.client.create_error = APIError('403', definite=True)
        job = self.submitted()
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(summary(job)[:2], (0, 3))
        self.service.advance(job); self.assertEqual(len(self.client.creates), 1)

    def test_upload_permission_failure_does_not_loop_automatically(self):
        self.client.upload = Mock(side_effect=APIError('quota', definite=True))
        job = self.submitted()
        self.assertEqual(job['status'], 'failed')
        self.service.advance(job); self.assertEqual(self.client.upload.call_count, 1)
        self.assertFalse(self.client.creates)

    def test_restart_does_not_resubmit_known_batch(self):
        job = self.submitted()
        self.service.advance(self.store.get(job['id']))
        self.assertEqual(len(self.client.creates), 1)

    def test_shuffled_results_map_by_custom_id(self):
        job = self.submitted()
        result = self.finish(job, [self.row(job, i) for i in (2, 0, 1)])
        self.assertEqual(result['status'], 'done')
        for item in result['items']:
            self.assertEqual(Path(item['path']).name, f'{item["index"] + 1:04d}.png')
            self.assertTrue(Path(item['path']).is_file())

    def test_download_replay_does_not_duplicate_images_or_generate(self):
        job = self.submitted(); result = self.finish(job)
        before = sorted(Path(result['output']).iterdir())
        result['status'] = 'collecting'; result['attempts'][-1]['state'] = 'cloud'; self.store.save(result)
        result = self.service.advance(result)
        self.assertEqual(before, sorted(Path(result['output']).iterdir()))
        self.assertEqual(len(self.client.creates), 1)

    def test_missing_results_are_failed_not_success(self):
        job = self.submitted(); result = self.finish(job, [self.row(job, 0)])
        self.assertEqual(result['status'], 'partial'); self.assertEqual(summary(result)[:2], (1, 2))

    def test_error_file_is_consumed(self):
        job = self.submitted()
        self.client.cloud['error_file_id'] = 'file-errors'
        row = {'custom_id': job['attempts'][-1]['token'] + ':' + job['items'][1]['id'],
               'error': {'code': 'moderation_blocked'}}
        self.client.results['file-errors'] = [row]
        result = self.finish(job, [self.row(job, 0), self.row(job, 2)])
        self.assertEqual(summary(result)[:2], (2, 1))
        self.assertIn('moderation_blocked', result['items'][1]['error'])

    def test_foreign_result_is_rejected(self):
        job = self.submitted(); row = self.row(job, 0); row['custom_id'] = 'another:job'
        with self.assertRaises(ValueError): self.finish(job, [row])
        self.assertFalse(list(Path(job['output']).glob('*.png')))

    def test_foreign_batch_id_is_rejected(self):
        job = self.submitted(); self.client.cloud['id'] = 'batch_other'
        with self.assertRaises(ValueError): self.service.advance(job)

    def test_duplicate_result_id_is_rejected(self):
        job = self.submitted()
        with self.assertRaises(ValueError): self.finish(job, [self.row(job, 0), self.row(job, 0)])

    def test_one_broken_result_does_not_block_other_images(self):
        job = self.submitted(); result = self.finish(job, [self.row(job, 0, raw=b'bad'), self.row(job, 1), self.row(job, 2)])
        self.assertEqual(summary(result)[:2], (2, 0)); self.assertEqual(result['status'], 'collecting')
        for _ in range(2): result = self.service.advance(result)
        self.assertEqual(result['status'], 'attention')
        self.assertEqual(len(self.client.creates), 1)

    def test_existing_different_file_is_preserved(self):
        job = self.submitted(); path = Path(job['output']) / '0001.png'
        data_file(path).write_bytes(b'user file')
        result = self.finish(job)
        self.assertEqual(data_file(path).read_bytes(), b'user file')
        self.assertEqual(summary(result)[0], 2)

    def test_retry_contains_only_failed_items_and_new_attempt_token(self):
        job = self.submitted(); job = self.finish(job, [self.row(job, 0)])
        old = job['attempts'][-1]['token']; attempt = new_attempt(job, retry=True)
        self.assertNotEqual(old, attempt['token'])
        endpoint, raw = batch_lines(job, attempt)
        self.assertEqual(len(raw.splitlines()), 2)
        self.assertNotIn(job['items'][0]['id'].encode(), raw)

    def test_old_attempt_results_cannot_poison_retry(self):
        job = self.submitted(); old_row = self.row(job, 1)
        job = self.finish(job, [self.row(job, 0)]); new_attempt(job, retry=True)
        with self.assertRaises(ValueError): self.service.accept_line(job, job['attempts'][-1], old_row)

    def test_cancel_keeps_and_collects_completed_results(self):
        job = self.submitted(); job['cancel_requested'] = True; self.store.save(job)
        job = self.finish(job, [self.row(job, 0)], status='cancelled')
        self.assertEqual(job['status'], 'cancelled'); self.assertEqual(summary(job)[:2], (1, 2))
        self.assertEqual(self.client.cancels, ['batch_test'])

    def test_cancel_before_submission_has_no_paid_post(self):
        job = self.create(); job['cancel_requested'] = True
        self.service.advance(job)
        self.assertEqual(job['status'], 'cancelled'); self.assertFalse(self.client.creates)

    def test_terminal_delete_retains_output(self):
        job = self.submitted()
        with self.assertRaises(ValueError): self.store.delete(job['id'])
        job = self.finish(job); self.store.delete(job['id'])
        self.assertTrue(Path(job['items'][0]['path']).is_file()); self.assertEqual(self.store.all(), [])

    def test_draft_roundtrip_is_managed_and_not_a_job(self):
        self.store.draft(spec(self.root))
        self.assertEqual(Store(self.root / 'private').draft(), spec(self.root))
        self.assertEqual(self.store.all(), [])

    def test_runtime_lock_rejects_concurrent_process_style_access(self):
        with self.store.runtime_lock():
            with self.assertRaises(OSError):
                with Store(self.root / 'private').runtime_lock(): pass

    def test_changed_active_key_can_resume_with_original_saved_key(self):
        pool = {'version': 1, 'active': 'b', 'items': [
            {'id': 'a', 'encrypted': 'dpapi:old'}, {'id': 'b', 'encrypted': 'dpapi:new'}]}
        old = {KEYS_CONFIG_KEY: {'openai': 'dpapi:old'}}
        pinned = credential_config({KEYS_CONFIG_KEY: {'openai': pool}}, provider_key_identity(old, 'openai'))
        self.assertEqual(pinned, old)

    def test_removed_original_key_does_not_use_other_account(self):
        with self.assertRaises(ValueError):
            credential_config({KEYS_CONFIG_KEY: {'openai': 'dpapi:new'}}, 'wrong')

    def test_reentering_same_real_key_can_resume_despite_new_dpapi_ciphertext(self):
        from model.AIProviderKeys import protect_key
        old = {KEYS_CONFIG_KEY: {'openai': protect_key('synthetic-same-key-123456')}}
        new = {KEYS_CONFIG_KEY: {'openai': protect_key('synthetic-same-key-123456')}}
        identity = credential_identity(old)
        self.assertEqual(credential_config(new, identity), new)

    def test_empty_check_does_not_call_network_or_need_key(self):
        context = SimpleNamespace(check_canceled=Mock(), report=Mock())
        with patch('app_plugins.builtin.image_remix.service.BatchClient') as client:
            result = run_operation({'root': str(self.root / 'empty')}, context)
        self.assertEqual(result['jobs'], []); client.assert_not_called()


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock(); self.session.headers = {}
        self.client = BatchClient('TEST_NOT_REAL', session=self.session)

    def test_billable_post_has_timeout_and_no_retry(self):
        self.session.request.side_effect = requests.Timeout()
        with self.assertRaises(APIError) as error:
            self.client.create('file-test', {'endpoint': '/v1/images/generations'})
        self.assertFalse(error.exception.definite)
        self.assertEqual(self.session.request.call_count, 1)
        kwargs = self.session.request.call_args.kwargs
        self.assertEqual(kwargs['timeout'], (10, 60)); self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual(kwargs['json']['completion_window'], '24h')

    def test_http403_is_known_failure_not_retry(self):
        response = Mock(status_code=403); response.json.return_value = {'error': {'message': 'no permission'}}
        self.session.request.return_value = response
        with self.assertRaises(APIError) as error: self.client.retrieve('batch_test')
        self.assertTrue(error.exception.definite); self.assertEqual(self.session.request.call_count, 1)

    def test_nonofficial_path_and_malicious_ids_rejected(self):
        for path in ('https://example.org', '/../x'):
            with self.assertRaises(ValueError): self.client.request('GET', path)
        with self.assertRaises(ValueError): self.client.retrieve('../../other')
        self.session.request.assert_not_called()

    def test_json_lines_handles_arbitrary_stream_chunks(self):
        response = Mock(status_code=200)
        response.iter_content.return_value = [b'{"a":', b'1}\n\n{"b":', b'2}']
        self.session.request.return_value = response
        self.assertEqual(list(self.client.lines('file-test')), [{'a': 1}, {'b': 2}])
        response.close.assert_called_once()

    def test_recovery_uses_pagination_and_matching_metadata(self):
        a = {'id': 'batch_a', 'created_at': 1000, 'metadata': {'remix_job': 'wrong', 'attempt': 't'}}
        b = {'id': 'batch_b', 'created_at': 1000, 'metadata': {'remix_job': 'j', 'attempt': 't'}}
        with patch.object(self.client, 'json', side_effect=[{'data': [a], 'has_more': True}, {'data': [b]}]) as call:
            self.assertEqual(self.client.recover('j', 't', 1000), b)
            self.assertEqual(call.call_args.kwargs['params']['after'], 'batch_a')


class UIPluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from qt_compat import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.plugin import ImageRemixPlugin
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.parent = QtWidgets.QWidget(); self.plugin = ImageRemixPlugin()
        self.context = SimpleNamespace(parent_widget=self.parent, storage=data_directory(self.root / 'private'),
            register_command=Mock(), register_settings_page=Mock(), load_config=lambda: {}, submit_background_task=Mock())
        self.plugin.register(self.context)

    def tearDown(self):
        self.plugin.poll.stop(); self.plugin.watch.stop(); self.parent.deleteLater()
        self.app.processEvents(); self.temp.cleanup()

    def test_plugin_registration_is_lazy_and_uses_public_command(self):
        self.assertIsNone(self.plugin.dialog)
        self.assertEqual(self.context.register_command.call_args.args[0].command_id, 'open')
        self.context.submit_background_task.assert_not_called()
        self.context.register_settings_page.assert_called_once()

    def test_empty_loaded_plugin_does_not_create_periodic_background_cards(self):
        self.plugin.loaded = True
        self.plugin.check()
        self.context.submit_background_task.assert_not_called()

    def test_submit_persists_before_host_queue_accepts(self):
        self.context.load_config = lambda: {KEYS_CONFIG_KEY: {'openai': 'dpapi:mock'}}
        self.context.submit_background_task.side_effect = RuntimeError('queue stopped')
        with patch('app_plugins.builtin.image_remix.plugin.credential_identity', return_value='identity'):
            with self.assertRaises(RuntimeError): self.plugin.submit(spec(self.root))
        jobs = Store(self.root / 'private').all()
        self.assertEqual(len(jobs), 1); self.assertEqual(jobs[0]['status'], 'planning')

    def test_prompt_table_validates_all_rows_before_one_paid_confirmation(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        self.plugin.dialog = dialog
        dialog.inputs.setCurrentIndex(1)
        dialog.output.setText(str(self.root))
        dialog.count.setValue(2)
        dialog.prompt.setPlainText('保留的单条提示词')
        clipboard = QtWidgets.QApplication.clipboard()
        clipboard.setText('"山间小屋\n清晨"\t3\r\n海边日落\t\r\n')
        dialog.paste_prompt_rows()
        self.assertEqual(dialog.selected_prompt_rows(), [0, 1])
        dialog.append_prompt_row()
        dialog.prompt_table.setItem(2, 1, QtWidgets.QTableWidgetItem('1'))
        with patch.object(QtWidgets.QMessageBox, 'question') as question:
            dialog.generate_clicked()
            question.assert_not_called()
        self.assertIn('第 3 行', dialog.status.text())
        dialog.prompt_table.takeItem(2, 1)

        self.context.submit_background_task.side_effect = RuntimeError('queue stopped')
        with patch('app_plugins.builtin.image_remix.plugin.credential_identity', return_value='identity'), \
             patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.Yes) as question:
            dialog.generate_clicked()
            question.assert_called_once()
            self.assertIn('提交 2 条提示词，共生成 5 张', question.call_args.args[2])

        jobs = sorted(Store(self.root / 'private').all(), key=lambda job: job['created'])
        self.assertEqual([(job['spec']['prompt'], len(job['items'])) for job in jobs], [('山间小屋\n清晨', 3), ('海边日落', 2)])
        payload = self.context.submit_background_task.call_args.kwargs['payload']
        self.context.submit_background_task.assert_called_once()
        self.assertEqual(payload['ids'], [job['id'] for job in jobs])
        self.assertEqual(payload['action'], 'create_many')
        self.assertIn('已保存 2 条待处理任务', dialog.status.text())
        self.assertEqual(dialog.prompt_table.rowCount(), 0)
        self.assertIs(dialog.batch_area.currentWidget(), dialog.batch_area.empty)
        self.assertEqual(dialog.prompt.toPlainText(), '保留的单条提示词')
        draft = Store(self.root / 'private').draft()
        self.assertEqual(draft['batch_rows'], [])
        self.assertEqual(draft['prompt'], '保留的单条提示词')

    def test_batch_draft_restores_rows_references_and_tab_after_close(self):
        from qt_compat import QtWidgets, QtTest
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        dialog.inputs.setCurrentIndex(1)
        dialog.prompt.setPlainText('独立的单条提示词')
        for _ in range(3):
            dialog.append_prompt_row()
        dialog.prompt_table.setItem(0, 0, QtWidgets.QTableWidgetItem('  行一\n保留原样  '))
        dialog.prompt_table.setItem(1, 1, QtWidgets.QTableWidgetItem('未写完的数量'))
        dialog.prompt_table.setItem(2, 0, QtWidgets.QTableWidgetItem('只用文字'))
        # A moved reference remains explicit. It must not silently switch
        # to the shared image or to generating without a reference.
        reference = str(self.root / 'moved.png')
        dialog.add_reference(reference)
        dialog.set_row_references(dialog.prompt_table.item(1, 2), dialog.prompt_table.cellWidget(1, 2), [reference])
        dialog.set_row_references(dialog.prompt_table.item(2, 2), dialog.prompt_table.cellWidget(2, 2), [])
        QtTest.QTest.qWait(450)
        original_rows = dialog.batch_draft_rows()
        stored = Store(self.root / 'private').draft()
        self.assertEqual(stored['batch_rows'], original_rows)
        dialog.close()
        reopened = RemixDialog(self.plugin, self.parent)
        self.assertEqual(reopened.inputs.currentIndex(), 1)
        self.assertEqual(reopened.batch_draft_rows(), original_rows)
        self.assertEqual([reopened.row_references(i) for i in range(3)], [None, [reference], []])
        self.assertEqual(reopened.spec()['references'], [reference])
        self.assertEqual(reopened.prompt.toPlainText(), '独立的单条提示词')

    def test_close_commits_current_inline_batch_edit(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        dialog.inputs.setCurrentIndex(1)
        item = QtWidgets.QTableWidgetItem('旧文案')
        dialog.append_prompt_row()
        dialog.prompt_table.setItem(0, 0, item)
        dialog.show()
        self.app.processEvents()
        dialog.prompt_table.setCurrentItem(item)
        dialog.prompt_table.editItem(item)
        self.app.processEvents()
        editor = self.app.focusWidget()
        self.assertIsInstance(editor, QtWidgets.QLineEdit)
        editor.setText('正在编辑，还没按回车')
        dialog.close()
        self.assertEqual(Store(self.root / 'private').draft()['batch_rows'][0]['prompt'],
                         '正在编辑，还没按回车')

    def test_missing_key_does_not_offer_confirmation_and_preserves_batch_draft(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        dialog.inputs.setCurrentIndex(1)
        dialog.output.setText(str(self.root))
        dialog.append_prompt_row()
        dialog.prompt_table.setItem(0, 0, QtWidgets.QTableWidgetItem('缺少 Key，保留输入'))
        with patch.dict(os.environ, {'OPENAI_API_KEY': ''}), patch.object(QtWidgets.QMessageBox, 'question') as question:
            dialog.generate_clicked()
        question.assert_not_called()
        self.context.submit_background_task.assert_not_called()
        store = Store(self.root / 'private')
        self.assertEqual(store.all(), [])
        self.assertEqual(store.draft()['batch_rows'][0]['prompt'], '缺少 Key，保留输入')
        self.assertIn('未提交', dialog.status.text())

    def test_confirmed_batch_queues_while_busy_and_starts_after_current_worker(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        self.plugin.dialog = dialog
        handle = object()
        self.plugin.handle = handle
        dialog.refresh([], '', True)
        self.assertTrue(dialog.generate.isEnabled())
        dialog.inputs.setCurrentIndex(1)
        dialog.output.setText(str(self.root))
        dialog.append_prompt_row()
        dialog.prompt_table.setItem(0, 0, QtWidgets.QTableWidgetItem('下一批'))
        with (patch.object(self.plugin, 'submission_credential', return_value='synthetic'),
              patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.Yes)):
            dialog.generate_clicked()
        self.context.submit_background_task.assert_not_called()
        self.assertIn('自动提交', dialog.status.text())
        store = Store(self.root / 'private')
        job = store.all()[0]
        self.assertEqual(job['spec']['prompt'], '下一批')
        self.assertEqual(store.draft()['batch_rows'], [])
        self.plugin.completed({'jobs': []})  # A snapshot collected before the new job was saved.
        self.assertEqual(self.plugin.jobs[0]['id'], job['id'])
        from qt_compat import QtCore
        with patch.object(QtCore.QTimer, 'singleShot', side_effect=lambda _ms, callback: callback()), \
             patch.object(self.plugin, 'launch', return_value=True) as launch:
            self.plugin.finished(handle)
        launch.assert_called_once_with('create_many', ids=[job['id']])
        self.assertEqual(self.plugin.queued_ids, [])

    def test_prompt_table_submits_independent_reference_choices(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        self.plugin.dialog = dialog
        dialog.inputs.setCurrentIndex(1)
        dialog.output.setText(str(self.root))

        images = []
        for color in ('red', 'green', 'blue'):
            path = self.root / (color + '.png')
            Image.new('RGB', (32, 48), color).save(path)
            images.append(str(path))
        dialog.add_reference(images[0])
        for row, prompt in enumerate(('共用参考图', '专属参考图', '纯文字')):
            dialog.append_prompt_row()
            dialog.prompt_table.setItem(row, 0, QtWidgets.QTableWidgetItem(prompt))

        actions = [Mock() for _ in range(4)]
        menu = Mock()
        menu.addAction.side_effect = actions
        menu.exec.return_value = actions[0]
        button = dialog.prompt_table.cellWidget(1, 2)
        with patch.object(QtWidgets, 'QMenu', return_value=menu), \
             patch.object(QtWidgets.QFileDialog, 'getOpenFileNames', return_value=(images[1:], '')):
            button.click()
        self.assertIn('本行 2 张', button.text())
        menu.addAction.side_effect = actions
        menu.exec.return_value = actions[3]
        with patch.object(QtWidgets, 'QMenu', return_value=menu):
            dialog.prompt_table.cellWidget(2, 2).click()
        self.assertEqual(dialog.row_references(2), [])

        item = dialog.prompt_table.item(1, 2)
        dialog.set_row_references(item, button, [str(self.root / 'missing.png')])
        with self.assertRaisesRegex(ValueError, '第 2 行.*missing.png'):
            dialog.batch_specs()
        dialog.set_row_references(item, button, images[1:])

        self.context.submit_background_task.side_effect = RuntimeError('queue stopped')
        with patch('app_plugins.builtin.image_remix.plugin.credential_identity', return_value='identity'), \
             patch.object(QtWidgets.QMessageBox, 'question', return_value=QtWidgets.QMessageBox.StandardButton.Yes) as question:
            dialog.generate_clicked()
        self.assertIn('2/3 条任务使用参考图', question.call_args.args[2])
        store = Store(self.root / 'private')
        jobs = {job['spec']['prompt']: job for job in store.all()}
        for prompt, references in zip(('共用参考图', '专属参考图', '纯文字'), (images[:1], images[1:], [])):
            self.assertEqual(jobs[prompt]['spec']['references'], references)
            store.prepare_snapshot(jobs[prompt])
            self.assertEqual(len(jobs[prompt]['references']), len(references))
        self.assertEqual(dialog.prompt_table.rowCount(), 0)
        self.assertEqual(dialog.spec()['references'], images[:1])

    def test_bulk_reference_modes_only_change_selected_prompt_rows(self):
        from qt_compat import QtCore, QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        table = dialog.prompt_table
        dialog.inputs.setCurrentIndex(1)
        dialog.output.setText(str(self.root))
        table.clearSelection()
        self.assertFalse(dialog.bulk_reference_button.isEnabled())
        shared, private = [str(self.root / f'{name}.png') for name in ('shared', 'private')]
        for path in (shared, private):
            Image.new('RGB', (8, 8), 'blue').save(path)
        dialog.add_reference(shared)
        for row, prompt in enumerate(('第一条', '未选中', '第三条')):
            dialog.append_prompt_row()
            table.setItem(row, 0, QtWidgets.QTableWidgetItem(prompt))
        dialog.append_prompt_row()
        for row in (1, 2):
            dialog.set_row_references(table.item(row, 2), table.cellWidget(row, 2), [private])
        for row, column in ((0, 0), (2, 1), (2, 2), (3, 0)):
            table.selectionModel().select(table.model().index(row, column),
                                          QtCore.QItemSelectionModel.SelectionFlag.Select)
        self.assertTrue(dialog.bulk_reference_button.isEnabled())
        self.assertEqual(dialog.selected_prompt_rows(), [0, 2])
        dialog.bulk_reference_actions['none'].trigger()
        self.assertEqual([dialog.row_references(row) for row in range(4)], [[], [private], [], None])
        self.assertIn('已设置 2 行', dialog.status.text())
        self.assertEqual([spec['references'] for spec in dialog.batch_specs()], [[], [private], []])
        dialog.bulk_reference_actions['shared'].trigger()
        self.assertEqual([spec['references'] for spec in dialog.batch_specs()], [[shared], [private], [shared]])
        self.assertEqual(dialog.spec()['references'], [shared])
        self.assertEqual(dialog.prompt_row(0), ('第一条', ''))
        self.context.submit_background_task.assert_not_called()

    def test_bulk_choose_same_images_once_and_keep_state_on_cancel_or_over_limit(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        table = dialog.prompt_table
        for row in (0, 1):
            dialog.append_prompt_row()
            table.setItem(row, 0, QtWidgets.QTableWidgetItem(f'提示词 {row}'))
        dialog.append_prompt_row()  # An explicitly created, unfilled row must stay unchanged.
        table.selectAll()
        dialog.bulk_reference_actions['shared'].trigger()
        self.assertIn('未添加共用图', dialog.status.text())
        paths = [str(self.root / f'{row}.png') for row in range(5)]
        with patch.object(QtWidgets.QFileDialog, 'getOpenFileNames', return_value=(paths[:2], '')) as picker:
            dialog.bulk_reference_actions['choose'].trigger()
            picker.assert_called_once()
        self.assertEqual([dialog.row_references(row) for row in range(3)], [paths[:2], paths[:2], None])
        for rejected in ([], paths):
            with patch.object(QtWidgets.QFileDialog, 'getOpenFileNames', return_value=(rejected, '')):
                dialog.bulk_reference_actions['choose'].trigger()
            self.assertEqual([dialog.row_references(row) for row in range(3)], [paths[:2], paths[:2], None])
        self.context.submit_background_task.assert_not_called()

    def test_portrait_preview_fits_without_displacing_batch_table_on_resize(self):
        from qt_compat import QtCore
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        dialog.inputs.setCurrentIndex(1)
        dialog.append_prompt_row()
        path = self.root / ('a' * 64 + '.png')
        portrait = Image.new('RGB', (900, 1600), 'red')
        portrait.paste('blue', (0, 800, 900, 1600))
        portrait.save(path)
        dialog.add_reference(str(path))
        dialog.show()
        self.app.processEvents()
        preview_size = dialog.image.size()
        initial_height = dialog.prompt_table.height()
        dialog.preview(path)
        self.app.processEvents()
        self.assertEqual(dialog.image.size(), preview_size)

        for width, height in ((1440, 1000), (1130, 800)):
            dialog.resize(width, height)
            self.app.processEvents()
            self.assertEqual((dialog.width(), dialog.height()), (width, height))
            page = dialog.inputs.currentWidget()
            self.assertLess(dialog.prompt_table.mapTo(page, QtCore.QPoint()).y(), 85)
            if height == 1000:
                self.assertGreater(dialog.prompt_table.height(), initial_height + 50)
            contents = dialog.image.contentsRect()
            pixmap = dialog.image.grab()
            pixels = pixmap.toImage()
            fit_height = min(contents.height(), contents.width() * 1600 // 900)
            x = round(contents.center().x() * pixmap.devicePixelRatio())
            y_top = round((contents.center().y() - fit_height // 2 + 3) * pixmap.devicePixelRatio())
            y_bottom = round((contents.center().y() + fit_height // 2 - 3) * pixmap.devicePixelRatio())
            self.assertEqual(pixels.pixelColor(x, y_top).name(), '#ff0000')
            self.assertEqual(pixels.pixelColor(x, y_bottom).name(), '#0000ff')
        dialog.close()

    def test_deleting_last_batch_row_hides_grid_and_keeps_draft_empty_after_reopen(self):
        from qt_compat import QtWidgets
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        dialog.inputs.setCurrentIndex(1)
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.prompt_table.rowCount(), 0)
        self.assertFalse(dialog.prompt_table.isVisible())
        dialog.add_prompt_row()
        self.assertTrue(dialog.prompt_table.isVisible())
        dialog.prompt_table.setItem(0, 0, QtWidgets.QTableWidgetItem('即将删除'))
        dialog.prompt_table.selectAll()
        dialog.remove_prompt_rows()
        self.app.processEvents()
        self.assertEqual(dialog.prompt_table.rowCount(), 0)
        self.assertEqual(dialog.prompt_table.verticalHeader().count(), 0)
        self.assertFalse(dialog.prompt_table.isVisible())
        self.assertTrue(dialog.batch_area.empty.isVisible())
        dialog.close()
        reopened = RemixDialog(self.plugin, self.parent)
        self.assertEqual(reopened.prompt_table.rowCount(), 0)
        self.assertEqual(Store(self.root / 'private').draft()['batch_rows'], [])
        self.context.submit_background_task.assert_not_called()

    def test_restoring_batch_draft_keeps_native_header_in_sync_without_queueing_save(self):
        from qt_compat import QtTest
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent)
        dialog.inputs.setCurrentIndex(1)
        dialog.draft_timer.stop()
        rows = [{'prompt': '这行有数量', 'quantity': '2', 'references': []}]
        dialog.restore_batch_rows(rows)
        table = dialog.prompt_table
        self.assertEqual(table.rowCount(), 1)
        self.assertEqual(table.verticalHeader().count(), 1)
        self.assertEqual(dialog.batch_draft_rows(), rows)
        self.assertFalse(dialog.draft_timer.isActive())
        removed = QtTest.QSignalSpy(table.model().rowsRemoved)
        dialog.restore_batch_rows([])
        self.assertEqual(removed.count(), 1)
        self.assertEqual(table.rowCount(), 0)
        self.assertEqual(table.verticalHeader().count(), 0)
        self.assertIs(dialog.batch_area.currentWidget(), dialog.batch_area.empty)
        self.assertFalse(dialog.draft_timer.isActive())

    def test_history_hides_grid_after_last_record_is_removed(self):
        from app_plugins.builtin.image_remix.ui import RemixDialog
        job = Store(self.root / 'private').create(spec(self.root), 'identity')
        dialog = RemixDialog(self.plugin, self.parent)
        dialog.show()
        self.app.processEvents()
        self.assertFalse(dialog.history.isVisible())
        dialog.refresh([job], '', False)
        self.assertTrue(dialog.history.isVisible())
        self.assertEqual(dialog.history.rowCount(), 1)
        dialog.refresh([], '', False)
        self.assertEqual(dialog.history.rowCount(), 0)
        self.assertFalse(dialog.history.isVisible())
        self.assertTrue(dialog.history_area.empty.isVisible())
        self.assertIsNone(dialog.selected_job())
        self.context.submit_background_task.assert_not_called()

    def test_settings_only_link_to_host_openai_manager(self):
        from app_plugins.builtin.image_remix.settings import RemixSettingsPage
        context = SimpleNamespace(open_ai_service_keys=Mock())
        page = RemixSettingsPage(context, self.parent)
        page.manage_button.click()
        context.open_ai_service_keys.assert_called_once_with('openai', parent=page.widget)
        self.assertFalse(hasattr(page, 'update_config'))

    def test_remix_reads_credential_from_host(self):
        self.context.request_ai_provider_config = Mock(return_value={KEYS_CONFIG_KEY: {'openai': 'dpapi:old'}})
        with patch('app_plugins.builtin.image_remix.plugin.credential_identity', return_value='synthetic-id') as identify:
            self.assertEqual(self.plugin.submission_credential(), 'synthetic-id')
        self.context.request_ai_provider_config.assert_called_once_with('openai')
        identify.assert_called_once_with({KEYS_CONFIG_KEY: {'openai': 'dpapi:old'}})

    def test_new_package_uses_managed_file_io(self):
        from model.PluginStorageBoundary import direct_io_calls
        package = Path(__import__('app_plugins.builtin.image_remix', fromlist=['']).__file__).parent
        failures = []
        for path in package.glob('*.py'):
            failures.extend((path.name, line, call) for line, call in direct_io_calls(path.read_text(encoding='utf-8')))
        self.assertFalse(failures)

    def test_optional_reference_and_innovation_controls_are_editable(self):
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent); self.plugin.dialog = dialog
        self.assertEqual(dialog.references.count(), 0)
        for value in (0, 30, 100):
            dialog.innovation.setValue(value); self.assertEqual(dialog.spec()['innovation'], value)
        self.assertTrue(dialog.prompt.isEnabled()); self.assertTrue(dialog.model.isEnabled())

    def test_history_never_labels_running_as_complete(self):
        from app_plugins.builtin.image_remix.ui import RemixDialog
        job = Store(self.root / 'private').create(spec(self.root), 'identity'); new_attempt(job)
        job['status'] = 'running'; job['attempts'][-1]['counts'] = {'completed': 1}
        dialog = RemixDialog(self.plugin, self.parent); self.plugin.dialog = dialog
        dialog.refresh([job], 'test', False)
        self.assertIn('已收取 0/3', dialog.history.item(0, 2).text())
        self.assertIn('云端完成 1', dialog.history.item(0, 2).text())
        self.assertNotIn('已完成', dialog.history.item(0, 2).text())

    def test_close_only_saves_draft_without_cancel(self):
        from app_plugins.builtin.image_remix.ui import RemixDialog
        dialog = RemixDialog(self.plugin, self.parent); self.plugin.dialog = dialog
        dialog.prompt.setPlainText('保留这个草稿'); self.plugin.handle = Mock()
        dialog.close()
        self.plugin.handle.requestInterruption.assert_not_called()
        self.assertEqual(Store(self.root / 'private').draft()['prompt'], '保留这个草稿')
        self.plugin.handle = None

    def test_settings_restore_locally_and_autosave_before_dialog_closes(self):
        from qt_compat import QtTest
        from app_plugins.builtin.image_remix.ui import RemixDialog
        store = Store(self.root / 'private')
        store.create(spec(self.root, mode='batch', count=9, innovation=67), 'identity')
        dialog = RemixDialog(self.plugin, self.parent)
        self.assertEqual(dialog.output.text(), str(self.root))
        self.assertEqual(dialog.mode.currentData(), 'batch')
        self.assertEqual(dialog.count.value(), 9)
        self.assertEqual(dialog.prompt.toPlainText(), '')

        directory = self.root / 'pictures'; directory.mkdir()
        dialog.inputs.setCurrentIndex(1)
        dialog.output.setText(str(directory))
        dialog.count.setValue(5)
        dialog.mode.setCurrentIndex(0)
        dialog.quality.setCurrentIndex(2)
        dialog.innovation.setValue(42)
        dialog.model.setCurrentText('gpt-image-custom')
        dialog.prompt_skill.setCurrentIndex(0)
        dialog.auto_safety_repair.setChecked(False)
        QtTest.QTest.qWait(450)
        self.assertEqual(store.draft()['output'], str(directory))
        reopened = RemixDialog(self.plugin, self.parent)
        for field in ('output', 'mode', 'count', 'quality', 'innovation', 'model', 'prompt_skill', 'auto_safety_repair'):
            self.assertEqual(reopened.spec()[field], dialog.spec()[field])

    def test_manual_check_includes_attention_jobs(self):
        with patch.object(self.plugin, 'launch') as launch:
            self.plugin.check(manual=True)
        launch.assert_called_once_with('check', manual=True)

    def test_stale_finished_callback_cannot_clear_new_handle(self):
        new = Mock(); self.plugin.handle = new
        self.plugin.finished(Mock()); self.assertIs(self.plugin.handle, new)
        self.plugin.finished(new); self.assertIsNone(self.plugin.handle)

    def test_terminal_handle_reclaimed_without_global_idle(self):
        handle = Mock(); handle.isSettled.return_value = True; self.plugin.handle = handle
        self.assertFalse(self.plugin.busy())

    def test_cloud_wait_does_not_prevent_exit(self):
        self.plugin.jobs = [{'status': 'running'}]
        self.assertEqual(self.plugin.can_close(), (True, ''))

    def test_real_host_handle_completes_and_can_close_without_stale_ownership(self):
        from model.BackgroundTasks import BackgroundTaskManager
        manager = BackgroundTaskManager(history_path=self.root / 'background.json')
        self.context.submit_background_task = lambda **kwargs: manager.submit(owner='image_remix', **kwargs)
        try:
            self.assertTrue(self.plugin.launch('snapshot'))
            deadline = time.monotonic() + 5
            while self.plugin.handle is not None and time.monotonic() < deadline:
                self.app.processEvents(); time.sleep(.003)
            self.assertIsNone(self.plugin.handle)
            self.assertEqual(self.plugin.can_close(), (True, ''))
            self.assertTrue(self.plugin.loaded)
        finally:
            manager.cancel_all()
            deadline = time.monotonic() + 5
            while manager.is_busy() and time.monotonic() < deadline:
                self.app.processEvents(); time.sleep(.003)
            manager.shutdown(); manager.deleteLater(); self.app.processEvents()

    def test_launch_rejects_raw_qthread_handle(self):
        from qt_compat import QtCore
        self.context.submit_background_task.return_value = QtCore.QThread()
        with self.assertRaises(TypeError): self.plugin.launch('snapshot')

    def test_active_short_worker_is_cancelled_cooperatively_on_exit(self):
        handle = Mock(); handle.isSettled.return_value = False; self.plugin.handle = handle
        self.assertFalse(self.plugin.can_close()[0]); handle.requestInterruption.assert_called_once()
        self.plugin.handle = None


if __name__ == '__main__': unittest.main()
