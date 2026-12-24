"""Arrange dropped files before moving them to the selected task directories."""
from pathlib import Path
import re

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.TaskFileDrop import local_file_stamp, local_resource_source, validate_resource_filename


_SOURCE = QtCore.Qt.ItemDataRole.UserRole
_NAME = int(_SOURCE) + 1
_STAMP = int(_SOURCE) + 2
# The drop only adds paths to a preview. Never tell the drag source to delete.
_COPY = QtCore.Qt.DropAction.CopyAction


def _filename_key(name):
    return tuple(int(part) if index % 2 else part
                 for index, part in enumerate(re.split(r"([0-9]+)", name.casefold())))


class ResourceList(QtWidgets.QListWidget):
    files_dropped = QtCore.Signal(list)

    def __init__(self, parent):
        super().__init__(parent)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(QtCore.Qt.DropAction.MoveAction)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setTextElideMode(QtCore.Qt.TextElideMode.ElideMiddle)

    def _external(self, event):
        return event.source() is not self and event.mimeData().hasUrls()

    def dragEnterEvent(self, event):
        if not self._external(event):
            super().dragEnterEvent(event)
        elif event.possibleActions() & _COPY:
            event.setDropAction(_COPY)
            event.accept()

    def dragMoveEvent(self, event):
        if not self._external(event):
            super().dragMoveEvent(event)
        elif event.possibleActions() & _COPY:
            event.setDropAction(_COPY)
            event.accept()

    def dropEvent(self, event):
        if not self._external(event):
            super().dropEvent(event)
            return
        if event.possibleActions() & _COPY:
            self.files_dropped.emit([url.toLocalFile() for url in event.mimeData().urls()])
            event.setDropAction(_COPY)
            event.accept()


class LocalResourceAssignmentDialog(QtWidgets.QDialog):
    def __init__(self, targets, parent=None):
        super().__init__(parent)
        self.targets = list(targets)
        self._descending = False
        self.setWindowTitle("分配本地资源")
        self.resize(800, 490)
        layout = QtWidgets.QVBoxLayout(self)
        intro = WrappedHint(
            "把文件拖进下方列表。按列表顺序，每个选中任务分一份；拖动条目可调整顺序。\n"
            "确认后移动原文件，源目录不留副本；同名自动加编号，压缩包原样移动。"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        actions = QtWidgets.QHBoxLayout()
        self.find = QtWidgets.QLineEdit(placeholderText="查找文件名或路径…")
        actions.addWidget(self.find, 1)

        def action(title, callback):
            button = QtWidgets.QPushButton(title, self)
            button.setAutoDefault(False)
            actions.addWidget(button)
            button.clicked.connect(callback)
            return button

        action("添加文件…", self._pick)
        self.sort_button = action("文件名 ↑", self._sort)
        self.sort_button.setToolTip("按文件名排序（图2 排在图10前）；再次点击反向排序")
        self.rename_button = action("改分配名…", self._rename)
        self.replace_button = action("替换文件…", self._replace)
        self.remove_button = action("移除所选", self._remove)
        layout.addLayout(actions)

        self.list = ResourceList(self)
        layout.addWidget(self.list, 1)
        self.status = WrappedHint()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.feedback = WrappedHint()
        self.feedback.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        layout.addWidget(self.feedback)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.confirm = buttons.addButton("移动到任务目录", QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        self.confirm.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.list.files_dropped.connect(self.add_files)
        self.list.itemSelectionChanged.connect(self._selection_changed)
        self.list.itemDoubleClicked.connect(self._show_source)
        self.list.model().rowsMoved.connect(self._refresh_rows)
        self.find.textChanged.connect(self._refresh_rows)
        remove_shortcut = QtGui.QShortcut(QtGui.QKeySequence("Delete"), self.list)
        remove_shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
        remove_shortcut.activated.connect(self._remove)
        self._refresh_rows()

    def _items(self):
        return [self.list.item(i) for i in range(self.list.count())]

    def _selection_changed(self):
        count = len(self.list.selectedItems())
        self.rename_button.setEnabled(count == 1)
        self.replace_button.setEnabled(count == 1)
        self.remove_button.setEnabled(count > 0)

    def _refresh_rows(self, *_):
        items = self._items()
        query = self.find.text().strip().casefold()
        self.list.setDragEnabled(not query)
        visible = 0
        for i, item in enumerate(items):
            source, name = item.data(_SOURCE), item.data(_NAME)
            label = self.targets[i]["label"] if i < len(self.targets) else "未分配（文件多于任务）"
            item.setText(f"{name}    →    {label}")
            item.setToolTip(f"{source}\n分配到：{label}\n双击打开源文件所在文件夹")
            show = not query or query in source.casefold() or query in name.casefold()
            if not show and item.isSelected():
                item.setSelected(False)
            item.setHidden(not show)
            visible += show
        pending = len(self.targets) - len(items)
        count = min(len(items), len(self.targets))
        status = f"{len(items)} 个文件 / {len(self.targets)} 个任务 · 将分配 {count} 项"
        if pending > 0:
            status += f" · {pending} 个任务不会改动"
        elif pending < 0:
            status += f" · {-pending} 个多余文件不会处理"
        if query:
            status += f" · 显示 {visible} 项（筛选不改变分配；清空后可拖动排序）"
        self.status.setText(status)
        self.confirm.setEnabled(count > 0)
        self._selection_changed()

    def show_feedback(self, text):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def _pick(self):
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(self, "添加本地资源")
        if files:
            self.add_files(files)

    def add_files(self, paths):
        seen = {item.data(_SOURCE).casefold() for item in self._items()}
        rejected = duplicated = 0
        for value in paths:
            try:
                source, _ = local_resource_source(value)
                source = source.resolve(strict=True)
                validate_resource_filename(source.name)
                stamp = local_file_stamp(source)
            except (OSError, ValueError, RuntimeError):
                rejected += 1
                continue
            if str(source).casefold() in seen:
                duplicated += 1
                continue
            seen.add(str(source).casefold())
            item = QtWidgets.QListWidgetItem()
            item.setData(_SOURCE, str(source))
            item.setData(_NAME, source.name)
            item.setData(_STAMP, stamp)
            self.list.addItem(item)
        notice = []
        if rejected:
            notice.append(f"已略过 {rejected} 项：不是可用的本地普通文件")
        if duplicated:
            notice.append(f"已略过 {duplicated} 个重复文件")
        self.show_feedback("；".join(notice))
        self._refresh_rows()

    def _sort(self):
        items = self._items()
        selected = [item for item in items if item.isSelected()]
        ordered = sorted(items, key=lambda item: _filename_key(item.data(_NAME)), reverse=self._descending)
        with QtCore.QSignalBlocker(self.list):
            for i in reversed(range(len(items))):
                self.list.takeItem(i)
            for item in ordered:
                self.list.addItem(item)
            for item in selected:
                item.setSelected(True)
        self._descending = not self._descending
        self.sort_button.setText("文件名 ↓" if self._descending else "文件名 ↑")
        self._refresh_rows()

    def _remove(self):
        for row in sorted((self.list.row(item) for item in self.list.selectedItems()), reverse=True):
            self.list.takeItem(row)
        self.show_feedback("")
        self._refresh_rows()

    def _rename(self):
        items = self.list.selectedItems()
        if len(items) != 1:
            return
        item = items[0]
        name, ok = QtWidgets.QInputDialog.getText(self, "改分配名", "目标文件名（含扩展名）：", text=item.data(_NAME))
        if ok:
            try:
                item.setData(_NAME, validate_resource_filename(name))
            except ValueError as error:
                self.show_feedback(str(error))
                return
            self.show_feedback("")
            self._refresh_rows()

    def _replace(self):
        items = self.list.selectedItems()
        if len(items) != 1:
            return
        item = items[0]
        value, _ = QtWidgets.QFileDialog.getOpenFileName(self, "替换源文件", item.data(_SOURCE))
        if not value:
            return
        try:
            source, _ = local_resource_source(value)
            source = source.resolve(strict=True)
            name = validate_resource_filename(source.name)
            stamp = local_file_stamp(source)
            if any(other is not item and other.data(_SOURCE).casefold() == str(source).casefold()
                   for other in self._items()):
                raise ValueError("这个文件已在列表里。")
        except (OSError, ValueError, RuntimeError) as error:
            self.show_feedback(str(error))
            return
        item.setData(_SOURCE, str(source))
        item.setData(_NAME, name)
        item.setData(_STAMP, stamp)
        self.show_feedback("")
        self._refresh_rows()

    def _show_source(self, item):
        folder = Path(item.data(_SOURCE)).parent
        if not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder))):
            self.show_feedback(f"无法打开源文件所在文件夹：{folder}")

    def assignment_payload(self):
        items = self._items()
        return {
            "assignments": [{**target, "source": item.data(_SOURCE), "output_name": item.data(_NAME),
                             "source_stamp": item.data(_STAMP)}
                            for target, item in zip(self.targets, items)],
            "unassigned_tasks": max(0, len(self.targets) - len(items)),
            "extra_files": max(0, len(items) - len(self.targets)),
        }
