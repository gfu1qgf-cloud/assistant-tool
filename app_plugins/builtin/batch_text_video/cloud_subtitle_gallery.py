"""Browse imported captions with a preview drawn by the native compositor."""
from qt_compat import QtCore, QtGui, QtWidgets

from .cloud_subtitles import CATEGORIES, apply_template, catalog


class _RefreshSignals(QtCore.QObject):
    finished = QtCore.Signal(str)


class _Refresh(QtCore.QRunnable):
    def __init__(self, force):
        super().__init__()
        self.force, self.signals = force, _RefreshSignals()

    def run(self):
        from .cloud_subtitle_sync import refresh
        try:
            refresh(force=self.force)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            self.signals.finished.emit(str(error))
        else:
            self.signals.finished.emit('')


class CloudSubtitleGallery(QtWidgets.QDialog):
    def __init__(self, selected='', parent=None):
        super().__init__(parent)
        self.rows = catalog()
        self.selected = selected
        self.setWindowTitle('字幕云样式 · 原生')
        self.resize(860, 650)
        layout = QtWidgets.QVBoxLayout(self)
        toolbar = QtWidgets.QHBoxLayout()
        self.search = QtWidgets.QLineEdit(placeholderText='搜索名称或编号')
        self.category = QtWidgets.QComboBox()
        self.category.addItems(['全部样式', *CATEGORIES])
        self.refresh_button = QtWidgets.QPushButton('刷新')
        toolbar.addWidget(self.search, 1)
        toolbar.addWidget(self.category)
        toolbar.addWidget(self.refresh_button)
        layout.addLayout(toolbar)

        body = QtWidgets.QHBoxLayout()
        self.list = QtWidgets.QListWidget()
        self.preview = QtWidgets.QLabel('选中样式后预览')
        self.preview.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.preview.setFixedWidth(244)
        self.preview.setStyleSheet('background-color: #24344a; color: #e6ebf3;')
        body.addWidget(self.list, 1)
        body.addWidget(self.preview)
        layout.addLayout(body, 1)

        controls = QtWidgets.QHBoxLayout()
        self.status = QtWidgets.QLabel()
        self.preview_button = QtWidgets.QPushButton('预览')
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok |
                                             QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.apply_button = buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        self.apply_button.setText('应用')
        controls.addWidget(self.status, 1)
        controls.addWidget(self.preview_button)
        controls.addWidget(buttons)
        layout.addLayout(controls)

        self.search.textChanged.connect(self.filter)
        self.category.currentIndexChanged.connect(self.filter)
        self.list.currentItemChanged.connect(self.update_selection)
        self.list.itemDoubleClicked.connect(self.accept)
        self.preview_button.clicked.connect(self.load_preview)
        self.refresh_button.clicked.connect(lambda: self.refresh_catalog(True))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.filter()
        QtCore.QTimer.singleShot(0, self.refresh_catalog)

    def refresh_catalog(self, force=False):
        if self.refresh_button.isEnabled():
            self.refresh_button.setEnabled(False)
            worker = _Refresh(force)
            worker.signals.finished.connect(self.refresh_finished, QtCore.Qt.ConnectionType.QueuedConnection)
            QtCore.QThreadPool.globalInstance().start(worker)

    @QtCore.Slot(str)
    def refresh_finished(self, error):
        self.refresh_button.setEnabled(True)
        self.refresh_button.setToolTip(error)
        if not error:
            rows = catalog()
            if rows != self.rows:
                self.rows = rows
                self.filter()

    def current_code(self):
        item = self.list.currentItem()
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else ''

    def update_selection(self, *_args):
        code = self.current_code()
        self.preview_button.setEnabled(bool(code))
        self.apply_button.setEnabled(bool(code))
        self.preview.setText(code + ' · 点击预览' if code else '选中样式后预览')
        self.preview.setToolTip('')

    def filter(self, *_args):
        category = self.category.currentIndex()
        search = self.search.text().strip().casefold()
        selected = self.current_code() or self.selected
        self.list.clear()
        selection = None
        for row in self.rows.values():
            if category and row['category'] != CATEGORIES[category-1]:
                continue
            title = f"{row['id']} · {row['title']}"
            if search not in title.casefold():
                continue
            item = QtWidgets.QListWidgetItem(title)
            item.setToolTip(title + ('\n部分动效采用原生复现' if row.get('native_interpretation') else ''))
            item.setData(QtCore.Qt.ItemDataRole.UserRole, row['id'])
            self.list.addItem(item)
            if selected == row['id']:
                selection = item
        self.list.setCurrentItem(selection or self.list.item(0))
        self.status.setText(f'{self.list.count()} / {len(self.rows)} 款')
        self.update_selection()

    def load_preview(self):
        code = self.current_code()
        if not code:
            return
        from .caption_style_render import render_design
        from .captions import new_caption
        from .layers import normalize_layers
        try:
            layer = normalize_layers([apply_template(new_caption(), self.rows[code])])[0]
            layer['text'] = 'Chúa ban bình an cho con'
            image, _size = render_design(layer, 360, 640)
            self.preview.setPixmap(QtGui.QPixmap.fromImage(image).scaledToWidth(244,
                QtCore.Qt.TransformationMode.SmoothTransformation))
        except ValueError as error:
            self.preview.setText('预览失败')
            self.preview.setToolTip(str(error))

    def accept(self, *_args):
        code = self.current_code()
        if code:
            self.selected = code
            super().accept()
