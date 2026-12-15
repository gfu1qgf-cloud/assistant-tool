"""The subtitle engine's complete live catalog, with on-demand Skia previews."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from qt_compat import QtCore, QtGui, QtWidgets

from .cloud_subtitles import CATEGORIES, cached_catalog, refresh_catalog


_SAMPLE = ('1\n00:00:00,050 --> 00:00:02,450\nChúa ban bình an cho con\n\n'
           '2\n00:00:02,500 --> 00:00:04,950\nÁnh sáng và niềm hy vọng\n')


class _Result(QtCore.QObject):
    finished = QtCore.Signal(object, str)


class _Work(QtCore.QRunnable):
    def __init__(self, work, finished):
        super().__init__()
        self.work, self.result = work, _Result()
        self.result.finished.connect(finished, QtCore.Qt.ConnectionType.QueuedConnection)

    @QtCore.Slot()
    def run(self):
        try:
            value = self.work()
        except Exception as error:
            self.result.finished.emit(None, str(error))
        else:
            self.result.finished.emit(value, '')


def _preview(client, code):
    client.cache.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='subtitle-sample-', dir=client.cache) as directory:
        root = Path(directory)
        srt, png = root / 'sample.srt', root / 'sample.png'
        srt.write_text(_SAMPLE, encoding='utf-8')
        args = client.args(code, srt, 360, 640, 25, 5, 5)
        result = subprocess.run([*args, '--probe-frame', '2.1', '--probe-out', str(png)],
            cwd=client.root, env=client.environment(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=45, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise ValueError(result.stderr.decode('utf-8', errors='replace')[:500])
        return code, png.read_bytes()


class CloudSubtitleGallery(QtWidgets.QDialog):
    def __init__(self, client, selected='', parent=None):
        super().__init__(parent)
        self.client, self.selected = client, selected
        self.rows = cached_catalog(client)
        self.setWindowTitle('字幕云样式')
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

        self.refresh_button.clicked.connect(self.reload)
        self.preview_button.clicked.connect(self.load_preview)
        self.search.textChanged.connect(self.filter)
        self.category.currentIndexChanged.connect(self.filter)
        self.list.currentItemChanged.connect(self.update_buttons)
        self.list.itemDoubleClicked.connect(self.accept)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._preview_pending = False
        self.filter()
        QtCore.QTimer.singleShot(0, self.reload)

    def current_code(self):
        item = self.list.currentItem()
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else ''

    def update_buttons(self, *_args):
        code = self.current_code()
        self.preview_button.setEnabled(bool(code) and not self._preview_pending)
        self.apply_button.setEnabled(bool(code))
        if self.preview.property('styleCode') != code:
            self.preview.clear()
            self.preview.setText(code + ' · 点击预览' if code else '选中样式后预览')

    def filter(self, *_args):
        category = self.category.currentIndex()
        search = self.search.text().strip().casefold()
        selected = self.current_code() or self.selected
        self.list.clear()
        selection = None
        for row in self.rows:
            if category and row['category'] != CATEGORIES[category-1]:
                continue
            title = f"{row['id']} · {row['title']}"
            if search not in title.casefold():
                continue
            item = QtWidgets.QListWidgetItem(title)
            item.setToolTip(title)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, row['id'])
            self.list.addItem(item)
            if selected == row['id']:
                selection = item
        self.list.setCurrentItem(selection or self.list.item(0))
        self.status.setText(f'{self.list.count()} / {len(self.rows)} 款')
        self.update_buttons()

    def reload(self):
        if self.refresh_button.isEnabled():
            self.refresh_button.setEnabled(False)
            self.status.setText('正在刷新样式…')
            client = self.client
            QtCore.QThreadPool.globalInstance().start(_Work(lambda: refresh_catalog(client), self.catalog_ready))

    @QtCore.Slot(object, str)
    def catalog_ready(self, rows, error):
        self.refresh_button.setEnabled(True)
        if error:
            self.status.setText('刷新失败 · 显示本机目录' if self.rows else '样式目录无法读取')
            self.status.setToolTip(error)
            return
        self.status.setToolTip('')
        self.rows = rows
        self.filter()

    def load_preview(self):
        code = self.current_code()
        if not code or self._preview_pending:
            return
        self._preview_pending = True
        self.preview.setText('正在渲染预览…')
        self.preview_button.setEnabled(False)
        client = self.client
        QtCore.QThreadPool.globalInstance().start(_Work(lambda: _preview(client, code), self.preview_ready))

    @QtCore.Slot(object, str)
    def preview_ready(self, result, error):
        self._preview_pending = False
        self.update_buttons()
        if error:
            self.preview.setText('预览失败')
            self.preview.setToolTip(error)
            return
        code, data = result
        if code == self.current_code():
            image = QtGui.QImage.fromData(data, 'PNG')
            self.preview.setPixmap(QtGui.QPixmap.fromImage(image).scaledToWidth(244,
                QtCore.Qt.TransformationMode.SmoothTransformation))
            self.preview.setProperty('styleCode', code)
            self.preview.setToolTip('')

    def accept(self, *_args):
        code = self.current_code()
        if code:
            self.selected = code
            super().accept()
