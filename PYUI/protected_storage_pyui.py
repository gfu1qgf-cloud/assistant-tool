"""Startup chooser runs before private stores, log files and plugins exist."""
from pathlib import Path
import queue
import shutil
import threading

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.ProtectedStorage import (migrate, initialize_fresh, bind, read_bootstrap,
                                    commit_bootstrap, StorageUnavailable, StorageCapacityError, WARN_FREE,
                                    active_volume_id, same_storage_marker, propose_rebind)
from model.StorageProfiles import (ORIGINAL_NAME, StorageProfile, create_profile, profile_index_lock, read_profiles,
                                   save_profile_rebind, volume_marker)
from model.VeraCryptVolumes import VeraCryptVolumes, VolumeError
from model.QtThreadLifecycle import connect_thread_finished, thread_is_active


def available_profile_index(program_root, expected):
    try:
        return read_profiles(program_root, expected), ''
    except StorageUnavailable as error:
        return ((StorageProfile(ORIGINAL_NAME, expected, True),) if expected else ()), str(error)


def mounted_profile_options(profiles, volumes, *, allow_rebind):
    """Same mount/marker identification for the usual chooser and the wizard."""
    markers = {}
    for volume in volumes:
        if not volume.readonly:
            try:
                markers[volume.root] = volume_marker(volume)
            except (OSError, ValueError, RecursionError):
                continue
    for profile in profiles:
        binding = profile.binding
        linked = [v for v in volumes if v.root in markers and same_storage_marker(markers[v.root], binding)]
        active = [v for v in volumes if v.volume_id == active_volume_id(binding)]
        volume = active[0] if len(active) == 1 else None
        rebind, ready = False, False
        if len(active) > 1 or (not active and len(linked) > 1):
            state = '身份重复，暂不可用'
        elif volume:
            ready = volume in linked
            state = '可使用' if ready else '只读' if volume.readonly else '原数据不可用'
        elif linked and not any(linked[0].volume_id in other.volume_ids for other in profiles if other != profile):
            volume = linked[0]
            state, rebind = '卷身份有变化，需确认', allow_rebind
        else:
            state = '未挂载'
        location = f'{volume.root} · ' if volume else ''
        yield f'{profile.name} · {location}{state}', profile, volume, ready, rebind


def select_existing_storage(provider, volume, profile, parent):
    expected = profile.binding if profile else None
    root = Path(volume.root) / 'AssistantToolData'
    approved = None
    if expected and volume.volume_id != active_volume_id(expected):
        approved = propose_rebind(provider, volume, root, expected)
        answer = QtWidgets.QMessageBox.question(parent, '确认重新绑定原数据卷',
            f'「{profile.name}」的数据标记匹配 {volume.root}，但 VeraCrypt 卷 ID 已变化（例如扩容）。\n\n'
            '请确认这是原数据卷。只更新这套配置的绑定，不会移动或覆盖已有数据。',
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No)
        if answer != QtWidgets.QMessageBox.StandardButton.Yes:
            return None
    binding = approved or expected
    volume = provider.verify(volume.root, identity=active_volume_id(binding) if binding else None,
                              unique_id=volume.unique_id)
    marker = volume_marker(volume)
    if binding and not same_storage_marker(marker, binding):
        raise StorageUnavailable('这不是原先绑定的数据卷；未加载空配置。')
    if not binding and marker['volume_id'] != volume.volume_id:
        raise StorageUnavailable('数据标记与卷身份不同。')
    return (provider, volume, root, marker), approved


class MigrationWorker(QtCore.QThread):
    progress = QtCore.pyqtSignal(str, int)
    outcome = QtCore.pyqtSignal(object)
    def __init__(self, program_root, provider, volume, parent, initial_config=None, *, restoring=False,
                 profile_request=None, profile_fields=None):
        super().__init__(parent)
        self.program_root, self.provider, self.volume = program_root, provider, volume
        self.initial_config = initial_config
        self.restoring = restoring
        self.profile_request = profile_request
        self.profile_fields = profile_fields or {}
        self.canceled = threading.Event()
    def run(self):
        def report(message, percent):
            if self.canceled.is_set(): raise StorageUnavailable('迁移已取消，原数据未改变；未完成副本保留在加密卷内。')
            self.progress.emit(message, percent)
        try:
            if self.profile_request is not None:
                target, name, offline = self.profile_request
                result = create_profile(self.program_root, self.provider, target, name, report,
                                        offline=offline, **self.profile_fields)
            elif self.initial_config is None:
                result = migrate(self.program_root, self.provider, self.volume, report)
            else:
                result = initialize_fresh(self.program_root, self.provider, self.volume, self.initial_config, report,
                                          restoring=self.restoring)
        except Exception as error: self.outcome.emit({'error': str(error)})
        else: self.outcome.emit({'result': result})


class StorageChooser(QtWidgets.QDialog):
    def __init__(self, program_root, expected=None, provider=None, parent=None, initial_config=None,
                 *, existing_only=False, setup_kind=None, can_go_back=False):
        super().__init__(parent)
        self.program_root, self.expected = Path(program_root), expected
        self.provider = provider
        self.existing_only = existing_only
        self.initial_config = initial_config if expected is None and not existing_only else None
        self.setup_kind = setup_kind
        if setup_kind not in {None, 'new', 'restore'} or (setup_kind and self.initial_config is None):
            raise ValueError('未取得加密配置草稿。')
        self.worker, self.selection, self.pending = None, None, None
        self.approved_binding = None
        self.selection_profile = None
        self.profile_rows = []
        self.profiles, self.profiles_error = (), ''
        self.setWindowTitle('快速开始 · 选择加密卷' if setup_kind == 'new' else
                            '恢复配置 · 选择加密卷' if setup_kind == 'restore' else
                            'VeraCrypt · 打开已有加密卷' if existing_only else 'VeraCrypt · 选择加密数据卷')
        self.resize(640, 360)
        layout = QtWidgets.QVBoxLayout(self)
        hint_text = ('先在 VeraCrypt 中挂载加密卷，再回来点击「刷新」。本程序不会接收密码。\n'
                     '这里只列出可写、尚没有本工具数据的加密卷；不会覆盖已有数据。' if setup_kind else
                     '请先在 VeraCrypt 中挂载卷。本程序不接收密码，也不会自动挂载或卸载。\n'
                     '仅列出驱动确认的加密卷。卷不可用时不会回退明文配置。')
        hint = WrappedHint(hint_text, self)
        hint.setWordWrap(True); layout.addWidget(hint)
        self.guide_button = QtWidgets.QPushButton('首次使用／配置向导…', self)
        self.guide_button.setToolTip('一步步选择加密卷、配置或恢复，然后直接进入程序。')
        self.guide_button.setVisible(not existing_only and not setup_kind)
        layout.addWidget(self.guide_button)
        self.profile_label = QtWidgets.QLabel('启动配置：', self)
        layout.addWidget(self.profile_label)
        self.volumes = QtWidgets.QComboBox(self); layout.addWidget(self.volumes)
        self.profile_label.setBuddy(self.volumes)
        self.new_profile_button = QtWidgets.QPushButton('新建独立配置…', self)
        self.new_profile_button.setAutoDefault(False)
        self.new_profile_button.setToolTip('在另一块已挂载的可写密盘上创建，原盘没挂载也可以。')
        layout.addWidget(self.new_profile_button)
        self.refresh_button = QtWidgets.QPushButton('刷新' if setup_kind else '刷新已挂载的 VC 卷', self); layout.addWidget(self.refresh_button)
        self.status = WrappedHint(self); self.status.setWordWrap(True); layout.addWidget(self.status)
        self.progress = QtWidgets.QProgressBar(self); self.progress.setRange(0, 100); layout.addWidget(self.progress)
        self.closed_confirm = QtWidgets.QCheckBox('我已关闭其他辅助工具实例；迁移后旧明文文件仍保留，不会自动删除。', self)
        self.closed_confirm.setVisible(expected is None and not existing_only and not setup_kind); layout.addWidget(self.closed_confirm)
        buttons = QtWidgets.QDialogButtonBox(self)
        self.use_button = buttons.addButton('使用所选加密数据', QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        self.migrate_button = buttons.addButton('迁移现有数据到所选卷', QtWidgets.QDialogButtonBox.ButtonRole.ActionRole)
        if setup_kind:
            self.use_button.hide()
            self.migrate_button.setText('恢复到所选加密卷' if setup_kind == 'restore' else '在所选加密卷内创建并继续')
            self.migrate_button.setDefault(True)
        elif self.initial_config is not None:
            self.migrate_button.setText('新建首次配置到所选卷')
            self.closed_confirm.setText('我已关闭其他辅助工具实例；此次只在所选密盘内新建配置。')
        self.migrate_button.setVisible(expected is None and not existing_only)
        self.cancel_button = buttons.addButton('上一步' if can_go_back else '退出', QtWidgets.QDialogButtonBox.ButtonRole.RejectRole)
        layout.addWidget(buttons)
        self.refresh_button.clicked.connect(self.refresh)
        self.guide_button.clicked.connect(self.open_guide)
        self.new_profile_button.clicked.connect(self.open_new_profile)
        self.use_button.clicked.connect(self.use_existing)
        self.migrate_button.clicked.connect(self.start_migration)
        self.cancel_button.clicked.connect(self.reject)
        self.volumes.currentIndexChanged.connect(self.selected_changed)
        self.refresh()

    def refresh(self):
        row = self.current_profile_row()
        previous_id = row[0].storage_id if row else None
        self.profile_rows.clear()
        self.profiles, self.profiles_error = available_profile_index(self.program_root, self.expected)
        error_text = ''
        try:
            self.provider = self.provider or VeraCryptVolumes()
            choices = self.provider.mounted()
        except (VolumeError, OSError) as error:
            choices, error_text = [], str(error)
        bound = bool(self.profiles or self.profiles_error)
        self.profile_label.setVisible(bound)
        self.new_profile_button.setVisible(bound and not self.setup_kind and not self.existing_only)
        self.migrate_button.setVisible(not bound and not self.existing_only)
        self.closed_confirm.setVisible(not bound and not self.existing_only and not self.setup_kind)
        with QtCore.QSignalBlocker(self.volumes):
            self.volumes.clear()
            if bound:
                self.populate_profiles(choices, previous_id)
            else:
                for volume in choices:
                    if volume.readonly: continue
                    try:
                        space = shutil.disk_usage(volume.root).free / 1024**3
                        found = (Path(volume.root)/'AssistantToolData').exists()
                    except OSError:
                        continue
                    if self.existing_only and not found: continue
                    if self.setup_kind and found: continue
                    self.volumes.addItem(f'{volume.root} · 可用 {space:.1f} GB · ' + ('已有数据目录' if found else '可用于新建'), volume)
        self.mount_error = error_text
        if not bound:
            if error_text:
                self.status.setText(error_text)
            elif self.volumes.count():
                self.status.setText('请选择加密卷。')
            elif self.setup_kind:
                self.status.setText('未找到可用的加密卷。请在 VeraCrypt 挂载可写的卷后刷新；已有数据请返回选「使用已有配置」。')
            elif self.existing_only:
                self.status.setText('未找到可写且已有 AssistantToolData 的加密卷。请在 VeraCrypt 中挂载原卷，再点击刷新。不会新建配置。')
            else:
                self.status.setText('未找到可写的已挂载 VC 卷。先打开 VeraCrypt 挂载，再点击刷新。')
        self.selected_changed()

    def populate_profiles(self, choices, previous_id):
        for label, profile, volume, ready, rebind in mounted_profile_options(
                self.profiles, choices, allow_rebind=not self.profiles_error):
            self.volumes.addItem(label, volume)
            self.profile_rows.append((profile, ready, rebind))
        preferred = next((i for i, (p, _, _) in enumerate(self.profile_rows) if p.storage_id == previous_id), None)
        if preferred is None:
            preferred = next((i for i, (_, ready, _) in enumerate(self.profile_rows) if ready), None)
        if preferred is not None:
            self.volumes.setCurrentIndex(preferred)

    def current_profile_row(self):
        index = self.volumes.currentIndex()
        return self.profile_rows[index] if 0 <= index < len(self.profile_rows) else None

    def selected_changed(self):
        row = self.current_profile_row()
        volume = self.volumes.currentData()
        candidate = bool(row and row[2])
        ready = volume is not None and self.worker is None
        self.use_button.setEnabled(ready and not self.setup_kind and (not row or row[1] or candidate))
        self.migrate_button.setEnabled(ready and not self.existing_only and not (self.profiles or self.profiles_error))
        self.use_button.setText('重新绑定原数据卷…' if candidate else '使用所选加密数据')
        self.use_button.setToolTip('数据标记匹配，但卷 ID 已变化，可确认重新绑定。' if candidate else '')
        self.guide_button.setEnabled(self.worker is None)
        self.new_profile_button.setEnabled(bool(self.profiles and not self.profiles_error and self.worker is None))
        if self.worker is None and (self.profiles or self.profiles_error):
            notes = []
            if self.profiles_error:
                notes.append(self.profiles_error)
            if self.mount_error:
                notes.append(self.mount_error)
            elif row and not (row[1] or candidate):
                notes.append('所选配置当前不可用。请挂载它的原加密卷再刷新，或者另选配置。')
            else:
                notes.append('请选择要使用的配置；原卷不在，也可在另一块加密卷新建独立配置。')
            self.status.setText('\n'.join(notes))

    def open_new_profile(self):
        if (self.worker is not None or self.setup_kind or self.existing_only
                or not self.profiles or self.profiles_error):
            return
        if self.provider is None:
            self.refresh()
        if self.provider is None:
            return
        from .independent_storage_pyui import IndependentStorageDialog
        dialog = IndependentStorageDialog(self.provider, self.profiles, self)
        try:
            if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
                return
            request = dialog.request
        finally:
            dialog.deleteLater()
        self.start_worker(MigrationWorker(self.program_root, self.provider, request[0].volume, self,
                                          profile_request=request))

    def open_guide(self):
        if self.worker is not None or self.existing_only or self.setup_kind:
            return
        from .startup_guide_pyui import StartupGuideDialog
        dialog = StartupGuideDialog(self.program_root, expected=self.expected, provider=self.provider,
                                   initial_config=self.initial_config, parent=self)
        try:
            if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted or dialog.selection is None:
                return
            self.selection = dialog.selection
            self.selection_profile = dialog.selection_profile
            self.approved_binding = dialog.approved_binding
        finally:
            dialog.deleteLater()
        self.accept()

    def use_existing(self):
        volume = self.volumes.currentData()
        if not volume or self.setup_kind or self.worker is not None or not self.use_button.isEnabled(): return
        row = self.current_profile_row()
        profile = row[0] if row else None
        try:
            result = select_existing_storage(self.provider, volume, profile, self)
        except (VolumeError, OSError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, '不能使用该数据卷', str(error)); return
        if result is not None:
            self.selection, self.approved_binding = result
            self.selection_profile = profile
            self.accept()

    def start_migration(self):
        volume = self.volumes.currentData()
        if not volume or self.worker or self.existing_only or self.profiles or self.profiles_error: return
        if not self.setup_kind and not self.closed_confirm.isChecked():
            QtWidgets.QMessageBox.information(self, '先关闭旧实例', '请先关闭其他辅助工具，避免迁移期间旧进程继续写数据。'); return
        if self.initial_config is not None:
            title = '首次创建密盘配置'
            explanation = ('将在所选加密卷内新建首次配置，不在程序目录生成明文副本。\n'
                           '如果卷内已有数据，请取消并选择“使用已有数据”。\n'
                           '以后启动需挂载该卷。是否继续？')
        else:
            title = '确认复制并启用 VC 强制模式'
            explanation = (
            '复制配置、凭据、插件数据、索引和日志到已验证的 VC 卷，并逐项校验。\n'
            '任务目录、素材视频和模型权重不搬迁。原文件和旧备份不删除。\n'
            '以后启动必须选择绑定的已挂载卷；没有卷不能启动。\n\n是否开始？')
        if not self.setup_kind and QtWidgets.QMessageBox.question(self, title, explanation,
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes: return
        self.start_worker(MigrationWorker(self.program_root, self.provider, volume, self, initial_config=self.initial_config,
                                          restoring=self.setup_kind == 'restore'))

    def start_worker(self, worker):
        self.worker = worker
        self.pending = None
        self.worker.progress.connect(self.migration_progress,QtCore.Qt.ConnectionType.QueuedConnection)
        self.worker.outcome.connect(self.migration_outcome,QtCore.Qt.ConnectionType.QueuedConnection)
        connect_thread_finished(self.worker,self,'worker',self.migration_finished,pass_thread=True)
        self.refresh_button.setEnabled(False); self.volumes.setEnabled(False); self.selected_changed()
        self.worker.start()

    @QtCore.pyqtSlot(str,int)
    def migration_progress(self,text,percent):self.status.setText(text);self.progress.setValue(percent)
    @QtCore.pyqtSlot(object)
    def migration_outcome(self, value): self.pending = value

    def migration_finished(self,worker):
        volume = worker.volume
        self.worker = None
        self.refresh_button.setEnabled(True); self.volumes.setEnabled(True); self.selected_changed()
        value, self.pending = self.pending, None
        if worker.canceled.is_set():self.reject();return
        if not value or 'error' in value:
            if worker.profile_request is not None:
                self.refresh()
            QtWidgets.QMessageBox.warning(self, '未启用加密位置', (value or {}).get('error', '迁移未完成；原文件未改变。')); return
        root, marker, *profiles = value['result']
        self.selection_profile = profiles[0] if profiles else None
        self.selection = (self.provider, volume, root, marker)
        self.accept()

    def reject(self):
        if thread_is_active(self.worker):
            self.worker.canceled.set(); self.status.setText('正在安全取消，原数据不变。请等待当前文件校验结束。'); return
        super().reject()

    def closeEvent(self, event):
        if thread_is_active(self.worker): self.reject(); event.ignore()
        else: super().closeEvent(event)


def configure_startup(program_root, *, force=False, initial_config=None, existing_only=False,
                      setup_kind=None, require_binding=False):
    expected = read_bootstrap(program_root)
    bound = expected is not None or bool(read_profiles(program_root))
    if require_binding and not bound:
        raise StorageUnavailable('程序启动期间加密卷绑定已变更，请重新启动。')
    if not bound and not (force or existing_only): return None
    if bound:
        setup_kind, existing_only = None, False
    if not bound and initial_config is None and not (existing_only or setup_kind):
        from .startup_guide_pyui import StartupGuideDialog
        dialog = StartupGuideDialog(program_root)
    else:
        dialog = StorageChooser(program_root, expected, initial_config=initial_config, existing_only=existing_only,
                                setup_kind=setup_kind, can_go_back=not bound)
    try:
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return None
        provider, volume, root, marker = dialog.selection
        approved_binding = dialog.approved_binding
        selected = dialog.selection_profile
    finally:
        dialog.deleteLater()
    if isinstance(selected, StorageProfile):
        legacy = read_bootstrap(program_root)
        current = (StorageProfile(ORIGINAL_NAME, legacy, True) if selected.legacy else
                   next((item for item in read_profiles(program_root, legacy) if item.storage_id == selected.storage_id), None))
        if current != selected:
            raise StorageUnavailable('所选配置的绑定已变化，请重启并重新选择。')
        if approved_binding:
            return bind(program_root, provider, volume, root, approved_binding, rebind_from=selected.binding,
                        save_rebind=lambda before, after: save_profile_rebind(program_root, before, after))
        return bind(program_root, provider, volume, root, selected.binding)
    if bound:
        raise StorageUnavailable('未选中已登记的加密配置，请重新启动。')
    storage = bind(program_root, provider, volume, root)
    try:
        with profile_index_lock(program_root):
            if read_bootstrap(program_root) is not None or read_profiles(program_root):
                raise StorageUnavailable('另一个启动窗口已保存加密绑定，未覆盖。')
            commit_bootstrap(program_root, marker)
    except (OSError, ValueError) as error:
        storage.close()
        detail = '\n' + str(error) if isinstance(error, StorageUnavailable) else ''
        raise StorageUnavailable('无法保存强制模式启动绑定。卷内副本已保留，未删除任何原文件；本次不启动。' + detail) from None
    return storage


def _probe_storage_health(storage, results):
    """Read-only daemon job; owns no QWidget or QObject references."""
    try:
        results.put(('healthy',storage.guard.health()))
    except StorageCapacityError as error:
        results.put(('space',str(error)))
    except Exception as error:
        results.put(('lost',str(error)))


class StorageMonitor(QtCore.QObject):
    def __init__(self, window, storage):
        super().__init__(window)
        self.window, self.storage, self.reported = window, storage, False
        self.space_warning = self.space_paused = False
        self.notice = None
        self.worker = None
        self.results = queue.SimpleQueue()
        self.timer = QtCore.QTimer(self); self.timer.setInterval(2000)
        self.timer.timeout.connect(self.poll); self.timer.start()
    def poll(self):
        # Never perform drive/USB/free-space queries in a Qt timer callback.
        # At most one read-only probe exists, even if a drive takes a long time.
        try: kind,value=self.results.get_nowait()
        except queue.Empty:
            if self.worker is not None and self.worker.is_alive():return
            if self.reported:return
            self.worker=threading.Thread(target=_probe_storage_health,
                args=(self.storage,self.results),name='vc-storage-health',daemon=True)
            self.worker.start();self.timer.setInterval(100)
            return
        self.worker=None
        self.timer.setInterval(2000)
        self.apply_health(kind,value)

    def apply_health(self,kind,value):
        if kind == 'healthy':
            free=value
            if free < WARN_FREE and not self.space_warning:
                self.space_warning = True
                self.show_space_notice('加密卷空间预警', f'加密卷只剩 {free/1024**2:.0f} MB。请清理可再生成的缓存或扩容；低于256 MB会停止新增写入。')
            if free >= WARN_FREE: self.space_warning = False
            self.space_paused = False
        elif kind == 'space':
            if self.space_paused: return
            self.space_paused = True
            self.window.background_tasks.cancel_all()
            self.show_space_notice('加密卷空间不足，任务已暂停', value+'\n\n已取消后台任务以停止继续增长；清理后可重新提交。原数据与索引保留。')
        else:
            if self.reported: return
            self.reported = True; self.timer.stop()
            self.window.background_tasks.stop_accepting(); self.window.background_tasks.cancel_all()
            if hasattr(self.window, 'config_reload'): self.window.config_reload.timer.stop()
            from model.AppLogger import shutdown_application_logging
            shutdown_application_logging(close=True)
            QtWidgets.QMessageBox.critical(self.window, '加密卷不可用', (self.storage.guard.failure or value) +
                '\n\n请等待任务安全停止后退出，再挂载正确卷重新启动。未卸载其他卷。')

    def show_space_notice(self, title, text):
        # Non-modal so worker completion/cleanup can continue normally.
        if self.notice is not None: self.notice.close()
        self.notice = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, title, text,
            QtWidgets.QMessageBox.StandardButton.Ok, self.window)
        self.notice.setModal(False)
        self.notice.show()
