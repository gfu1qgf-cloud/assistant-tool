"""Choose a neighbouring image and copy its original file from the video pane."""
from collections import deque
from pathlib import Path
import re

from qt_compat import QtCore, QtGui, QtWidgets


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".jfif", ".webp", ".bmp", ".gif",
                  ".tif", ".tiff", ".heic", ".avif"}


def _natural_name(path):
    return [int(part) if part.isdigit() else part.casefold()
            for part in re.split(r"(\d+)", path.name)]


class PreviewImages(QtWidgets.QWidget):
    """Local, per-directory selection; no model, network, cache or media edits."""
    def __init__(self, player, parent=None):
        super().__init__(parent)
        self.directory = None
        self._selections = {}
        self._origin = self._pressed_path = None
        self._pending_icons = deque()
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        header = QtWidgets.QHBoxLayout()
        self.hint = QtWidgets.QLabel("选择图片后，拖动视频画面即可拖出", self)
        header.addWidget(self.hint, 1)
        refresh = QtWidgets.QToolButton(self)
        refresh.setIcon(self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_BrowserReload))
        refresh.setToolTip("刷新当前视频目录中的图片")
        refresh.clicked.connect(self.refresh)
        header.addWidget(refresh)
        layout.addLayout(header)
        self.images = QtWidgets.QListWidget(self)
        self.images.setViewMode(QtWidgets.QListView.ViewMode.IconMode)
        self.images.setFlow(QtWidgets.QListView.Flow.LeftToRight)
        self.images.setWrapping(False)
        self.images.setMovement(QtWidgets.QListView.Movement.Static)
        self.images.setResizeMode(QtWidgets.QListView.ResizeMode.Adjust)
        self.images.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.images.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.images.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.images.setIconSize(QtCore.QSize(64, 48))
        self.images.setGridSize(QtCore.QSize(88, 72))
        self.images.setSpacing(2)
        self.images.setWordWrap(False)
        self.images.setTextElideMode(QtCore.Qt.TextElideMode.ElideMiddle)
        self.images.setUniformItemSizes(True)
        self.images.setStyleSheet(
            "QListWidget::item { border:2px solid transparent; border-radius:4px; }"
            "QListWidget::item:selected { border-color:#70a5ff; background:#24466e; color:white; }"
        )
        self.images.setFixedHeight(96)
        self.images.setToolTip("单击选择原图，再从下方视频画面拖到其他软件；只提供复制，不移动原文件。")
        self.images.currentItemChanged.connect(self._selected)
        layout.addWidget(self.images)
        self.watcher = QtCore.QFileSystemWatcher(self)
        self._refresh_timer = QtCore.QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(150)
        self._refresh_timer.timeout.connect(self.refresh)
        self.watcher.directoryChanged.connect(lambda _path: self._refresh_timer.start())
        self._icon_timer = QtCore.QTimer(self)
        self._icon_timer.timeout.connect(self._next_icon)
        # Both Qt decoder views and the empty-frame placeholder receive mouse
        # events. Do not install on the transport or on the editing timeline.
        for widget in [player, *player.findChildren(QtWidgets.QWidget)]:
            widget.installEventFilter(self)
        self.hide()

    def set_source(self, source):
        directory = Path(source).absolute().parent if source else None
        if directory == self.directory:
            return
        self.clear()
        self.directory = directory
        if directory is not None:
            if directory.is_dir():
                self.watcher.addPath(str(directory))
            self.refresh()

    def clear(self):
        self._origin = self._pressed_path = None
        self._refresh_timer.stop()
        self._icon_timer.stop()
        self._pending_icons.clear()
        if self.watcher.directories():
            self.watcher.removePaths(self.watcher.directories())
        self.directory = None
        self.images.clear()
        self.hide()

    def refresh(self, _checked=False):
        self._origin = self._pressed_path = None
        self._icon_timer.stop()
        self._pending_icons.clear()
        directory = self.directory
        try:
            paths = sorted((path for path in directory.iterdir()
                            if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file()),
                           key=_natural_name) if directory is not None else []
        except OSError:
            paths = []
        previous = self._selections.get(directory)
        with QtCore.QSignalBlocker(self.images):
            self.images.clear()
            selected = 0
            placeholder = self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_FileIcon)
            for index, path in enumerate(paths):
                item = QtWidgets.QListWidgetItem(placeholder, path.name, self.images)
                item.setData(QtCore.Qt.ItemDataRole.UserRole, str(path))
                item.setToolTip(str(path))
                self._pending_icons.append((item, path))
                if str(path) == previous:
                    selected = index
            if paths:
                self.images.setCurrentRow(selected)
        self._selected(self.images.currentItem())
        self.hint.setText(f"目录图片 {len(paths)} 张 · 选图后拖动视频画面")
        self.setVisible(bool(paths))
        if self._pending_icons:
            self._icon_timer.start(0)

    def _selected(self, current, _previous=None):
        self._origin = self._pressed_path = None
        if current is not None and self.directory is not None:
            self._selections[self.directory] = current.data(QtCore.Qt.ItemDataRole.UserRole)
            self.setToolTip("当前拖出图片：" + current.data(QtCore.Qt.ItemDataRole.UserRole))

    def _next_icon(self):
        if not self._pending_icons:
            self._icon_timer.stop()
            return
        item, path = self._pending_icons.popleft()
        reader = QtGui.QImageReader(str(path))
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isValid():
            reader.setScaledSize(size.scaled(128, 96, QtCore.Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
        if not image.isNull():
            item.setIcon(QtGui.QIcon(QtGui.QPixmap.fromImage(image)))

    def selected_path(self):
        item = self.images.currentItem()
        if item is None:
            return None
        path = Path(item.data(QtCore.Qt.ItemDataRole.UserRole))
        try:
            return path if path.is_file() else None
        except OSError:
            return None

    def _start_drag(self, path):
        try:
            available = path is not None and path.is_file()
        except OSError:
            available = False
        if not available:
            return
        mime = QtCore.QMimeData()
        mime.setUrls([QtCore.QUrl.fromLocalFile(str(path))])
        drag = QtGui.QDrag(self)
        drag.setMimeData(mime)
        item = self.images.currentItem()
        if item is not None:
            drag.setPixmap(item.icon().pixmap(96, 72))
        drag.exec(QtCore.Qt.DropAction.CopyAction, QtCore.Qt.DropAction.CopyAction)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QtCore.QEvent.Type.MouseButtonPress:
            self._origin = self._pressed_path = None
            if event.button() == QtCore.Qt.MouseButton.LeftButton:
                path = self.selected_path()
                if path is not None:
                    self._origin = event.globalPosition().toPoint()
                    self._pressed_path = path
                    return True
        elif kind == QtCore.QEvent.Type.MouseMove and self._origin is not None:
            if not event.buttons() & QtCore.Qt.MouseButton.LeftButton:
                self._origin = self._pressed_path = None
            elif (event.globalPosition().toPoint()-self._origin).manhattanLength() >= QtWidgets.QApplication.startDragDistance():
                path = self._pressed_path
                self._origin = self._pressed_path = None
                self._start_drag(path)
                return True
        elif kind in (QtCore.QEvent.Type.MouseButtonRelease, QtCore.QEvent.Type.UngrabMouse,
                      QtCore.QEvent.Type.Hide):
            self._origin = self._pressed_path = None
        return super().eventFilter(watched, event)
