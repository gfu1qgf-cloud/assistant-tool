"""GUI-only drop adapter; the host owns background import and shutdown."""
from pathlib import Path
from qt_compat import QtCore, QtWidgets
from model.BackgroundTasks import directory_resource, directory_tree_resource
from .task_import import accepts_file, run_task_import


class PreviewDropTarget(QtCore.QObject):
    def __init__(self, review, services, status):
        super().__init__(review)
        self.review, self.services, self.status = review, services, status
        self.handle = None
        self._target_label = ""
        self._result_seen = False
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Maximum)
        self.status.setMaximumHeight(110)
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status.hide()
        if callable(getattr(services, "submit_background_task", None)):
            for widget in [review.player, *review.player.findChildren(QtWidgets.QWidget)]:
                widget.setAcceptDrops(True)
                widget.installEventFilter(self)
            review.player.setToolTip("拖入视频：移动到当前任务根目录；拖入ZIP／7z／TAR：解压到任务根目录。\n"
                                     "选中上方缩略图后，向外拖动视频画面可复制原图。")

    def _task(self):
        if not self.review.segments or self.review.task_combo.currentIndex() < 0:
            return None
        if self.review._task_refresh_running or self.review._breath_reanalysis_running:
            return None
        tasks = self.review.bundle.get("tasks", [])
        index = self.review.task_index
        if not 0 <= index < len(tasks) or not str(tasks[index].get("task_dir") or "").strip():
            return None
        if not Path(tasks[index]["task_dir"]).is_absolute():
            return None
        return tasks[index]

    def _sources(self, event):
        if self.handle is not None or self._task() is None or not event.mimeData().hasUrls():
            return []
        urls = event.mimeData().urls()
        if not urls or any(not url.isLocalFile() for url in urls):
            return []
        paths = [url.toLocalFile() for url in urls]
        return paths if any(accepts_file(path) for path in paths) else []

    def eventFilter(self, watched, event):
        if event.type() in (QtCore.QEvent.Type.DragEnter, QtCore.QEvent.Type.DragMove, QtCore.QEvent.Type.Drop):
            sources = self._sources(event)
            if not sources or not event.possibleActions() & QtCore.Qt.DropAction.CopyAction:
                event.ignore()
                return True
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
            if event.type() == QtCore.QEvent.Type.Drop:
                self.submit(sources)
            return True
        return super().eventFilter(watched, event)

    def submit(self, sources):
        task = self._task()
        if task is None or self.handle is not None:
            return
        root = str(Path(task["task_dir"]).absolute())
        self._target_label = f"{task.get('task_id') or '当前任务'} · {root}"
        self._result_seen = False
        try:
            blocked = [clip["source"] for task in self.review.bundle.get("tasks", [])
                       for clip in task.get("clips", []) if clip.get("source")]
            self.handle = self.services.submit_background_task(
                title="拖入素材 · " + str(task.get("task_id") or Path(root).name),
                runner=run_task_import,
                payload={"task_root": root, "sources": list(sources), "blocked_sources": blocked},
                kind="io", execution="parallel",
                resources=tuple(sorted({directory_tree_resource(root),
                                        *(directory_resource(Path(path).absolute().parent) for path in sources)})),
            )
            self.handle.completed.connect(self._completed)
            self.handle.failed.connect(self._failed)
            self.handle.finished.connect(self._finished)
            self.status.setText(f"正在导入到 {self._target_label}；进度见后台任务。")
        except Exception as error:
            self.handle = None
            self.status.setText(f"未能导入：{error}")
        self.status.show()

    @QtCore.pyqtSlot(object)
    def _completed(self, result):
        self._result_seen = True
        errors = result.get("failed", [])
        text = f"已处理 {len(result.get('completed', []))} 项 → {self._target_label}。"
        if errors:
            text += "\n未完整导入：" + "；".join(f"{Path(row['source']).name}：{row['error']}" for row in errors[:2])
            if len(errors) > 2:
                text += f"；另有{len(errors)-2}项，详见后台任务日志。"
        text += ("\n新增视频请重新打开“剪辑气口”选择；当前裁切未改动。" if self.review.breath_only else
                 "\n新增视频请点“刷新”选择后重新分析；当前剪辑未改动。")
        self.status.setText(text)
        self.review.preview_images.refresh()

    @QtCore.pyqtSlot(str)
    def _failed(self, message):
        if not self._result_seen:
            self.status.setText(f"导入到 {self._target_label} 未完成：{message}。已完成的文件保留。")

    @QtCore.pyqtSlot()
    def _finished(self):
        if not self._result_seen and self.handle is not None:
            state = self.services.background_tasks.get(self.handle.task_id).get("status")
            if state == "canceled":
                self.status.setText(f"导入已取消 → {self._target_label}；已完成的文件保留，未完成项的原件保留。")
        self.handle = None
