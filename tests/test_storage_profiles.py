from dataclasses import replace
import os
from pathlib import Path
import tempfile
import time
from unittest import TestCase
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from qt_compat import QtCore, QtTest, QtWidgets
from PYUI import protected_storage_pyui as ui
from PYUI.independent_storage_pyui import IndependentStorageDialog
from model.FirstRun import first_use_state
from model.PrivateDataCatalog import BOOTSTRAP, PROFILE_INDEX, catalog
from model.ProtectedStorage import (StorageUnavailable, active_volume_id, commit_bootstrap,
                                    initialize_fresh, read_bootstrap, read_marker)
from model.StorageProfiles import create_profile, existing_target, read_profiles
from model.VeraCryptVolumes import MountedVolume, VolumeError


class Volumes:
    def __init__(self, *values):
        self.values = list(values)

    def mounted(self):
        return list(self.values)

    def verify(self, root, *, identity=None, unique_id=None):
        for value in self.values:
            if (value.root == root and not value.readonly and (identity is None or identity == value.volume_id)
                    and (unique_id is None or unique_id == value.unique_id)):
                return value
        raise VolumeError('fixture: unavailable')


class StorageProfileTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.program = self.base / 'Program'
        self.program.mkdir()
        (self.program / 'config.example.json').write_text('{"run_upload": false}', encoding='utf-8')
        self.old, self.alternative = self.volume('old', '1'), self.volume('alternative', '2')
        self.provider = Volumes(self.old)
        self.original_root, marker = initialize_fresh(self.program, self.provider, self.old, {
            'task_path': 'old-task-path', 'credential_fixture': 'private-not-public'})
        commit_bootstrap(self.program, marker)
        self.legacy = read_bootstrap(self.program)
        self.before = (self.program / BOOTSTRAP).read_bytes()
        self.old_records = {p.name: p.read_bytes() for p in self.original_root.iterdir()}
        # An older plaintext remnant exists but must never be loaded as a seed.
        (self.program / 'config.json').write_bytes(b'{"legacy_remnant":true}')
        self.provider.values = [self.alternative]

    def volume(self, name, digit):
        directory = self.base / name
        directory.mkdir()
        return MountedVolume(str(directory), digit * 64, int(digit), 'test', 10**9)

    def profiles(self):
        return read_profiles(self.program, self.legacy)

    def target(self):
        return existing_target(self.alternative, self.profiles())

    def create(self, report=lambda *_: None):
        return create_profile(self.program, self.provider, self.target(), '备用工作', report, offline=True)

    def chooser(self):
        chooser = ui.StorageChooser(self.program, self.legacy, provider=self.provider)
        self.addCleanup(self.close_chooser, chooser)
        chooser.show()
        self.app.processEvents()
        return chooser

    def close_chooser(self, chooser):
        chooser.close()
        chooser.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def wait_for_worker(self, chooser):
        deadline = time.monotonic() + 5
        while chooser.worker is not None and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.005)
        self.assertIsNone(chooser.worker)

    def select_at_startup(self, name, *, rebind=False):
        observed = []
        real_exec = QtWidgets.QDialog.exec

        def drive(chooser):
            def choose():
                observed.extend(chooser.volumes.itemText(i) for i in range(chooser.volumes.count()))
                index = next((i for i, label in enumerate(observed) if label.startswith(name + ' · ')), -1)
                if index < 0:
                    chooser.reject()
                    return
                chooser.volumes.setCurrentIndex(index)
                chooser.use_button.click()
                if chooser.selection is None:
                    chooser.reject()
            QtCore.QTimer.singleShot(0, choose)
            return real_exec(chooser)

        with (patch.object(ui, 'VeraCryptVolumes', return_value=self.provider),
              patch.object(ui.StorageChooser, 'exec', new=drive),
              patch.object(QtWidgets.QMessageBox, 'question', return_value=(
                  QtWidgets.QMessageBox.StandardButton.Yes if rebind else QtWidgets.QMessageBox.StandardButton.No)),
              patch.object(QtWidgets.QMessageBox, 'warning'),
              patch('app_paths.bind_data_root'), patch('model.AppDataStorage.bind_application_storage'),
              patch('tempfile.tempdir', tempfile.tempdir), patch.dict(os.environ)):
            storage = ui.configure_startup(self.program, force=True, require_binding=True)
        self.assertIsNotNone(storage, observed)
        self.addCleanup(storage.close)
        return storage

    def test_button_creates_on_the_other_volume_and_original_can_be_reselected(self):
        (Path(self.alternative.root) / '其他文件.txt').write_bytes(b'unrelated')
        chooser = self.chooser()
        self.assertIn('未挂载', chooser.volumes.currentText())
        self.assertFalse(chooser.use_button.isEnabled())
        self.assertTrue(chooser.new_profile_button.isVisible())
        seen = []

        def confirm():
            form = self.app.activeModalWidget()
            if not isinstance(form, IndependentStorageDialog):
                return
            seen.append(form.targets.currentText())
            form.name.setText('备用工作')
            form.offline.setChecked(True)
            form.confirm_button.click()

        with patch.object(QtWidgets.QMessageBox, 'warning') as warn:
            QtCore.QTimer.singleShot(0, confirm)
            QtTest.QTest.mouseClick(chooser.new_profile_button, QtCore.Qt.MouseButton.LeftButton)
            self.wait_for_worker(chooser)
        self.assertEqual(len(seen), 1)
        self.assertIn('可新建', seen[0])
        warn.assert_not_called()
        backup_root = Path(self.alternative.root) / 'AssistantToolData'
        self.assertEqual(chooser.selection[2], backup_root)
        self.assertEqual(chooser.selection_profile.name, '备用工作')
        self.assertEqual((self.program / BOOTSTRAP).read_bytes(), self.before)
        self.assertEqual({p.name: p.read_bytes() for p in self.original_root.iterdir()}, self.old_records)
        new_storage = self.select_at_startup('备用工作')
        old_storage_id = self.legacy['storage_id']
        self.assertNotEqual(read_marker(backup_root)['storage_id'], old_storage_id)
        new_config = new_storage.file_at(backup_root / 'config.json').read_json()
        self.assertEqual(new_config['task_path'], '')
        self.assertTrue(new_config['offline_mode'])
        self.assertEqual(new_config['smart_video_editor']['whisper_model_size'], 'large-v3')
        self.assertNotIn('credential_fixture', new_config)
        self.assertNotIn('legacy_remnant', new_config)
        self.assertEqual(new_storage.resolve(self.program / PROFILE_INDEX), self.program / PROFILE_INDEX)
        new_storage.for_plugin('example').file('state.json').write_json({'profile': 'new'})
        from model.ExternalResources import ExternalResources
        shared = self.base / '素材与模型'
        model = ExternalResources(shared, private=new_storage).for_plugin('example').file('weights.txt')
        model.write_text('same public model')
        new_storage.close()

        # The original disk comes back on a different mount point of the same identity.
        moved = self.base / 'remounted'
        Path(self.old.root).rename(moved)
        self.provider.values = [self.alternative, replace(self.old, root=str(moved), unique_id=8)]
        old_storage = self.select_at_startup('原有配置')
        self.assertEqual(old_storage.root, moved / 'AssistantToolData')
        self.assertFalse(old_storage.for_plugin('example').file('state.json').exists())
        self.assertEqual(ExternalResources(shared, private=old_storage).for_plugin('example')
                         .file('weights.txt').read_text(), 'same public model')
        self.assertEqual((Path(self.alternative.root) / '其他文件.txt').read_bytes(), b'unrelated')
        self.assertEqual(old_storage.file_at(old_storage.root / 'config.json').read_json()['task_path'], 'old-task-path')
        self.assertEqual((self.program / BOOTSTRAP).read_bytes(), self.before)
        self.assertEqual(len(self.profiles()), 2)
        metadata = (self.program / PROFILE_INDEX).read_text(encoding='utf-8')
        self.assertNotIn('old-task-path', metadata)
        self.assertNotIn('private-not-public', metadata)
        self.assertNotIn('AssistantToolData', metadata)
        self.assertFalse({BOOTSTRAP, PROFILE_INDEX} & {entry.relative for entry in catalog(self.program)})

    def test_never_writes_a_registered_readonly_or_nonempty_target(self):
        initial = self.target()
        self.provider.values += [replace(self.old, root=str(self.base / 'different-letter'))]
        self.assertIsNone(existing_target(self.provider.values[-1], self.profiles()))
        self.provider.values[0] = replace(self.alternative, readonly=True)
        self.assertIsNone(existing_target(self.provider.values[0], self.profiles()))
        with self.assertRaises(VolumeError):
            create_profile(self.program, self.provider, initial, '备用工作')
        self.provider.values = [self.alternative]
        occupied = Path(self.alternative.root) / 'AssistantToolData'
        occupied.mkdir()
        keep = occupied / 'existing.txt'
        keep.write_bytes(b'keep')
        with self.assertRaisesRegex(StorageUnavailable, '不是空白'):
            create_profile(self.program, self.provider, initial, '备用工作')
        self.assertEqual(keep.read_bytes(), b'keep')
        self.assertFalse((self.program / PROFILE_INDEX).exists())

    def test_index_write_failure_leaves_recoverable_copy_and_retry_does_not_reinitialize(self):
        with patch('model.StorageProfiles.atomic_json', side_effect=PermissionError('fixture')):
            with self.assertRaisesRegex(StorageUnavailable, '卷内配置已保留'):
                self.create()
        recovery = self.target()
        self.assertEqual(recovery.recovery_name, '备用工作')
        root = Path(self.alternative.root) / 'AssistantToolData'
        before = {p.name: p.read_bytes() for p in root.iterdir()}
        _, marker, _ = create_profile(self.program, self.provider, recovery, '备用工作')
        self.assertEqual({p.name: p.read_bytes() for p in root.iterdir()}, before)
        self.assertEqual(self.profiles()[1].storage_id, marker['storage_id'])
        self.assertEqual((self.program / BOOTSTRAP).read_bytes(), self.before)

    def test_corrupt_index_is_not_reset_and_does_not_block_original(self):
        bad = self.program / PROFILE_INDEX
        bad.write_bytes(b'not an index')
        self.provider.values.insert(0, self.old)
        chooser = self.chooser()
        self.assertFalse(chooser.new_profile_button.isEnabled())
        self.assertIn('索引损坏', chooser.status.text())
        with self.assertRaises(StorageUnavailable):
            create_profile(self.program, self.provider, existing_target(self.alternative, ()), '新')
        self.assertEqual(self.select_at_startup('原有配置').root, self.original_root)
        self.assertEqual(bad.read_bytes(), b'not an index')

    def test_independent_rebind_only_updates_its_index_entry(self):
        root, marker, old_entry = self.create()
        self.provider.values = [replace(self.alternative, volume_id='3' * 64, unique_id=10), self.old]
        current = self.select_at_startup('备用工作', rebind=True)
        self.assertEqual(current.root, root)
        entries = self.profiles()
        self.assertEqual(entries[0].binding, self.legacy)
        self.assertEqual(entries[1].storage_id, old_entry.storage_id)
        self.assertEqual(active_volume_id(entries[1].binding), '3' * 64)
        self.assertEqual(read_marker(root), marker)
        self.assertEqual((self.program / BOOTSTRAP).read_bytes(), self.before)

    def test_index_only_window_still_requires_a_verified_encrypted_profile(self):
        root, _, _ = self.create()
        (self.program / BOOTSTRAP).unlink()
        self.assertEqual(first_use_state(self.program), 'bound')
        self.assertEqual(self.select_at_startup('备用工作').root, root)

    def test_detached_worker_has_to_use_the_selected_profiles_volume_and_marker(self):
        from model import DriveSyncWorker as worker
        _, marker, profile = self.create()
        root = Path('V:/AssistantToolData')
        provider = Mock()
        self.assertEqual(worker.worker_command(root, profile.storage_id)[-3:],
                         ['--drive-sync-worker', str(root), profile.storage_id])
        with (patch.object(worker, 'APP_ROOT', self.program),
              patch('model.VeraCryptVolumes.VeraCryptVolumes', return_value=provider),
              patch('model.PrivateDataCatalog.no_reparse'),
              patch('model.ProtectedStorage.VolumeSession'),
              patch('model.ProtectedStorage.read_marker', return_value=marker) as read,
              patch.object(worker, 'ApplicationStorage') as storage):
            provider.verify.return_value = replace(self.alternative, root=root.anchor)
            self.assertIs(worker.open_storage(root, profile.storage_id), storage.return_value)
            provider.verify.assert_called_once_with(root.anchor, identity=self.alternative.volume_id)
            read.return_value = {**marker, **self.legacy}
            with self.assertRaisesRegex(StorageUnavailable, '不一致'):
                worker.open_storage(root, profile.storage_id)
            with self.assertRaisesRegex(StorageUnavailable, '未登记'):
                worker.open_storage(root, '9' * 32)

    def test_replacing_the_selected_drive_before_publish_keeps_original_and_does_not_register(self):
        def switch_at_commit(_message, percent):
            if percent == 90:
                self.provider.values = [replace(self.alternative, unique_id=99)]
        with self.assertRaises((VolumeError, StorageUnavailable)):
            self.create(switch_at_commit)
        self.assertFalse((Path(self.alternative.root) / 'AssistantToolData').exists())
        self.assertFalse((self.program / PROFILE_INDEX).exists())
        self.assertEqual((self.program / BOOTSTRAP).read_bytes(), self.before)

    def test_dismiss_new_profile_form_leaves_chooser_open_and_writes_nothing(self):
        chooser = self.chooser()
        with patch.object(IndependentStorageDialog, 'exec', return_value=QtWidgets.QDialog.DialogCode.Rejected):
            chooser.new_profile_button.click()
        self.assertTrue(chooser.isVisible())
        self.assertIsNone(chooser.worker)
        self.assertEqual(list(Path(self.alternative.root).iterdir()), [])
        self.assertFalse((self.program / PROFILE_INDEX).exists())
