"""Actionable startup wizard; private stores remain unopened until approval."""
from dataclasses import dataclass
import os
from pathlib import Path

from qt_compat import QtCore, QtWidgets
from model.FirstRun import first_use_state, initial_settings, read_config_object
from model.PrivateDataCatalog import no_reparse
from model.ProtectedStorage import StorageUnavailable, read_bootstrap
from model.QtThreadLifecycle import connect_thread_finished
from model.StorageProfiles import existing_target, profile_name, volume_marker
from model.VeraCryptVolumes import VeraCryptVolumes, VolumeError
from .first_run_pyui import InitialSetupFields
from .protected_storage_pyui import (MigrationWorker, available_profile_index, mounted_profile_options,
                                     select_existing_storage)
from .wrapped_hint import WrappedHint


WELCOME, VOLUME, SETTINGS, FINISH = range(4)
MODES = {
    'new': ('快速开始', '第一次使用，在加密卷中建立默认配置。'),
    'open': ('使用已有配置', '打开原先的加密配置，账号、设置和记录保持原样。'),
    'independent': ('新建独立配置', '在另一块加密卷创建一套配置。即使原卷没带，也不用重置它。'),
    'restore': ('从配置备份恢复', '把 JSON 配置备份恢复到空白加密卷，不覆盖原数据。'),
    'migrate': ('迁移本机旧数据', '将旧配置、凭据和记录复制到加密卷，原文件保留。'),
}
NO_SETTINGS = {'open', 'migrate'}


@dataclass(frozen=True)
class _Choice:
    volume: object
    profile: object = None
    target: object = None
    rebind: bool = False


class _Step(QtWidgets.QWizardPage):
    def __init__(self, title, is_complete=None):
        super().__init__()
        self.setTitle(title)
        self.content = QtWidgets.QVBoxLayout(self)
        self.content.setSpacing(12)
        self._is_complete = is_complete

    def isComplete(self):
        return self._is_complete() if self._is_complete else True


def _hint(text, page):
    label = WrappedHint(text, page)
    label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    return label


def _launch_veracrypt():
    # Use only the standard installed GUI. Never pass a container or password,
    # and do not install a driver or try to mount the volume ourselves.
    roots = dict.fromkeys(os.environ.get(key) for key in ('ProgramW6432', 'ProgramFiles'))
    for root in roots:
        if not root or not Path(root).is_absolute():
            continue
        exe = Path(root) / 'VeraCrypt' / 'VeraCrypt.exe'
        if exe.is_file():
            started, _pid = QtCore.QProcess.startDetached(str(exe), [])
            return started
    return False


class StartupGuideDialog(QtWidgets.QWizard):
    """Select, configure, and verify the volume without returning to another form."""

    def __init__(self, program_root, *, expected=None, provider=None, initial_config=None, parent=None):
        super().__init__(parent)
        self.program_root = Path(program_root)
        self.expected = expected if expected is not None else read_bootstrap(self.program_root)
        self.provider = provider
        self.profiles, self.profiles_error = available_profile_index(self.program_root, self.expected)
        self.state = 'bound' if self.profiles or self.profiles_error else first_use_state(self.program_root)
        self.selection = self.selection_profile = self.approved_binding = None
        self._choice = self._seed = self._pending = None
        self._worker = None
        self._rows = ()
        self._volume_mode = None
        self._lost_choice = False
        self._poll = QtCore.QTimer(self)
        self._poll.setInterval(1800)
        self._poll.timeout.connect(self.refresh_volumes)

        self.setWindowTitle('辅助小工具 · 配置向导')
        self.setWizardStyle(QtWidgets.QWizard.WizardStyle.ModernStyle)
        self.setOption(QtWidgets.QWizard.WizardOption.NoBackButtonOnStartPage)
        self.setButtonText(QtWidgets.QWizard.WizardButton.BackButton, '上一步')
        self.setButtonText(QtWidgets.QWizard.WizardButton.NextButton, '下一步')
        self.setButtonText(QtWidgets.QWizard.WizardButton.CancelButton, '取消')
        self.setButtonText(QtWidgets.QWizard.WizardButton.FinishButton, '完成并进入')
        self.resize(650, 470)

        welcome = _Step('欢迎使用辅助小工具')
        self.mode_buttons = {}
        self.mode_group = QtWidgets.QButtonGroup(self)
        welcome.content.addWidget(_hint('请选择要做的操作。配置和凭据只保存在 VeraCrypt 加密卷内。', welcome))
        allowed = {'open'}
        if self.state == 'fresh':
            allowed.add('new')
        if self.state in {'fresh', 'recovery'}:
            allowed.add('restore')
        if self.state == 'existing':
            allowed.add('migrate')
        if self.profiles and not self.profiles_error:
            allowed.add('independent')
        for mode, (title, detail) in MODES.items():
            if mode not in allowed:
                continue
            button = QtWidgets.QRadioButton(title, welcome)
            self.mode_group.addButton(button)
            self.mode_buttons[mode] = button
            welcome.content.addWidget(button)
            welcome.content.addWidget(_hint(detail, welcome))
            welcome.content.addSpacing(6)
        self.mode_buttons.get('new', self.mode_buttons['open']).setChecked(True)
        welcome.content.addStretch()
        self.setPage(WELCOME, welcome)

        volume = self.volume_page = _Step('选择加密卷', self._volume_complete)
        volume.content.addWidget(_hint(
            '如果还没挂载，点「打开 VeraCrypt」，在 VeraCrypt 里选卷、挂载并输入密码。'
            '挂载完成后，这里会自动显示可用的加密卷。', volume))
        self.volumes = QtWidgets.QComboBox(volume)
        self.volumes.setAccessibleName('已挂载的加密卷')
        self.volumes.setPlaceholderText('请选择加密卷')
        volume.content.addWidget(self.volumes)
        mount = QtWidgets.QHBoxLayout()
        self.open_vc_button = QtWidgets.QPushButton('打开 VeraCrypt', volume)
        self.refresh_button = QtWidgets.QPushButton('立即刷新', volume)
        for button in (self.open_vc_button, self.refresh_button):
            button.setAutoDefault(False)
            mount.addWidget(button)
        mount.addStretch()
        volume.content.addLayout(mount)
        self.open_vc_button.clicked.connect(self.open_veracrypt)
        self.refresh_button.clicked.connect(self.refresh_volumes)
        self.volumes.currentIndexChanged.connect(self._volume_changed)
        self.volume_note = _hint('', volume)
        self.launch_note = _hint('', volume)
        volume.content.addWidget(self.volume_note)
        volume.content.addWidget(self.launch_note)
        volume.content.addStretch()
        self.setPage(VOLUME, volume)

        settings = _Step('填写配置')
        self.fields = InitialSetupFields(settings, initial_config)
        self.profile_box = QtWidgets.QWidget(settings)
        profile_form = QtWidgets.QFormLayout(self.profile_box)
        profile_form.setContentsMargins(0, 0, 0, 0)
        self.name = QtWidgets.QLineEdit(self.profile_box)
        self.name.setMaxLength(40)
        profile_form.addRow('配置名称：', self.name)
        self.backup_box = QtWidgets.QWidget(settings)
        backup_row = QtWidgets.QHBoxLayout(self.backup_box)
        backup_row.setContentsMargins(0, 0, 0, 0)
        self.backup = QtWidgets.QLineEdit(self.backup_box)
        self.backup.setPlaceholderText('选择 config.json 备份')
        self.backup.setAccessibleName('配置备份路径')
        backup_button = QtWidgets.QPushButton('选择备份…', self.backup_box)
        backup_button.clicked.connect(self.choose_backup)
        backup_row.addWidget(self.backup, 1)
        backup_row.addWidget(backup_button)
        self.settings_note = _hint('', settings)
        self.settings_error = _hint('', settings)
        for widget in (self.settings_note, self.profile_box, self.fields, self.backup_box, self.settings_error):
            settings.content.addWidget(widget)
        settings.content.addStretch()
        self.setPage(SETTINGS, settings)

        finish = self.finish_page = _Step('核对并完成', self._finish_complete)
        self.summary = _hint('', finish)
        self.closed_confirm = QtWidgets.QCheckBox('我已关闭其他辅助小工具实例。', finish)
        self.closed_confirm.toggled.connect(lambda _: finish.completeChanged.emit())
        self.progress = QtWidgets.QProgressBar(finish)
        self.progress.setRange(0, 100)
        self.progress.hide()
        self.status = _hint('', finish)
        for widget in (self.summary, self.closed_confirm, self.progress, self.status):
            finish.content.addWidget(widget)
        finish.content.addStretch()
        self.setPage(FINISH, finish)
        self.currentIdChanged.connect(self._page_changed)

    @property
    def mode(self):
        return next(key for key, button in self.mode_buttons.items() if button.isChecked())

    def nextId(self):
        return {WELCOME: VOLUME, VOLUME: FINISH if self.mode in NO_SETTINGS else SETTINGS,
                SETTINGS: FINISH}.get(self.currentId(), -1)

    def _volume_complete(self):
        return self.volumes.currentData() is not None

    def _finish_complete(self):
        return self._choice is not None and self._worker is None and (
            self.mode != 'migrate' or self.closed_confirm.isChecked())

    def _page_changed(self, page):
        if page == VOLUME:
            self.refresh_volumes()
            self._poll.start()
        else:
            self._poll.stop()
        if page == SETTINGS:
            self._show_settings()
        elif page == FINISH:
            self._show_summary()

    def _volume_changed(self, index):
        if index >= 0:
            self._lost_choice = False
        self.volume_page.completeChanged.emit()

    def open_veracrypt(self):
        try:
            started = _launch_veracrypt()
        except (OSError, RuntimeError):
            started = False
        self.launch_note.setText(
            '已打开 VeraCrypt。请在其中挂载；本页会自动刷新。' if started else
            '没有找到可打开的 VeraCrypt。如果使用便携版，请打开已安装的 VeraCrypt；挂载后本页会自动刷新。')

    def refresh_volumes(self):
        mode = self.mode
        changed_mode = self._volume_mode != mode
        previous = None if changed_mode else self.volumes.currentData()
        if changed_mode:
            self.launch_note.clear()
            self._lost_choice = False
        self._volume_mode = mode
        error = ''
        try:
            self.provider = self.provider or VeraCryptVolumes()
            rows = tuple(self._mount_options(mode, self.provider.mounted()))
        except (VolumeError, OSError) as exc:
            rows, error = (), str(exc)
        if changed_mode or rows != self._rows:
            with QtCore.QSignalBlocker(self.volumes):
                self.volumes.clear()
                for label, choice in rows:
                    self.volumes.addItem(label, choice)
                eligible = [index for index, (_, choice) in enumerate(rows) if choice is not None]
                retained = next((index for index in eligible if rows[index][1] == previous), None)
                if previous is not None and retained is None:
                    self._lost_choice = True
                automatic = eligible[0] if len(eligible) == 1 and not self._lost_choice else -1
                self.volumes.setCurrentIndex(retained if retained is not None else automatic)
            self._rows = rows
        messages = []
        if self.profiles_error:
            messages.append(self.profiles_error)
        if error:
            messages.append(error)
        elif not any(choice is not None for _, choice in rows):
            messages.append('没有可用的原数据卷。' if mode == 'open' else '没有符合条件的可写加密卷。')
            messages.append('请挂载原卷或返回上一步选择其他方式。' if mode == 'open'
                            else '请选择一个未绑定且没有本工具数据的加密卷（无需清空卷内其他文件）。')
        elif self._lost_choice:
            messages.append('先前选择的卷已变化，请重新确认选择。')
        elif not self._volume_complete():
            messages.append('请选择要使用的卷，然后点「下一步」。')
        self.volume_note.setText('\n'.join(messages))
        self.volume_page.completeChanged.emit()

    def _mount_options(self, mode, mounted):
        mounted = tuple(mounted)
        if mode == 'open' and (self.profiles or self.profiles_error):
            for label, profile, volume, ready, rebind in mounted_profile_options(
                    self.profiles, mounted, allow_rebind=not self.profiles_error):
                yield label, _Choice(volume, profile, rebind=rebind) if ready or rebind else None
            return
        for volume in mounted:
            if volume.readonly or sum(other.volume_id == volume.volume_id for other in mounted) != 1:
                continue
            try:
                if mode == 'independent':
                    target = existing_target(volume, self.profiles)
                    if target:
                        label = '可登记已有独立配置' if target.recovery_name else '可新建独立配置'
                        yield f'{volume.root} · {label}', _Choice(volume, target=target)
                elif mode == 'open':
                    if volume_marker(volume)['volume_id'] == volume.volume_id:
                        yield f'{volume.root} · 已有配置', _Choice(volume)
                else:
                    target = no_reparse(Path(volume.root) / 'AssistantToolData', Path(volume.root))
                    if not os.path.lexists(target):
                        yield f'{volume.root} · 可用', _Choice(volume)
            except (OSError, ValueError, RecursionError):
                continue

    def _show_settings(self):
        mode = self.mode
        recovery = mode == 'independent' and self._choice.target.recovery_name
        self.profile_box.setVisible(mode == 'independent')
        self.fields.setVisible(mode in {'new', 'independent'} and not recovery)
        self.backup_box.setVisible(mode == 'restore')
        suggested = recovery or '备用配置'
        existing = {p.name.casefold() for p in self.profiles}
        base = suggested
        i = 2
        while suggested.casefold() in existing:
            suggested = f'{base[:36]} {i}'
            i += 1
        self.name.setPlaceholderText(suggested)
        self.settings_error.clear()
        self.settings_note.setText(
            '此卷中已有一套完整的独立配置，只登记名称，不重新写入卷内数据。' if recovery else
            '请选择已有的配置备份。仅恢复这个配置文件，不恢复历史、素材或单独保存的授权。'
            if mode == 'restore' else
            '保持默认即可继续。Whisper large-v3 优先保证识别精度；首次联网启动可能需要下载。')

    def choose_backup(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '选择配置备份', '', 'JSON 配置 (*.json)')
        if path:
            self.backup.setText(path)
            self.settings_error.clear()

    def _show_summary(self):
        mode = self.mode
        lines = [f'操作：{MODES[mode][0]}', f'加密卷：{self._choice.volume.root}']
        self.closed_confirm.setVisible(mode == 'migrate')
        self.closed_confirm.setChecked(False)
        if mode == 'open':
            if self._choice.profile:
                lines.append(f'配置：{self._choice.profile.name}')
            lines.append('卷身份变化，需要再确认是原数据卷。' if self._choice.rebind else
                         '继续使用原配置，不重置设置。')
        elif mode == 'migrate':
            lines.append('会复制并校验旧配置和私有记录。原文件、任务目录和素材不会删除或搬走。')
        elif mode == 'restore':
            lines.append(f'配置备份：{Path(self.backup.text().strip()).name}')
        else:
            if mode == 'independent':
                lines.append(f'配置名称：{self._profile_name}')
            if mode == 'new' or not self._choice.target.recovery_name:
                values = self.fields.values()
                lines.extend((f'字幕模型：{values["model"]}',
                              f'任务目录：{values["task_path"] or "稍后选择"}',
                              '以离线模式启动。' if values["offline"] else '首次加载字幕模型可能需要下载。'))
            lines.append('不会覆盖其他加密卷上原有的配置。')
        self.summary.setText('\n'.join(lines))
        self.status.clear()
        self.progress.hide()
        self.finish_page.completeChanged.emit()

    def validateCurrentPage(self):
        if self._worker is not None:
            return False
        if self.currentId() == VOLUME:
            self._choice = self.volumes.currentData()
            self._seed = None
            return self._choice is not None
        if self.currentId() == SETTINGS:
            try:
                if self.mode == 'restore':
                    path = self.backup.text().strip()
                    if not path:
                        raise ValueError('请先选择配置备份。')
                    self._seed = read_config_object(path)
                    if not self._seed:
                        raise ValueError('所选备份为空，请选择有效的配置备份。')
                elif self.mode == 'new' or not self._choice.target.recovery_name:
                    self._seed = initial_settings(self.program_root, **self.fields.values())
                if self.mode == 'independent':
                    self._profile_name = profile_name(self.name.text() or self.name.placeholderText())
                    if any(self._profile_name.casefold() == p.name.casefold() for p in self.profiles):
                        raise ValueError('这个配置名称已存在，请换一个。')
            except (OSError, ValueError, RecursionError) as error:
                self.settings_error.setText(f'无法继续：{error}')
                return False
        return super().validateCurrentPage()

    def accept(self):
        if self.currentId() != FINISH or not self._finish_complete():
            return
        mode = self.mode
        choice = self._choice
        try:
            actual_state = first_use_state(self.program_root)
            if (actual_state != self.state or
                    (mode in {'new', 'restore'} and self._seed is None)):
                raise StorageUnavailable('启动配置已变化，请取消后重新打开向导。没有覆盖任何数据。')
            if mode == 'open':
                result = select_existing_storage(self.provider, choice.volume, choice.profile, self)
                if result is not None:
                    self.selection, self.approved_binding = result
                    self.selection_profile = choice.profile
                    super().accept()
                return

            request, fields = None, None
            if mode == 'independent':
                fields = self.fields.values()
                request = (choice.target, self._profile_name, fields.pop('offline'))
            self._start_worker(MigrationWorker(self.program_root, self.provider, choice.volume, self,
                initial_config=self._seed, restoring=mode == 'restore', profile_request=request,
                profile_fields=fields))
        except (OSError, ValueError, VolumeError) as error:
            self.status.setText(f'未能完成：{error}')

    def _start_worker(self, worker):
        self._worker, self._pending = worker, None
        self.status.setText('正在校验所选加密卷并准备配置…')
        self.progress.setValue(0)
        self.progress.show()
        self.closed_confirm.setEnabled(False)
        self.button(QtWidgets.QWizard.WizardButton.BackButton).setEnabled(False)
        self.finish_page.completeChanged.emit()
        worker.progress.connect(self._show_progress, QtCore.Qt.ConnectionType.QueuedConnection)
        worker.outcome.connect(self._remember_outcome, QtCore.Qt.ConnectionType.QueuedConnection)
        connect_thread_finished(worker, self, '_worker', self._worker_finished, pass_thread=True)
        worker.start()

    @QtCore.pyqtSlot(str, int)
    def _show_progress(self, message, percent):
        if self._worker is not None and not self._worker.canceled.is_set():
            self.status.setText(message)
            self.progress.setValue(percent)

    @QtCore.pyqtSlot(object)
    def _remember_outcome(self, outcome):
        self._pending = outcome

    def _worker_finished(self, worker):
        self._worker = None
        pending, self._pending = self._pending, None
        if worker.canceled.is_set():
            super().reject()
            return
        if not pending or 'result' not in pending:
            self.button(QtWidgets.QWizard.WizardButton.BackButton).setEnabled(True)
            self.closed_confirm.setEnabled(True)
            self.progress.hide()
            self.status.setText('未能完成：' + (pending or {}).get('error', '未收到配置结果，原数据保留。'))
            self.finish_page.completeChanged.emit()
            return
        root, marker, *profiles = pending['result']
        self.selection = (self.provider, worker.volume, root, marker)
        self.selection_profile = profiles[0] if profiles else None
        super().accept()

    def reject(self):
        if self._worker is not None:
            self._worker.canceled.set()
            self.status.setText('正在安全取消。请等待当前文件校验结束，原数据不会删除。')
            return
        super().reject()

    def closeEvent(self, event):
        if self._worker is not None:
            self.reject()
            event.ignore()
        else:
            super().closeEvent(event)

    def done(self, result):
        self._poll.stop()
        super().done(result)
