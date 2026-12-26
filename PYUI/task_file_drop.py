"""Row-specific external file drop; never changes the task table selection."""
import hashlib
import json
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets, is_qobject_deleted
from model.BackgroundTasks import directory_resource, directory_tree_resource
from model.TaskFileDrop import KEEP_ARCHIVE_FOLDERS_KEY, run_task_file_drop, task_drop_directory


class _RowDropHighlight(QtWidgets.QWidget):
    def __init__(self, viewport):
        super().__init__(viewport)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.label = ""
        self.hide()

    def paintEvent(self, _event):
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor(0, 173, 138, 58))
        painter.setPen(QtGui.QPen(QtGui.QColor("#00A988"), 2))
        painter.drawRect(self.rect().adjusted(1, 1, -1, -1))
        label_width = min(self.width() - 16, painter.fontMetrics().horizontalAdvance(self.label) + 20)
        if label_width > 35 and self.height() >= 18:
            box = QtCore.QRect(self.width() - label_width - 8, 2, label_width, self.height() - 4)
            painter.fillRect(box, QtGui.QColor("#066A56"))
            painter.setPen(QtGui.QColor("white"))
            text = painter.fontMetrics().elidedText(self.label, QtCore.Qt.TextElideMode.ElideRight, box.width() - 10)
            painter.drawText(box, QtCore.Qt.AlignmentFlag.AlignCenter, text)
        painter.end()


class TaskFileDropController(QtCore.QObject):
    def __init__(self, window, table):
        super().__init__(table)
        self.window = window
        self.table = table
        self.viewport = table.viewport()
        self.overlay = _RowDropHighlight(self.viewport)
        self.row = -1
        self.sources = ()
        self.copy_requested = False
        self.project = self.tasks = self.position = None
        self.scroll = QtCore.QTimer(self)
        self.scroll.setInterval(90)
        self.scroll.timeout.connect(self._scroll_step)
        table.setAcceptDrops(True)
        self.viewport.setAcceptDrops(True)
        table.setDropIndicatorShown(False)
        self.viewport.installEventFilter(self)
        table.model().modelReset.connect(self.clear)
        table.model().layoutChanged.connect(self._refresh_position)
        table.verticalScrollBar().valueChanged.connect(self._refresh_position)
        table.verticalHeader().sectionResized.connect(self._refresh_position)
        hint = ("把本地文件拖到任务行：默认移动，按住 Ctrl 松手则复制。"
                "绿色高亮显示目标和操作。压缩包默认只解出文件，可在程序设置中保留文件夹结构。")
        table.setToolTip(hint)
        self.viewport.setToolTip(hint)

    def clear(self, *_args):
        self.sources = ()
        self.copy_requested = False
        self.project = self.tasks = self.position = None
        if not is_qobject_deleted(self.scroll):
            self.scroll.stop()
        self._set_row(-1)

    @staticmethod
    def _sources(event):
        if event.source() is not None or not event.mimeData().hasUrls():
            return ()
        return tuple(dict.fromkeys(url.toLocalFile() for url in event.mimeData().urls()
                                   if url.isLocalFile() and url.toLocalFile()))

    def _current_drag(self):
        return (bool(self.sources) and self.project == self.window.loaded_project_dir
                and self.tasks is self.window.task_list)

    def _row_at_position(self):
        if (not self._current_drag() or self.position is None or is_qobject_deleted(self.viewport)
                or not self.viewport.rect().contains(self.position)):
            return -1
        row = self.table.rowAt(self.position.y())
        if 0 <= row < len(self.tasks):
            task = self.tasks[row]
            if getattr(task, "task_id", "") and getattr(task, "task_type", ""):
                return row
        return -1

    def _set_row(self, row):
        self.row = row
        if is_qobject_deleted(self.overlay):
            return
        if row < 0:
            self.overlay.hide()
            return
        top = self.table.rowViewportPosition(row)
        visible = QtCore.QRect(0, top, self.viewport.width(), self.table.rowHeight(row)).intersected(self.viewport.rect())
        if visible.isEmpty():
            self.overlay.hide()
            return
        action = "复制到" if self.copy_requested else "移入"
        self.overlay.label = f"{action}任务 {self.tasks[row].task_id}"
        self.overlay.setGeometry(visible)
        self.overlay.show()
        self.overlay.raise_()
        self.overlay.update()

    def _refresh_position(self, *_args):
        self._set_row(self._row_at_position())

    def _scroll_step(self):
        if not self._current_drag() or self.position is None or not self.viewport.rect().contains(self.position):
            return
        edge = min(24, self.viewport.height() // 4)
        y = self.position.y()
        direction = -1 if y < edge else 1 if y >= self.viewport.height() - edge else 0
        if direction:
            bar = self.table.verticalScrollBar()
            bar.setValue(bar.value() + direction * max(1, bar.singleStep()))

    @staticmethod
    def _accept(event):
        # Explorer must not delete the original itself. Only our background
        # job decides whether to move it, independent of this protocol action.
        event.setDropAction(QtCore.Qt.DropAction.CopyAction)
        event.accept()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QtCore.QEvent.Type.DragLeave, QtCore.QEvent.Type.Hide):
            self.clear()
        if kind == QtCore.QEvent.Type.Resize:
            self._refresh_position()
        if kind not in (QtCore.QEvent.Type.DragEnter, QtCore.QEvent.Type.DragMove, QtCore.QEvent.Type.Drop):
            return super().eventFilter(watched, event)
        if kind == QtCore.QEvent.Type.DragEnter:
            self.clear()
            if self.window.loaded_project_dir and self.window.task_list:
                self.sources = self._sources(event)
                self.project = self.window.loaded_project_dir
                self.tasks = self.window.task_list
        copy_allowed = bool(event.possibleActions() & QtCore.Qt.DropAction.CopyAction)
        if not self._current_drag() or not copy_allowed:
            self.clear()
            event.ignore()
            return True
        self.copy_requested = bool(event.modifiers() & QtCore.Qt.KeyboardModifier.ControlModifier)
        self.position = event.position().toPoint()
        self._refresh_position()
        if kind == QtCore.QEvent.Type.Drop:
            row = self.row
            sources, project, copy_files = self.sources, self.project, self.copy_requested
            self.clear()
            if row >= 0 and self._submit(row, project, sources, copy_files=copy_files):
                self._accept(event)
            else:
                event.ignore()
        elif kind == QtCore.QEvent.Type.DragEnter or self.row >= 0:
            self._accept(event)
            if not self.scroll.isActive():
                self.scroll.start()
        else:
            event.ignore()
        return True

    def _submit(self, row, project, sources, *, copy_files=False):
        task = self.window.task_list[row]
        action = "复制" if copy_files else "移入"
        try:
            root = Path(project).resolve()
            target = task_drop_directory(root, task.task_type, task.task_id)
            keep_folders = self.window.load_config().get(KEEP_ARCHIVE_FOLDERS_KEY) is True
            parents = {Path(source).parent for source in sources}
            resources = {directory_tree_resource(target), *(directory_resource(parent) for parent in parents)}
            signature = hashlib.sha256(json.dumps(
                [str(target), sorted(sources), copy_files], ensure_ascii=False).encode()).hexdigest()
            handle = self.window.background_tasks.submit(
                owner="task_file_drop", title=f"{action}文件 · 任务 {task.task_id}",
                runner=run_task_file_drop,
                payload={"project_root": str(root), "task_dir": str(target), "task_id": str(task.task_id),
                         "task_type": str(task.task_type), "sources": list(sources),
                         "keep_archive_folders": keep_folders, "copy_files": copy_files},
                kind="io", resources=resources, dedup_key=signature,
            )
        except (OSError, ValueError, RuntimeError) as error:
            text = f"任务 {task.task_id}：未接收拖入文件，原件未改动。{error}"
            self.window.appendLog(text)
            self.window.showDesktopNotification(f"无法{action}任务文件", text, critical=True)
            return False
        self.window.appendLog(f"准备{action} {len(sources)} 项 → 任务 {task.task_id}：{target}。进度见后台任务。")
        if not handle.property("task_drop_result_connected"):
            handle.setProperty("task_drop_result_connected", True)
            handle.completed.connect(lambda result: self._completed(handle, project, result))
            handle.failed.connect(lambda message: self._failed(handle, message))
        return True

    def _completed(self, handle, project, result):
        handle.setProperty("task_drop_has_result", True)
        warnings = result["failures"] + result["notes"]
        self.window.showDesktopNotification("任务文件拖入", result["summary"], critical=bool(warnings))
        if warnings:
            def details():
                dialog = QtWidgets.QMessageBox(self.window)
                dialog.setWindowTitle("任务文件拖入结果")
                dialog.setTextFormat(QtCore.Qt.TextFormat.PlainText)
                dialog.setText(result["summary"])
                dialog.setDetailedText("\n".join(warnings + result["paths"]))
                dialog.exec()
            handle.set_result_handler(details, pending=True)
        tree = self.window.file_explorer_tree_view
        if result["paths"] and self.window.loaded_project_dir == project and tree.isVisible():
            tree.load_directory(project, validated=True)

    def _failed(self, handle, message):
        if not handle.property("task_drop_has_result") and self.window.background_tasks.get(handle.task_id)["status"] != "canceled":
            self.window.showDesktopNotification("未完成任务文件拖入", message, critical=True)
