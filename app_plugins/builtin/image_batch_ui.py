"""Inventory window for safe batch conversion and local review."""
from collections import Counter
from pathlib import Path

from PIL import Image
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.BackgroundTasks import directory_resource
from .image_batch_ops import FORMATS, preview_bytes, run_image_batch

LABELS = {'converted': '已转换', 'suspect': '待审核', 'unchecked': '未触发',
          'black': '确认有黑字', 'clear': '已标无黑字', 'error': '处理失败', 'skipped': '未处理'}


class ResultsModel(QtCore.QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []

    def replace(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else 4

    def headerData(self, section, orientation, role):
        if role == QtCore.Qt.ItemDataRole.DisplayRole and orientation == QtCore.Qt.Orientation.Horizontal:
            return ('状态', '图片', '源文件格式', '说明')[section]
        return None

    def data(self, index, role):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return (LABELS[row['status']], Path(row['path']).name, row.get('actual') or '—',
                    row.get('detail') or '')[index.column()]
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return '\n'.join(value for value in (row['path'], row.get('output'), row.get('detail')) if value)
        return None


class Preview(QtWidgets.QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setMinimumWidth(230)
        self.image, self.boxes = QtGui.QImage(), []
        self.hint = '选择一张图片预览'

    def set_result(self, image=None, boxes=(), hint='选择一张图片预览'):
        self.image, self.boxes = image if image is not None else QtGui.QImage(), boxes
        self.hint = hint
        self.update()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), self.palette().color(QtGui.QPalette.ColorRole.Base))
        target = QtCore.QRectF(self.rect()).adjusted(8, 8, -8, -8)
        if self.image.isNull():
            painter.setPen(self.palette().color(QtGui.QPalette.ColorRole.Text))
            painter.drawText(target, int(QtCore.Qt.AlignmentFlag.AlignCenter), self.hint)
            return
        size = QtCore.QSizeF(self.image.size())
        size.scale(target.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio)
        rect = QtCore.QRectF(QtCore.QPointF(), size)
        rect.moveCenter(target.center())
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(rect, self.image)
        for l, t, r, b in self.boxes:
            box = QtCore.QRectF(rect.x()+rect.width()*l, rect.y()+rect.height()*t,
                                rect.width()*(r-l), rect.height()*(b-t))
            painter.setPen(QtGui.QPen(QtGui.QColor('#221410'), 4))
            painter.drawRect(box)
            painter.setPen(QtGui.QPen(QtGui.QColor('#ff6542'), 2))
            painter.drawRect(box)


class _PreviewSignals(QtCore.QObject):
    ready = QtCore.pyqtSignal(str, bytes)


class _PreviewWorker(QtCore.QRunnable):
    def __init__(self, path):
        super().__init__()
        self.path = path
        self.signals = _PreviewSignals()

    def run(self):
        try:
            result = preview_bytes(self.path)
        except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
            result = b''
        self.signals.ready.emit(self.path, result)


class ImageBatchDialog(QtWidgets.QDialog):
    def __init__(self, context, parent=None):
        super().__init__(parent)
        self.context, self.job, self.preview_worker = context, None, None
        self.job_mode = ''
        self.last_output = ''
        self.results = {'convert': None, 'audit': None}
        self.review_cache = {}
        self.preview_path = ''
        self.setWindowTitle('图片转换与黑字审核')
        self.resize(1060, 690)
        self.setAcceptDrops(True)
        outer = QtWidgets.QVBoxLayout(self)

        files = QtWidgets.QHBoxLayout()
        for text, callback in (('添加文件夹…', self.add_folder), ('添加图片…', self.add_files),
                               ('移除所选', self.remove_inputs)):
            button = QtWidgets.QPushButton(text, self)
            button.clicked.connect(callback)
            files.addWidget(button)
        self.recursive = QtWidgets.QCheckBox('包含子文件夹', self)
        self.recursive.setChecked(True)
        files.addWidget(self.recursive)
        files.addStretch()
        outer.addLayout(files)
        self.sources = QtWidgets.QListWidget(self)
        self.sources.setMaximumHeight(82)
        self.sources.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.sources.setToolTip('也可以把图片或文件夹拖到窗口。文件类型按实际内容识别。')
        outer.addWidget(self.sources)

        self.tabs = QtWidgets.QTabWidget(self)
        outer.addWidget(self.tabs)
        convert = QtWidgets.QWidget(self.tabs)
        config = QtWidgets.QVBoxLayout(convert)
        line = QtWidgets.QHBoxLayout()
        self.format = QtWidgets.QComboBox(convert)
        for key, label in (('JPEG', 'JPG'), ('PNG', 'PNG'), ('WEBP', 'WebP')):
            self.format.addItem(label, key)
        line.addWidget(QtWidgets.QLabel('输出格式'))
        line.addWidget(self.format)
        self.output = QtWidgets.QLineEdit(convert)
        self.output.setPlaceholderText('不选则保存到「已转换图片」')
        line.addWidget(self.output, 1)
        choose = QtWidgets.QPushButton('选择输出目录…', convert)
        choose.clicked.connect(self.pick_output)
        line.addWidget(choose)
        config.addLayout(line)
        actions = QtWidgets.QHBoxLayout()
        self.first_frame = QtWidgets.QCheckBox('动画／多页图片只转换首帧', convert)
        self.first_frame.setToolTip('不勾选则列为未处理，不会静默丢失后续帧。')
        actions.addWidget(self.first_frame)
        actions.addStretch()
        self.convert_button = QtWidgets.QPushButton('开始批量转换', convert)
        self.convert_button.clicked.connect(lambda: self.start('convert'))
        actions.addWidget(self.convert_button)
        config.addLayout(actions)
        self.tabs.addTab(convert, '格式转换')

        audit = QtWidgets.QWidget(self.tabs)
        row = QtWidgets.QHBoxLayout(audit)
        self.sensitive = QtWidgets.QCheckBox('更敏感（小字／浅黑字，误报可能增加）', audit)
        row.addWidget(self.sensitive)
        row.addStretch()
        self.audit_button = QtWidgets.QPushButton('筛查疑似黑字', audit)
        self.audit_button.clicked.connect(lambda: self.start('audit'))
        row.addWidget(self.audit_button)
        self.tabs.addTab(audit, '黑字审核')
        self.tabs.currentChanged.connect(self.change_tab)

        controls = QtWidgets.QHBoxLayout()
        self.filter = QtWidgets.QComboBox(self)
        for label, value in (('只看待审核', 'suspect'), ('全部图片', 'all'), ('确认有黑字', 'black'),
                             ('已标无黑字', 'clear'), ('处理失败或未处理', 'problem')):
            self.filter.addItem(label, value)
        self.filter.currentIndexChanged.connect(self.refresh_rows)
        controls.addWidget(self.filter)
        self.mark_black = QtWidgets.QPushButton('确认有黑字', self)
        self.mark_clear = QtWidgets.QPushButton('标为无黑字', self)
        self.undo_mark = QtWidgets.QPushButton('撤销标记', self)
        for button, state in ((self.mark_black, 'black'), (self.mark_clear, 'clear'), (self.undo_mark, None)):
            button.clicked.connect(lambda _checked=False, value=state: self.mark(value))
            controls.addWidget(button)
        controls.addStretch()
        self.open_source = QtWidgets.QPushButton('打开原图所在目录', self)
        self.open_source.clicked.connect(self.open_source_folder)
        controls.addWidget(self.open_source)
        self.open_result = QtWidgets.QPushButton('打开输出目录', self)
        self.open_result.clicked.connect(self.open_output)
        controls.addWidget(self.open_result)
        outer.addLayout(controls)

        split = QtWidgets.QSplitter(self)
        self.table = QtWidgets.QTableView(split)
        self.model = ResultsModel(self.table)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        self.table.setColumnWidth(0, 100)
        self.table.setColumnWidth(1, 225)
        self.table.setColumnWidth(2, 92)
        self.table.doubleClicked.connect(self.open_converted)
        self.preview = Preview(split)
        split.addWidget(self.table)
        split.addWidget(self.preview)
        split.setSizes([560, 470])
        outer.addWidget(split, 1)
        self.table.selectionModel().currentRowChanged.connect(self.preview_selection)
        self.preview_timer = QtCore.QTimer(self)
        self.preview_timer.setSingleShot(True)
        self.preview_timer.setInterval(85)
        self.preview_timer.timeout.connect(self.load_preview)
        self.preview_loaded = ''

        bottom = QtWidgets.QHBoxLayout()
        self.status = WrappedHint(self)
        self.status.setWordWrap(True)
        bottom.addWidget(self.status, 1)
        self.stop_button = QtWidgets.QPushButton('取消后台任务', self)
        self.stop_button.clicked.connect(self.stop)
        bottom.addWidget(self.stop_button)
        outer.addLayout(bottom)
        self.change_tab()

    def mode(self):
        return 'audit' if self.tabs.currentIndex() == 1 else 'convert'

    def source_paths(self):
        return [self.sources.item(i).text() for i in range(self.sources.count())]

    def add_paths(self, paths):
        known = {str(Path(path).resolve()).casefold() for path in self.source_paths()}
        for path in paths:
            resolved = str(Path(path).expanduser().resolve())
            if resolved.casefold() not in known:
                self.sources.addItem(resolved)
                known.add(resolved.casefold())
        self.sync_controls()

    def add_files(self):
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(self, '选择输入图片', '', '所有文件 (*)')
        self.add_paths(files)

    def add_folder(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, '选择图片所在目录')
        if path:
            self.add_paths([path])

    def pick_output(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, '选择转换副本的输出目录')
        if path:
            self.output.setText(path)

    def remove_inputs(self):
        for item in self.sources.selectedItems():
            self.sources.takeItem(self.sources.row(item))
        self.sync_controls()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.add_paths(url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile())
        event.acceptProposedAction()

    def start(self, mode):
        inputs = self.source_paths()
        if self.job is not None or not inputs:
            return
        payload = {'mode': mode, 'inputs': inputs, 'recursive': self.recursive.isChecked()}
        resources = ()
        try:
            if mode == 'convert':
                first = Path(inputs[0])
                base = first if first.is_dir() else first.parent
                written = self.output.text().strip()
                if written and not Path(written).is_absolute():
                    raise ValueError('输出目录必须是本地绝对路径，也可以直接点「选择输出目录」。')
                destination = Path(written) if written else base / '已转换图片'
                payload.update(output=str(destination.resolve()), format=self.format.currentData(),
                               first_frame=self.first_frame.isChecked())
                resources = (directory_resource(destination),)
            else:
                payload['sensitive'] = self.sensitive.isChecked()
            self.job = self.context.submit_background_task(
                title='图片格式转换' if mode == 'convert' else '图片黑字初筛',
                runner=run_image_batch, payload=payload, kind='cpu', resources=resources)
            self.job_mode = mode
            if mode == 'convert':
                self.last_output = payload['output']
            self.job.progressChanged.connect(self.progress)
            self.job.completed.connect(self.completed)
            self.job.failed.connect(self.failed)
            self.job.finished.connect(self.finished)
            self.status.setText('已提交后台；关闭此窗口不会取消。')
            self.sync_controls()
        except Exception as error:
            self.status.setText(str(error))

    def progress(self, message, percent):
        self.status.setText(f'{message} · {percent}%' if percent is not None else message)

    def failed(self, error):
        self.status.setText('处理失败：' + str(error))

    def finished(self):
        job = self.job
        self.job = None
        self.sync_controls()
        if job.manager.get(job.task_id).get('status') == 'canceled':
            self.status.setText('已取消；已写入的转换副本保留，原图未修改。'
                                if self.job_mode == 'convert' else '已取消黑字初筛；未修改原图。')

    def stop(self):
        if self.job is not None:
            self.job.requestInterruption()

    def completed(self, result):
        mode = result['mode']
        if mode == 'audit':
            for row in result['rows']:
                row['initial'] = row['status']
                current = self.review_cache.get(row['path'])
                if current and current[0] == row.get('stamp') and row['status'] in {'suspect', 'unchecked'}:
                    row['status'] = current[1]
        self.results[mode] = result
        if mode == self.mode():
            self.refresh_rows()
        else:
            self.status.setText('后台处理完成；切换到对应标签可查看结果。')

    def change_tab(self, *_args):
        audit = self.mode() == 'audit'
        for control in (self.filter, self.mark_black, self.mark_clear, self.undo_mark):
            control.setVisible(audit)
        self.open_result.setVisible(not audit)
        self.refresh_rows()

    def refresh_rows(self, *_args, selected=0):
        mode = self.mode()
        result = self.results[mode]
        rows = result['rows'] if result else []
        chosen = self.filter.currentData() if mode == 'audit' else 'all'
        shown = rows if chosen == 'all' else [row for row in rows if (
            row['status'] == chosen if chosen != 'problem' else row['status'] in {'error', 'skipped'})]
        self.model.replace(shown)
        self.preview_loaded = ''
        if shown:
            index = self.model.index(min(max(0, selected), len(shown)-1), 1)
            self.table.setCurrentIndex(index)
            self.table.selectRow(index.row())
        self.preview_selection()
        self.update_summary()

    def update_summary(self):
        mode = self.mode()
        if self.job is not None and self.job.isRunning():
            return
        result = self.results[mode]
        if not result:
            self.status.setText('添加图片或文件夹；也可以直接拖进来。'
                                if mode == 'convert' else '只筛查疑似黑字，不等同于 OCR；未触发不代表通过。')
            return
        statuses = Counter(row['status'] for row in result['rows'])
        labels = ' · '.join(f'{LABELS[k]} {statuses[k]}' for k in LABELS if statuses[k])
        self.status.setText(f"扫描 {result['scanned']:,} 个文件 · 图片结果 {len(result['rows']):,}"
                            + (' · '+labels if labels else ' · 未发现可处理图片'))

    def selected_row(self):
        index = self.table.currentIndex()
        return self.model.rows[index.row()] if index.isValid() and 0 <= index.row() < len(self.model.rows) else None

    def sync_controls(self):
        row = self.selected_row()
        eligible = bool(row and row['status'] in {'suspect', 'unchecked', 'clear', 'black'})
        self.mark_black.setEnabled(eligible and row['status'] != 'black')
        self.mark_clear.setEnabled(eligible and row['status'] != 'clear')
        self.undo_mark.setEnabled(eligible and row['status'] in {'clear', 'black'})
        self.open_source.setEnabled(row is not None)
        self.open_result.setEnabled(bool(self.last_output))
        enabled = self.job is None and self.sources.count() > 0
        self.convert_button.setEnabled(enabled)
        self.audit_button.setEnabled(enabled)
        self.stop_button.setEnabled(self.job is not None)

    def mark(self, state):
        row = self.selected_row()
        if not row or row['status'] not in {'suspect', 'unchecked', 'clear', 'black'}:
            return
        position = self.table.currentIndex().row()
        if state is None:
            row['status'] = row['initial']
            self.review_cache.pop(row['path'], None)
        else:
            row['status'] = state
            self.review_cache[row['path']] = (row.get('stamp'), state)
        self.refresh_rows(selected=position)

    def preview_selection(self, *_args):
        row = self.selected_row()
        self.preview_path = (row.get('output') or row['path']) if row else ''
        if row and self.preview_path != self.preview_loaded:
            self.preview.set_result(hint='正在加载缩略图…')
            self.preview_timer.start()
        elif not row:
            self.preview.set_result()
        self.sync_controls()

    def load_preview(self):
        if not self.preview_path or self.preview_path == self.preview_loaded or self.preview_worker is not None:
            return
        self.preview_worker = _PreviewWorker(self.preview_path)
        self.preview_worker.signals.ready.connect(self.preview_finished)
        QtCore.QThreadPool.globalInstance().start(self.preview_worker)

    def preview_finished(self, path, raw):
        self.preview_worker = None
        if path == self.preview_path:
            row = self.selected_row()
            self.preview_loaded = path
            image = QtGui.QImage.fromData(raw) if raw else QtGui.QImage()
            self.preview.set_result(image, row.get('boxes', ()) if row else (), '不能预览此图片')
        elif self.preview_path:
            self.preview_timer.start()

    def open_converted(self, *_args):
        row = self.selected_row()
        if self.mode() == 'convert' and row and row.get('output'):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(row['output']))

    def open_source_folder(self):
        row = self.selected_row()
        if row:
            # The original can have any extension. Never execute it through
            # its registered shell handler just because image decoding worked.
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(Path(row['path']).parent)))

    def open_output(self):
        if self.last_output:
            if Path(self.last_output).is_dir():
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(self.last_output))
            else:
                self.status.setText('还没有创建输出目录。')
