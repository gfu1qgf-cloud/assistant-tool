"""Task-list entry to the existing sorter; preview and review before any move."""
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.BackgroundTasks import directory_resource
from .settings import RememberedSourceEdit, saved_threshold
from .task_matching import (
    DUPLICATE_STATES, READY, VIDEO_TYPES, ambiguous_candidates, can_confirm_low_score,
    choose_ambiguous_target, move_task_videos, preview_task_videos,
)

PROCESSABLE = DUPLICATE_STATES | {READY}


class MatchTable(QtCore.QAbstractTableModel):
    headings = ('处理', '视频', '目标任务', '匹配图片', '相似度', '状态')

    def __init__(self, parent=None):
        super().__init__(parent)
        self.entries = []
        self.checked = set()

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.headings)

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if (orientation == QtCore.Qt.Orientation.Horizontal and role == QtCore.Qt.ItemDataRole.DisplayRole
                and 0 <= section < len(self.headings)):
            return self.headings[section]
        return None

    def flags(self, index):
        flags = super().flags(index)
        if self._checkable(index):
            flags |= QtCore.Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def _checkable(self, index):
        return index.isValid() and index.column() == 0 and self.entries[index.row()]['state'] in PROCESSABLE

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row, column = index.row(), index.column()
        item = self.entries[row]
        source, target, image = item.get('placed', item['source']), item.get('target', {}), item.get('reference', '')
        if role == QtCore.Qt.ItemDataRole.CheckStateRole and self._checkable(index):
            return QtCore.Qt.CheckState.Checked if row in self.checked else QtCore.Qt.CheckState.Unchecked
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return (item.get('detail', ''), source, target.get('target_dir', ''), image,
                    'ORB 特征重合度，不是识别概率', item.get('detail', item['state']))[column]
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return ('', Path(source).name, target.get('label', ''), Path(image).name if image else '',
                    f"{item['score']:.1%}" if 'score' in item else '', item['state'])[column]
        return None

    def setData(self, index, value, role=QtCore.Qt.ItemDataRole.CheckStateRole):
        if role != QtCore.Qt.ItemDataRole.CheckStateRole or not self._checkable(index):
            return False
        check = value in (QtCore.Qt.CheckState.Checked, QtCore.Qt.CheckState.Checked.value)
        self.set_checked([index.row()], check)
        return True

    def set_checked(self, rows, check):
        chosen = {row for row in rows if self._checkable(self.index(row, 0))}
        if chosen:
            self.checked = self.checked | chosen if check else self.checked - chosen
            self.dataChanged.emit(self.index(min(chosen), 0), self.index(max(chosen), 0),
                                  [QtCore.Qt.ItemDataRole.CheckStateRole])

    def load(self, entries):
        self.beginResetModel()
        self.entries = list(entries)
        self.checked = {i for i, item in enumerate(self.entries) if item['state'] in PROCESSABLE}
        self.endResetModel()

    def apply_moves(self, updates):
        changed = {item['source']: item for item in updates}
        self.beginResetModel()
        for i, entry in enumerate(self.entries):
            if entry['source'] in changed:
                self.entries[i] = {**entry, **changed[entry['source']]}
                self.checked.discard(i)
        self.endResetModel()


class TaskVideoSorterDialog(QtWidgets.QDialog):
    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self.setWindowTitle('按参考图分拣视频')
        self.setAcceptDrops(True)
        self.resize(920, 520)
        self.project = ''
        self.targets, self.files = (), ()
        self.result = None
        self.job = None
        self.got_result = False
        self._default_threshold = None
        self._saw_legacy = False
        layout = QtWidgets.QVBoxLayout(self)
        self.scope = WrappedHint(self)
        layout.addWidget(self.scope)
        layout.addWidget(WrappedHint(
            '扫描只预览，不改文件。低于阈值或有多个相近候选的，可右键确认目标并移动。'
            '已确认有另一份的重复件移入回收站；若系统回收站不可用，则移到来源旁的可恢复暂存目录。', self))

        form = QtWidgets.QFormLayout()
        layout.addLayout(form)
        row = QtWidgets.QHBoxLayout()
        self.source = RememberedSourceEdit(plugin.context, self)
        self.source.setPlaceholderText('待分拣目录，也可以直接把视频拖进这个窗口')
        folder = QtWidgets.QPushButton('选择目录…', self)
        files = QtWidgets.QPushButton('选择视频…', self)
        row.addWidget(self.source, 1)
        row.addWidget(folder)
        row.addWidget(files)
        form.addRow('视频来源：', row)
        chosen = QtWidgets.QHBoxLayout()
        self.file_note = QtWidgets.QLabel(self)
        self.clear_files = QtWidgets.QPushButton('改用目录', self)
        chosen.addWidget(self.file_note)
        chosen.addWidget(self.clear_files)
        chosen.addStretch()
        form.addRow(chosen)
        self.threshold = QtWidgets.QDoubleSpinBox(self)
        self.threshold.setRange(0, 100)
        self.threshold.setSuffix(' %')
        self.threshold.setDecimals(1)
        self.threshold.setSingleStep(.5)
        self.threshold.setToolTip('沿用分拣视频的 ORB 特征重合度阈值。分数相近的多个任务不会自动勾选。')
        form.addRow('最低匹配度：', self.threshold)
        self.inputs = (self.source, folder, files, self.clear_files, self.threshold)

        self.table = QtWidgets.QTableView(self)
        self.model = MatchTable(self.table)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.resizeSection(0, 52)
        header.resizeSection(4, 66)
        header.resizeSection(5, 160)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.open_table_menu)
        self.table.doubleClicked.connect(self.open_preview_item)
        layout.addWidget(self.table, 1)

        self.status = WrappedHint(self)
        layout.addWidget(self.status)
        self.source.feedback.connect(self.status.setText)
        self.legacy_notice = WrappedHint(self)
        layout.addWidget(self.legacy_notice)
        actions = QtWidgets.QHBoxLayout()
        self.preview_button = QtWidgets.QPushButton('扫描预览', self)
        self.move_button = QtWidgets.QPushButton(self)
        self.move_button.setToolTip('执行勾选项。只有任务目录里保有一份字节完全相同的视频，才清理分拣来源中的副本。')
        self.cancel_button = QtWidgets.QPushButton('停止', self)
        self.legacy_stop_button = QtWidgets.QPushButton('停止整批分拣', self)
        close = QtWidgets.QPushButton('关闭窗口', self)
        actions.addWidget(self.preview_button)
        actions.addWidget(self.move_button)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.legacy_stop_button)
        actions.addStretch()
        actions.addWidget(close)
        layout.addLayout(actions)
        for button in (self.preview_button, self.move_button, self.cancel_button, self.legacy_stop_button,
                       close, folder, files, self.clear_files):
            button.setAutoDefault(False)
        folder.clicked.connect(self.choose_folder)
        files.clicked.connect(self.choose_files)
        self.clear_files.clicked.connect(self.use_directory)
        self.source.textChanged.connect(self.use_directory)
        self.threshold.valueChanged.connect(self.invalidate)
        self.preview_button.clicked.connect(self.scan)
        self.move_button.clicked.connect(self.move_selected)
        self.cancel_button.clicked.connect(self.cancel)
        self.legacy_stop_button.clicked.connect(self.plugin.request_legacy_stop)
        close.clicked.connect(self.close)
        self.model.dataChanged.connect(self.update_actions)
        self.model.modelReset.connect(self.update_actions)
        self.plugin.legacy_state_changed.connect(self.legacy_state_changed)
        self.use_directory()

    @property
    def busy(self):
        return self.job is not None

    def set_scope(self, project, targets, config):
        if self.busy:
            return
        if (self.project, self.targets) == (str(project), tuple(targets)):
            self.refresh_defaults(config)
            return
        self.project, self.targets = str(project), tuple(targets)
        self.scope.setText(f'{Path(project).name} · 选中 {len(targets)} 个任务')
        self.scope.setToolTip('\n'.join(item['label'] for item in targets))
        self.refresh_defaults(config, force=True)
        self.use_directory()

    def refresh_defaults(self, config, *, force=False):
        if self.files and not force:
            # Changing a program default should not discard an explicit list.
            with QtCore.QSignalBlocker(self.source):
                self.source.load_saved(config)
        else:
            self.source.load_saved(config, force=force)
        threshold = saved_threshold(config)
        if force or threshold != self._default_threshold:
            self._default_threshold = threshold
            self.threshold.setValue(threshold * 100)

    def choose_folder(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, '选择待分拣视频目录', self.source.text())
        if folder:
            self.use_directory()
            self.source.choose(folder)

    def choose_files(self):
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self, '选择待分拣视频', self.source.text(), '视频 (' + ' '.join('*' + ext for ext in sorted(VIDEO_TYPES)) + ')')
        if files:
            self.set_files(files)

    def set_files(self, sources):
        if self.busy:
            return
        files = tuple(dict.fromkeys(path for path in sources if Path(path).is_absolute()
                                     and Path(path).suffix.casefold() in VIDEO_TYPES))
        if not files:
            self.status.setText('请拖入或选择本地视频。')
            return
        self.files = files
        self.file_note.setText(f'已指定 {len(files)} 个视频，本次只扫描这些文件。')
        self.file_note.setToolTip('\n'.join(files[:20]))
        self.clear_files.show()
        self.invalidate()

    def use_directory(self, *_):
        if self.busy:
            return
        self.files = ()
        self.file_note.clear()
        self.file_note.setToolTip('')
        self.clear_files.hide()
        self.invalidate()

    def invalidate(self, *_):
        if self.busy:
            return
        self.result = None
        self.model.load([])
        self.status.setToolTip('')
        self.status.setText('点击「扫描预览」查看建议去向。')
        self.update_actions()

    def _drop_files(self, event):
        return [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()
                and Path(url.toLocalFile()).suffix.casefold() in VIDEO_TYPES]

    def dragEnterEvent(self, event):
        if not self.busy and event.possibleActions() & QtCore.Qt.DropAction.CopyAction and self._drop_files(event):
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event):
        files = self._drop_files(event)
        if not self.busy and files and event.possibleActions() & QtCore.Qt.DropAction.CopyAction:
            self.set_files(files)
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()

    def update_actions(self, *_):
        idle = not self.busy
        legacy, phase = self.plugin.legacy_state()
        legacy_active = legacy != 'idle'
        if legacy == 'stopping':
            action = f'（{phase}）' if phase else ''
            self.legacy_notice.setText(f'正在停止整批分拣{action}。当前一步会安全收尾，结束后这里会自动恢复。')
        elif legacy_active:
            self.legacy_notice.setText('整批分拣尚未结束。可在这里停止整批分拣。')
        elif self._saw_legacy and idle:
            self.status.setText('整批分拣已结束，可以继续分拣所选任务。')
        self._saw_legacy = legacy_active
        self.legacy_notice.setVisible(legacy_active)
        self.legacy_stop_button.setVisible(legacy_active)
        self.legacy_stop_button.setEnabled(legacy == 'running')
        for widget in self.inputs:
            widget.setEnabled(idle)
        self.table.setEnabled(idle)
        self.preview_button.setEnabled(idle and not legacy_active and bool(self.files or self.source.text().strip()))
        self.move_button.setEnabled(idle and not legacy_active and bool(self.model.checked))
        moving = sum(self.model.entries[i]['state'] == READY for i in self.model.checked)
        clearing = len(self.model.checked) - moving
        self.move_button.setText(f'执行分拣（移动 {moving} · 清理重复 {clearing}）')
        self.cancel_button.setVisible(not idle)
        self.cancel_button.setEnabled(not idle)

    @QtCore.pyqtSlot()
    def legacy_state_changed(self):
        self.update_actions()

    def scan(self):
        if self.busy or not (self.files or self.source.text().strip()):
            return
        if self.plugin.legacy_sort_active():
            self.update_actions()
            return
        if not self.files and not self.source.remember_edit():
            return
        self.invalidate()
        self.submit('按图分拣 · 扫描预览', preview_task_videos, {
            'project': self.project, 'targets': self.targets, 'files': self.files,
            'source_dir': self.source.text().strip(), 'threshold': self.threshold.value() / 100,
        })

    def move_selected(self):
        if not self.model.checked:
            return
        entries = [self.model.entries[i] for i in sorted(self.model.checked)]
        self._submit_moves(entries, recycle_duplicates=True)

    def confirm_low_score_move(self, entry):
        if not can_confirm_low_score(entry):
            return
        self.confirm_manual_move(entry, entry, f"低于匹配阈值（{entry['score']:.1%}）。")

    def confirm_manual_move(self, entry, choice, reason, *, target_dir=None):
        if self.busy or not self.result or self.plugin.legacy_sort_active():
            return
        target = choice['target']
        answer = QtWidgets.QMessageBox.question(
            self, '确认匹配并移动',
            f"「{Path(entry['source']).name}」{reason}\n"
            f"手动确认后将原文件移动到：\n{target['label']}\n{target['target_dir']}\n\n"
            '若发现重复，会保留原件。',
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if (answer == QtWidgets.QMessageBox.StandardButton.Yes
                and any(current is entry for current in self.model.entries)):
            self._submit_moves([entry], recycle_duplicates=False, confirm_low_score=target_dir is None,
                               confirm_ambiguous_target=target_dir)

    def _submit_moves(self, entries, *, recycle_duplicates, confirm_low_score=False, confirm_ambiguous_target=None):
        if self.busy or not self.result:
            return
        if self.plugin.legacy_sort_active():
            self.update_actions()
            return
        try:
            destinations = ([choose_ambiguous_target(entries[0], confirm_ambiguous_target)]
                            if confirm_ambiguous_target else entries)
            resources = {directory_resource(entry['target']['target_dir']) for entry in destinations}
            resources.update(directory_resource(Path(entry['source']).parent) for entry in entries)
        except (OSError, ValueError) as error:
            self.status.setText(str(error))
            return
        manual = confirm_low_score or confirm_ambiguous_target
        title = '按图分拣 · 手动确认匹配' if manual else f'按图分拣 · 处理 {len(entries)} 个视频'
        self.submit(title, move_task_videos, {
            'project': self.result['project'], 'project_stamp': self.result['project_stamp'], 'entries': entries,
            'recycle_duplicates': recycle_duplicates, 'confirm_low_score': confirm_low_score,
            'confirm_ambiguous_target': confirm_ambiguous_target,
        }, resources=resources)

    def submit(self, title, runner, payload, **options):
        if self.plugin.legacy_sort_active():
            self.update_actions()
            return
        if not self.plugin.sort_operation.acquire(blocking=False):
            self.status.setText('分拣监视正在处理视频；请稍后再试，或先停止监视。')
            return
        try:
            try:
                self.job = self.plugin.context.submit_background_task(title=title, runner=runner, payload=payload, **options)
            except (OSError, ValueError, RuntimeError) as error:
                self.status.setText(str(error))
                return
        finally:
            if self.job is None:
                self.plugin.sort_operation.release()
        self.got_result = False
        self.status.setText('已加入后台任务。关闭窗口不会中断操作。')
        self.job.progressChanged.connect(self._on_progress)
        self.job.completed.connect(self._on_result)
        self.job.failed.connect(self._on_error)
        self.job.finished.connect(self._on_finished)
        self.update_actions()

    def cancel(self):
        if self.job is not None:
            self.cancel_button.setEnabled(False)
            self.status.setText('正在停止，已处理的文件不会回退。')
            self.job.requestInterruption()

    def _on_progress(self, message, _percent):
        self.status.setText(message)

    def _on_result(self, result):
        self.got_result = True
        if 'entries' in result:
            self.result = result
            self.model.load(result['entries'])
            self.status.setToolTip('\n'.join(result['warnings']))
        else:
            self.model.apply_moves(result['updates'])
        self.status.setText(result['summary'])

    def _on_error(self, message):
        if not self.got_result:
            self.status.setText(message)

    def _on_finished(self):
        self.job = None
        self.plugin.sort_operation.release()
        self.update_actions()

    def open_preview_item(self, index):
        entry = self.model.entries[index.row()]
        path = entry.get('reference') if index.column() == 3 else entry.get('placed', entry['source'])
        if path and index.column() in (1, 3):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path))

    def open_table_menu(self, pos):
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        rows = [item.row() for item in self.table.selectionModel().selectedRows()]
        if index.row() not in rows:
            rows = [index.row()]
        menu = QtWidgets.QMenu(self.table)
        check = menu.addAction('勾选可处理项')
        uncheck = menu.addAction('取消勾选')
        entry = self.model.entries[index.row()]
        manual_move = None
        candidate_actions = {}
        if can_confirm_low_score(entry):
            menu.addSeparator()
            manual_move = menu.addAction('确认匹配并移动…')
            manual_move.setEnabled(not self.busy and not self.plugin.legacy_sort_active())
        candidates = ambiguous_candidates(entry)
        if candidates:
            menu.addSeparator()
            choices = menu.addMenu('选择目标任务并移动')
            choices.setToolTipsVisible(True)
            choices.setEnabled(not self.busy and not self.plugin.legacy_sort_active())
            for candidate in candidates:
                target = candidate['target']
                label = target['label'].replace('&', '&&')
                action = choices.addAction(f"{candidate['score']:.1%} · {label}")
                action.setToolTip(f"{target['target_dir']}\n参考图：{Path(candidate['reference']).name}")
                candidate_actions[action] = candidate
        selected = menu.exec(self.table.viewport().mapToGlobal(pos))
        if selected in (check, uncheck):
            self.model.set_checked(rows, selected is check)
        elif manual_move is not None and selected is manual_move:
            self.confirm_low_score_move(entry)
        elif selected in candidate_actions:
            candidate = candidate_actions[selected]
            self.confirm_manual_move(
                entry, candidate, f"已选定候选（{candidate['score']:.1%}，参考图：{Path(candidate['reference']).name}）。",
                target_dir=candidate['target']['target_dir'])
        menu.deleteLater()
