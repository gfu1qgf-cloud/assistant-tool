import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from qt_compat import QtWidgets
from model.BackgroundTasks import BackgroundTaskCanceled
from model.TaskReferenceDownloader import TaskReferenceDownloadThread, TaskReferenceJob
from model.TransferConcurrency import FILE_TRANSFER_CONFIG_KEY, transfer_limits


class TransferSettingsTests(unittest.TestCase):
    def test_defaults_validation_and_settings_page_round_trip(self):
        from PYUI.background_task_settings_pyui import BackgroundTaskSettingsPage
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        page = BackgroundTaskSettingsPage()
        self.assertEqual(page.transfer_settings(), {
            'upload': 3, 'download': 3, 'inventory': 3, 'references': 3, 'agent': 3,
        })
        page.set_transfer_settings({FILE_TRANSFER_CONFIG_KEY: {'upload': 5, 'download': 90}})
        self.assertEqual(page.transfer_settings(), {
            'upload': 5, 'download': 6, 'inventory': 6, 'references': 6, 'agent': 6,
        })
        page.transfer_controls['download'].setValue(2)
        limits = transfer_limits({FILE_TRANSFER_CONFIG_KEY: page.transfer_settings()})
        self.assertEqual(limits['agent'], 2)
        self.assertEqual(limits['inventory'], 2)
        self.assertEqual(limits['references'], 2)
        self.assertEqual(limits['upload'], 5)
        page.deleteLater()
        app.processEvents()

    def test_inventory_job_passes_the_limit_to_both_paths(self):
        from model import InventoryBackground as jobs
        context = SimpleNamespace(report=Mock(), is_canceled=lambda: False)
        payload = {'state_path': 'unused', 'material_root': 'unused', 'download_workers': 2, 'settings': {}}
        with patch.object(jobs, 'InventoryStore') as store, \
                patch.object(jobs, 'material_operation', return_value={}):
            jobs.run_material_job(payload, context)
        self.assertEqual(store.call_args.kwargs['download_workers'], 2)
        with patch.object(jobs, 'sync_material_drive_folder', return_value={}) as sync:
            jobs.run_material_sync_job(payload, context)
        self.assertEqual(sync.call_args.kwargs['workers'], 2)

    def test_inventory_link_batch_obeys_two_lanes_without_multiplying_nested_workers(self):
        from model.InventoryManager import InventoryStore

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / 'stage'
            stage.mkdir()
            store = InventoryStore(root / 'state.json', root / 'library', download_workers=2)
            gate = threading.Barrier(2, timeout=4)
            lock, active = threading.Lock(), []
            peak = 0

            def fetch(url, output, *, workers, **_):
                nonlocal peak
                self.assertEqual(workers, 1)
                with lock:
                    active.append(url)
                    peak = max(peak, len(active))
                try:
                    gate.wait()
                    (output / (url + '.mp4')).write_bytes(b'fixture')
                finally:
                    with lock:
                        active.remove(url)

            sources = [{'type': 'google_drive', 'value': f'link-{i}', 'label': f'link-{i}'} for i in range(4)]
            with patch('model.InventoryManager.download_google_drive_source', side_effect=fetch):
                store._copy_material_sources(sources, stage, download_checkpoint=root / 'cache')
            self.assertEqual(peak, 2)
            self.assertEqual(len(list(stage.glob('*.mp4'))), 4)


class ReferenceTransferTests(unittest.TestCase):
    def test_configured_lanes_overlap_but_never_share_a_target_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / 'config.json'
            config.write_text(json.dumps({FILE_TRANSFER_CONFIG_KEY: {'references': 2}}))
            jobs = [
                TaskReferenceJob(folder, f'https://drive.google.com/file/d/{name}/view', root / folder)
                for folder, name in [('task-a', 'a1'), ('task-a', 'a2'), ('task-b', 'b1')]
            ]
            cache = root / 'index.json'
            gate = threading.Barrier(2, timeout=4)
            lock, active, counts = threading.Lock(), set(), []

            def transfer(link, target):
                with lock:
                    self.assertNotIn(target, active)
                    active.add(target)
                    counts.append(len(active))
                try:
                    if link.file_id in {'a1', 'b1'}:
                        gate.wait()
                    path = target / f'{link.file_id}.txt'
                    path.write_text(link.file_id)
                    return 'downloaded', path
                finally:
                    with lock:
                        active.remove(target)

            worker = TaskReferenceDownloadThread(jobs, cache_path=cache, config_path=config)
            with patch.object(worker, 'download_reference_file', side_effect=transfer):
                worker._run()
            self.assertEqual(max(counts), 2)
            self.assertEqual(worker._result['downloaded'], 3)
            self.assertEqual(len(json.loads(cache.read_text(encoding='utf-8'))['entries']), 3)

            again = TaskReferenceDownloadThread(jobs, cache_path=cache, workers=1)
            with patch.object(again, 'download_reference_file') as fetch:
                again._run()
            self.assertEqual(again._result['cached'], 3)
            fetch.assert_not_called()


class AgentTransferTests(unittest.TestCase):
    def test_parallel_partial_receipt_keeps_counts_and_does_not_archive_cloud_row(self):
        from app_plugins.builtin.ai_agent_assistant import delivery
        import test_agent_delivery as fixture
        import test_agent_partial_receipts as partial

        case = fixture.AgentReceiptTests()
        try:
            case.setUp()
            partial.PartialReceiptTests.prepare(case, 3, {3})
            case.row[fixture.COLS['status']] = 'AI已完成，需用户补段'
            gate = threading.Barrier(2, timeout=4)

            def fetch(*args):
                gate.wait()
                return case.download(*args)

            with patch.object(delivery, 'collect_files', return_value=case.items):
                result = delivery.run_receipts({'root': str(case.store.root.path), 'download_workers': 2},
                    case.run, sheets=case.api, fetch=fetch)
            self.assertEqual(result['downloaded'], 2)
            self.assertIn('2/3', result['task_badges']['items'][0]['text'])
            self.assertEqual(case.api.writes, [])
        finally:
            case.doCleanups()

    def test_sdk_connections_overlap_and_cancel_preserves_only_confirmed_bytes(self):
        from google.oauth2.credentials import Credentials
        from google_auth_httplib2 import AuthorizedHttp
        from app_plugins.builtin.ai_agent_assistant import delivery
        import test_agent_delivery as fixture
        import test_agent_partial_receipts as partial

        case = fixture.AgentReceiptTests()
        try:
            case.setUp()
            partial.PartialReceiptTests.prepare(case, 3, set())
            stop = threading.Event()
            gate = threading.Barrier(2, timeout=4)
            original = SimpleNamespace(_http=AuthorizedHttp(Credentials(token='fixture')))
            clients = []

            def check():
                if stop.is_set():
                    raise BackgroundTaskCanceled()
            case.run.check_canceled = check

            def fetch(job, item, destination, client, run):
                clients.append(client)
                gate.wait()
                if item['id'] == 'video_1':
                    value = case.download(job, item, destination, client, run)
                    stop.set()
                    return value
                if not stop.wait(4):
                    raise TimeoutError('expected simulated cancellation')
                check()

            with patch.object(delivery, 'collect_files', return_value=case.items), \
                    patch('model.GoogleAccounts._build_google_service', side_effect=lambda *_: Mock()):
                with self.assertRaises(BackgroundTaskCanceled):
                    delivery.run_receipts({'root': str(case.store.root.path), 'download_workers': 2},
                        case.run, sheets=case.api, drive=original, fetch=fetch)
            self.assertEqual(len(clients), 2)
            self.assertEqual(len({id(client) for client in clients}), 2)
            self.assertNotIn(original, clients)
            records = case.store.delivery_files(case.job['id'])
            self.assertEqual(records['video_1']['state'], 'downloaded')
            self.assertNotIn('video_2', records)
            self.assertNotIn('video_3', records)
            self.assertEqual(case.api.writes, [])
        finally:
            case.doCleanups()
