import json
import os
from dataclasses import replace
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from qt_compat import QtCore, QtTest, QtWidgets
from PYUI import protected_storage_pyui as ui
from PYUI import startup_guide_pyui as onboarding
from model.ProtectedStorage import commit_bootstrap, initialize_fresh, read_bootstrap
from model.StorageProfiles import read_profiles
from model.VeraCryptVolumes import MountedVolume
from test_storage_profiles import Volumes


Buttons = QtWidgets.QWizard.WizardButton


class StartupGuideTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / 'program'
        self.root.mkdir()
        (self.root / 'config.example.json').write_text('{"run_upload":false}', encoding='utf-8')
        # The production migration also discovers a legacy user archive.
        # Never use that location with a simulated volume.
        archive = patch.dict(os.environ, {'CODEX_DESKTOP_SWITCHER_DATA_DIR': str(self.base / 'fixture-archive')})
        archive.start()
        self.addCleanup(archive.stop)
        self.volume = self.new_volume('first', '1')
        self.provider = Volumes(self.volume)

    def new_volume(self, name, digit):
        root = self.base / name
        root.mkdir()
        return MountedVolume(str(root), digit * 64, int(digit), 'test-only', 10**9)

    def own(self, widget):
        self.addCleanup(self.dispose, widget)
        widget.show()
        self.app.processEvents()
        return widget

    def dispose(self, widget):
        widget.close()
        if isinstance(widget, onboarding.StartupGuideDialog):
            self.wait_worker(widget)
        widget.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)

    def wizard(self):
        return self.own(onboarding.StartupGuideDialog(self.root, provider=self.provider))

    def click(self, wizard, button):
        QtTest.QTest.mouseClick(wizard.button(button), QtCore.Qt.MouseButton.LeftButton)
        self.app.processEvents()

    def wait_worker(self, guide):
        deadline = QtCore.QDeadlineTimer(5000)
        while guide._worker is not None and not deadline.hasExpired():
            QtTest.QTest.qWait(10)
        self.assertIsNone(guide._worker)

    def target(self, volume=None):
        return Path((volume or self.volume).root) / 'AssistantToolData'

    def bind_original(self):
        root, marker = initialize_fresh(self.root, self.provider, self.volume, {'existing_setting': 7})
        commit_bootstrap(self.root, marker)
        return root

    def goto_review(self, guide):
        self.click(guide, Buttons.NextButton)
        self.assertEqual(guide.currentId(), onboarding.VOLUME)
        self.click(guide, Buttons.NextButton)
        if guide.mode not in onboarding.NO_SETTINGS:
            self.assertEqual(guide.currentId(), onboarding.SETTINGS)
            self.click(guide, Buttons.NextButton)
        self.assertEqual(guide.currentId(), onboarding.FINISH)

    def test_real_fresh_startup_finishes_and_returns_bound_storage_directly(self):
        actual_exec = QtWidgets.QWizard.exec
        visited, problems = [], []

        def drive(guide):
            def steps():
                try:
                    visited.append(guide.currentId())
                    for _ in range(3):
                        self.click(guide, Buttons.NextButton)
                        visited.append(guide.currentId())
                    self.assertEqual(guide.fields.model.currentData(), 'large-v3')
                    self.assertFalse(self.target().exists())
                    self.click(guide, Buttons.FinishButton)
                except BaseException as error:
                    problems.append(error)
                    guide.reject()
            timer = QtCore.QTimer(guide)
            timer.setSingleShot(True)
            timer.timeout.connect(guide.reject)
            timer.start(6000)
            QtCore.QTimer.singleShot(0, steps)
            return actual_exec(guide)

        with (patch.object(onboarding, 'VeraCryptVolumes', return_value=self.provider),
              patch.object(onboarding.StartupGuideDialog, 'exec', new=drive),
              patch.object(ui.StorageChooser, 'exec', side_effect=AssertionError('不打开第二个选盘窗口')),
              patch('app_paths.bind_data_root'), patch('model.AppDataStorage.bind_application_storage'),
              patch('tempfile.tempdir', tempfile.tempdir), patch.dict(os.environ)):
            storage = ui.configure_startup(self.root, force=True)
        self.assertEqual(problems, [])
        self.assertEqual(visited, [onboarding.WELCOME, onboarding.VOLUME, onboarding.SETTINGS, onboarding.FINISH])
        self.assertIsNotNone(storage)
        self.addCleanup(storage.close)
        self.assertEqual(storage.root, self.target())
        self.assertEqual(read_bootstrap(self.root)['volume_id'], self.volume.volume_id)
        config = json.loads((self.target() / 'config.json').read_text(encoding='utf-8'))
        self.assertEqual(config['smart_video_editor']['whisper_model_size'], 'large-v3')
        self.assertIs(config['run_upload'], False)
        self.assertFalse((self.root / 'config.json').exists())

    def test_no_mount_blocks_next_and_a_new_writable_mount_is_detected(self):
        self.provider.values = [replace(self.volume, readonly=True)]
        guide = self.wizard()
        self.click(guide, Buttons.NextButton)
        self.assertEqual(guide.currentId(), onboarding.VOLUME)
        self.assertFalse(guide.button(Buttons.NextButton).isEnabled())
        self.assertFalse(self.target().exists())
        with patch.object(onboarding, '_launch_veracrypt', return_value=True) as launch:
            guide.open_vc_button.click()
        launch.assert_called_once_with()
        self.provider.values = [self.volume]
        guide._poll.setInterval(10)
        QtTest.QTest.qWait(80)
        self.assertTrue(guide.button(Buttons.NextButton).isEnabled())
        self.assertEqual(guide.volumes.currentData().volume, self.volume)

    def test_back_retains_fields_and_cancel_writes_nothing(self):
        guide = self.wizard()
        self.click(guide, Buttons.NextButton)
        self.click(guide, Buttons.NextButton)
        self.assertEqual(guide.currentId(), onboarding.SETTINGS)
        guide.fields.task_path.setText(str(self.base))
        guide.fields.model.setCurrentIndex(guide.fields.model.findData('small'))
        self.click(guide, Buttons.NextButton)
        self.assertIn('small', guide.summary.text())
        self.click(guide, Buttons.BackButton)
        self.assertEqual(guide.fields.task_path.text(), str(self.base))
        self.assertEqual(guide.fields.model.currentData(), 'small')
        self.click(guide, Buttons.CancelButton)
        self.assertFalse(self.target().exists())
        self.assertIsNone(read_bootstrap(self.root))

    def test_forced_offline_and_invalid_task_directory(self):
        with patch('model.OfflineMode.is_offline', return_value=True):
            guide = self.wizard()
        self.click(guide, Buttons.NextButton)
        self.click(guide, Buttons.NextButton)
        self.assertTrue(guide.fields.offline.isChecked())
        self.assertFalse(guide.fields.offline.isEnabled())
        guide.fields.task_path.setText(str(self.base / 'missing'))
        self.click(guide, Buttons.NextButton)
        self.assertEqual(guide.currentId(), onboarding.SETTINGS)
        self.assertIn('不存在', guide.settings_error.text())

    def test_original_untouched_when_guide_is_cancelled_from_chooser(self):
        self.bind_original()
        expected = read_bootstrap(self.root)
        chooser = self.own(ui.StorageChooser(self.root, expected, self.provider))
        selected = chooser.volumes.currentData()
        with patch.object(onboarding.StartupGuideDialog, 'exec', return_value=QtWidgets.QDialog.DialogCode.Rejected):
            chooser.guide_button.click()
        self.assertTrue(chooser.isVisible())
        self.assertIs(chooser.volumes.currentData(), selected)
        self.assertIsNone(chooser.selection)
        self.assertEqual(read_bootstrap(self.root), expected)

    def test_bound_chooser_guide_opens_existing_without_returning_to_choose_again(self):
        original = self.bind_original()
        old_config = (original / 'config.json').read_bytes()
        chooser = self.own(ui.StorageChooser(self.root, read_bootstrap(self.root), self.provider))
        problems = []

        def use_existing():
            wizard = self.app.activeModalWidget()
            try:
                self.assertIsInstance(wizard, onboarding.StartupGuideDialog)
                self.assertNotIn('new', wizard.mode_buttons)
                self.goto_review(wizard)
                self.click(wizard, Buttons.FinishButton)
            except BaseException as error:
                problems.append(error)
            finally:
                if wizard.isVisible():
                    wizard.reject()

        QtCore.QTimer.singleShot(0, use_existing)
        with patch.object(onboarding, 'initial_settings', side_effect=AssertionError('不能用默认值重置')):
            chooser.guide_button.click()
        self.assertEqual(problems, [])
        self.assertEqual(chooser.result(), QtWidgets.QDialog.DialogCode.Accepted)
        self.assertEqual(chooser.selection[2], original)
        self.assertEqual((original / 'config.json').read_bytes(), old_config)

    def test_independent_wizard_works_when_original_not_mounted(self):
        original = self.bind_original()
        before = (self.root / 'storage_bootstrap.json').read_bytes()
        original_config = (original / 'config.json').read_bytes()
        other = self.new_volume('second', '2')
        self.provider.values = [other]
        guide = self.wizard()
        guide.mode_buttons['independent'].setChecked(True)
        self.click(guide, Buttons.NextButton)
        self.click(guide, Buttons.NextButton)
        guide.name.setText('备用')
        guide.fields.model.setCurrentIndex(guide.fields.model.findData('medium'))
        self.click(guide, Buttons.NextButton)
        self.assertFalse(self.target(other).exists())
        self.click(guide, Buttons.FinishButton)
        self.wait_worker(guide)
        self.assertEqual(guide.result(), QtWidgets.QDialog.DialogCode.Accepted, guide.status.text())
        self.assertEqual(guide.selection[2], self.target(other))
        self.assertEqual(guide.selection_profile.name, '备用')
        config = json.loads((self.target(other) / 'config.json').read_text(encoding='utf-8'))
        self.assertEqual(config['smart_video_editor']['whisper_model_size'], 'medium')
        self.assertNotIn('existing_setting', config)
        self.assertEqual(len(read_profiles(self.root, read_bootstrap(self.root))), 2)
        self.assertEqual((self.root / 'storage_bootstrap.json').read_bytes(), before)
        self.assertEqual((original / 'config.json').read_bytes(), original_config)

    def test_backup_restore_validates_before_writing_and_preserves_backup(self):
        (self.root / 'GoogleSheetsToken.json').write_text('old record')
        guide = self.wizard()
        self.assertEqual(guide.state, 'recovery')
        self.assertNotIn('new', guide.mode_buttons)
        guide.mode_buttons['restore'].setChecked(True)
        self.click(guide, Buttons.NextButton)
        self.click(guide, Buttons.NextButton)
        self.click(guide, Buttons.NextButton)
        self.assertIn('请先选择配置备份', guide.settings_error.text())
        backup = self.base / 'backup.json'
        backup.write_bytes(b'{"remember":true}')
        guide.backup.setText(str(backup))
        self.click(guide, Buttons.NextButton)
        self.assertEqual(guide.currentId(), onboarding.FINISH)
        self.assertFalse(self.target().exists())
        self.click(guide, Buttons.FinishButton)
        self.wait_worker(guide)
        self.assertEqual(guide.result(), QtWidgets.QDialog.DialogCode.Accepted, guide.status.text())
        self.assertEqual(json.loads((self.target() / 'config.json').read_text()), {'remember': True})
        self.assertEqual(backup.read_bytes(), b'{"remember":true}')
        self.assertEqual((self.root / 'GoogleSheetsToken.json').read_text(), 'old record')

    def test_copy_old_data_requires_confirmation_and_preserves_source(self):
        old = self.root / 'config.json'
        old.write_bytes(b'{"existing_setting":7}')
        guide = self.wizard()
        guide.mode_buttons['migrate'].setChecked(True)
        self.goto_review(guide)
        self.assertFalse(guide.button(Buttons.FinishButton).isEnabled())
        self.assertFalse(self.target().exists())
        guide.closed_confirm.setChecked(True)
        self.click(guide, Buttons.FinishButton)
        self.wait_worker(guide)
        self.assertEqual(guide.result(), QtWidgets.QDialog.DialogCode.Accepted, guide.status.text())
        self.assertEqual((self.target() / 'config.json').read_bytes(), old.read_bytes())
        self.assertEqual(old.read_bytes(), b'{"existing_setting":7}')

    def test_replaced_volume_after_review_keeps_wizard_open_without_writing(self):
        guide = self.wizard()
        self.goto_review(guide)
        self.provider.values = [replace(self.volume, unique_id=22)]
        self.click(guide, Buttons.FinishButton)
        self.wait_worker(guide)
        self.assertTrue(guide.isVisible())
        self.assertIn('未能完成', guide.status.text())
        self.assertTrue(guide.button(Buttons.BackButton).isEnabled())
        self.assertFalse(self.target().exists())

    def test_new_plaintext_data_appearing_before_finish_is_not_overwritten(self):
        guide = self.wizard()
        self.goto_review(guide)
        (self.root / 'config.json').write_bytes(b'{"other_process":true}')
        self.click(guide, Buttons.FinishButton)
        self.assertTrue(guide.isVisible())
        self.assertIn('启动配置已变化', guide.status.text())
        self.assertFalse(self.target().exists())
        self.assertEqual((self.root / 'config.json').read_bytes(), b'{"other_process":true}')

    def test_busy_migration_keeps_guide_disabled(self):
        self.bind_original()
        chooser = self.own(ui.StorageChooser(self.root, read_bootstrap(self.root), self.provider))
        chooser.worker = object()
        try:
            chooser.selected_changed()
            self.assertFalse(chooser.guide_button.isEnabled())
            with patch.object(onboarding.StartupGuideDialog, 'exec') as wizard:
                chooser.open_guide()
            wizard.assert_not_called()
        finally:
            chooser.worker = None
            chooser.selected_changed()
        self.assertTrue(chooser.guide_button.isEnabled())

    def test_optional_setup_screenshot(self):
        target = os.environ.get('LZX_STARTUP_GUIDE_SCREENSHOT')
        if target:
            guide = self.wizard()
            self.assertTrue(guide.grab().save(target))
