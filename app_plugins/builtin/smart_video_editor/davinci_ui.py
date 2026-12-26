"""Choose the Resolve timeline for reviewed edits."""

from pathlib import Path

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.BackgroundTasks import directory_resource
from davinci_legacy.batch_export import DEFAULTS

from .davinci_transfer import list_libraries, read_timeline, request, reviewed_tasks, run_transfer
from .engine import smart_video_task_review_decision


class ResolveTargetDialog(QtWidgets.QDialog):
    def __init__(self, context, tasks, parent, *, numbers_only=False):
        super().__init__(parent)
        self.context = context
        self.tasks = tasks
        self.payload = None
        self._probe = None
        self.numbers_only = numbers_only
        self.setWindowTitle("补齐达芬奇任务编号" if numbers_only else "导出到达芬奇")
        self.resize(650, 270)
        layout = QtWidgets.QVBoxLayout(self)
        self.destination = WrappedHint("正在读取 Resolve 当前时间线…", self)
        self.destination.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.destination.setWordWrap(True)
        layout.addWidget(self.destination)
        self.timeline_combo = QtWidgets.QComboBox(self)
        self.timeline_combo.setAccessibleName("目标时间线")
        form = QtWidgets.QFormLayout()
        form.addRow("目标时间线", self.timeline_combo)
        layout.addLayout(form)
        note = WrappedHint(
            f"{len(tasks)} 个任务。按原版导出脚本的 A2 顺序定位，禁用也占号。"
            "任务目录里的占位图或明确命名的占位可原位替换；同批借来的单张图在 A2 对齐、A1 空着时也可自动替换。"
            "追加到末尾的任务之间留 5 秒。"
            "每个剪口的画面与同期声会链接。字幕按任务起点落轨，SRT 保存在任务的结果素材箱。",
            self,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.align_subtitles = QtWidgets.QCheckBox("按剪后人声重新对齐字幕", self)
        self.align_subtitles.setChecked(True)
        self.align_subtitles.setToolTip("采用「合并视频 + SRT」的断句、换行和间隔设置。取消勾选时沿用核对字幕，可更快导出。")
        layout.addWidget(self.align_subtitles)
        music_row = QtWidgets.QHBoxLayout()
        self.enable_music = QtWidgets.QCheckBox("从共享音乐库自动配乐（A2）", self)
        self.enable_music.toggled.connect(self._music_toggled)
        music_row.addWidget(self.enable_music)
        self.library = QtWidgets.QComboBox(self)
        self.library.hide()
        self.library.setAccessibleName("共享音乐库")
        music_row.addWidget(self.library, 1)
        layout.addLayout(music_row)
        self.music_note = WrappedHint("A2 缺失的任务会标为待补配乐，补齐后再批量导出。", self)
        self.music_note.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.music_note.setWordWrap(True)
        layout.addWidget(self.music_note)
        self.keep_short_music = QtWidgets.QCheckBox("已启用的配乐不足时也先放置口播", self)
        self.keep_short_music.setToolTip("音源不够长的原 A2 会保留，补齐并对齐后再批量导出。已禁用的 A2 可直接先放置口播和字幕。")
        layout.addWidget(self.keep_short_music)
        self.reserve_numbers = QtWidgets.QCheckBox("自动用禁用的 A2 片段补缺号", self)
        self.reserve_numbers.setToolTip("只在编号和空档可核对时加入静音占位。")
        slots = QtWidgets.QHBoxLayout()
        slots.addWidget(self.reserve_numbers, 1)
        slots.addWidget(QtWidgets.QLabel("原脚本起始编号", self))
        self.numbering_begin = QtWidgets.QSpinBox(self)
        self.numbering_begin.setRange(1, 999999)
        self.numbering_begin.setValue(DEFAULTS["begin_index"])
        self.reserve_numbers.toggled.connect(self.numbering_begin.setEnabled)
        self.reserve_numbers.setChecked(True)
        slots.addWidget(self.numbering_begin)
        layout.addLayout(slots)
        if numbers_only:
            note.setText("从已有口播素材和 A2 核对缺号，将静音占位加入 A2 并禁用。请填写原版导出脚本所用的起始编号。")
            for control in (self.align_subtitles, self.enable_music, self.music_note, self.keep_short_music, self.reserve_numbers):
                control.hide()
        else:
            previous = getattr(parent, "_resolve_numbering_options", None)
            if isinstance(previous, tuple):
                self.reserve_numbers.setChecked(previous[0])
                self.numbering_begin.setValue(previous[1])
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Cancel, self)
        self.send = buttons.addButton("检查并补缺号" if numbers_only else "试排并放入此时间线",
                                      QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        self.send.setEnabled(False)
        self.send.setAutoDefault(False)
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText("返回")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def load(self):
        try:
            self._probe = self.context.submit_background_task(
                title="读取达芬奇目标时间线", runner=read_timeline, payload={}, retryable=False
            )
            self._probe.completed.connect(self._loaded)
            self._probe.failed.connect(self._failed)
        except Exception as error:
            self._failed(str(error))

    @QtCore.pyqtSlot(str)
    def _failed(self, reason):
        self.destination.setText(f"无法读取 Resolve 时间线。{reason}")

    @QtCore.pyqtSlot(dict)
    def _loaded(self, response):
        action = "检查 A2 编号" if self.numbers_only else "写入 V1／A1 和字幕"
        self.destination.setText(f"当前工程  {response['project']}  ·  {action}")
        self.timeline_combo.clear()
        for reference in response["timelines"]:
            self.timeline_combo.addItem(reference["timeline"], reference)
        current = next((index for index, reference in enumerate(response["timelines"])
                        if reference["timeline_id"] == response["current_id"]), 0)
        self.timeline_combo.setCurrentIndex(current)
        self.send.setEnabled(self.timeline_combo.count() > 0)

    def _music_toggled(self, checked):
        self.library.clear()
        self.library.hide()
        if not checked:
            self.music_note.setText("A2 缺失的任务会标为待补配乐，补齐后再批量导出。")
            return
        try:
            libraries = list_libraries(self.context._host.is_enabled("batch_text_video"))
            if not libraries:
                raise ValueError("没有可选的共享音乐库")
        except Exception as error:
            self.music_note.setText(f"共享音乐暂不可用。{error}。本次仍可放置 V1／A1。")
            return
        if len(libraries) > 1:
            self.library.addItem("请选择音乐库", None)
        for identifier, name in libraries:
            self.library.addItem(name, identifier)
        self.library.setVisible(len(libraries) > 1)
        self.music_note.setText(
            f"使用音乐库 {libraries[0][1]}。已有 A2 保留原样。"
            if len(libraries) == 1 else "请选择音乐库。已有 A2 保留原样。"
        )

    def accept(self):
        reference = self.timeline_combo.currentData()
        if reference is None:
            return
        if self.enable_music.isChecked() and self.library.count() > 1 and not self.library.currentData():
            QtWidgets.QMessageBox.information(self, "选择音乐库", "请选择音乐库，或关闭自动配乐。")
            return
        self.payload = {"reference": reference, "tasks": self.tasks,
                        "align_subtitles": self.align_subtitles.isChecked(),
                        "keep_short_music": self.keep_short_music.isChecked(),
                        "music_pool_id": self.library.currentData() if self.enable_music.isChecked() else None}
        super().accept()


def submit_to_resolve(context, bundle, parent):
    try:
        tasks = reviewed_tasks(bundle)
        if not tasks:
            return None
    except (OSError, TypeError, ValueError) as error:
        QtWidgets.QMessageBox.warning(parent, "不能发送到达芬奇", str(error))
        return None
    dialog = ResolveTargetDialog(context, tasks, parent)
    try:
        dialog.load()
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return None
        if parent is not None:
            parent._resolve_numbering_options = (dialog.reserve_numbers.isChecked(), dialog.numbering_begin.value())
        if dialog.reserve_numbers.isChecked():
            reviewed = bundle.get("tasks", ())
            dialog.payload["number_slots"] = {
                "begin": dialog.numbering_begin.value(),
                "task_dirs": [task.get("task_dir") for task in reviewed if task.get("task_dir")],
                "skipped": [*bundle.get("resolve_skipped_ids", ()),
                            *(str(task.get("task_id") or "") for task in reviewed
                              if smart_video_task_review_decision(task) == "skipped")],
            }
        return context.submit_background_task(
            title=f"智能剪辑放置到达芬奇 · {len(tasks)} 个任务",
            runner=run_transfer, payload=dialog.payload, retryable=False,
            resources=("resolve:timeline-write", *sorted({
                directory_resource(Path(task["task_dir"]) / task["output_folder_name"])
                for task in tasks
            })), kind="media",
        )
    except Exception as error:
        QtWidgets.QMessageBox.warning(parent, "不能发送到达芬奇", str(error))
        return None
    finally:
        dialog.deleteLater()


def _number_slots_worker(payload, context):
    context.check_canceled()
    context.report("正在核对 A1 素材和 A2 编号", None)
    return request("number_slots", **payload)


def submit_number_slots(context, task_dirs, parent):
    dialog = ResolveTargetDialog(context, [], parent, numbers_only=True)
    try:
        dialog.load()
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return
        handle = context.submit_background_task(
            title="补齐达芬奇任务编号", runner=_number_slots_worker, retryable=False,
            payload={"reference": dialog.payload["reference"], "task_dirs": task_dirs,
                     "begin": dialog.numbering_begin.value(), "skipped": [], "pending": []},
            resources=("resolve:timeline-write",), kind="media",
        )
        handle.completed.connect(lambda result: context.notify(
            "达芬奇编号检查结果", result["summary"] or "没有需要补齐的编号。"))
        handle.failed.connect(lambda message: context.notify("达芬奇补缺号失败", message, critical=True))
    except Exception as error:
        QtWidgets.QMessageBox.warning(parent, "达芬奇补缺号失败", str(error))
    finally:
        dialog.deleteLater()


def show_result(result, parent):
    status_names = {"existing": "已有 A2", "added": "A2 已对齐", "pending": "待补配乐"}
    lines = []
    for row in result["rows"]:
        status = status_names.get(row.get("music"), "未放置")
        if row["state"] == "placed":
            status = f"V1／A1 {row['start']}–{row['end']} 帧 · {status}"
            if row.get("shifted_count"):
                status += f" · 已后移 {row['shifted_count']} 个后续片段"
        detail = [row.get("message"), row.get("subtitle_note"), row.get("srt")]
        lines.append("\n".join([f"{row['label']}    {status}", *(line for line in detail if line)]))
    box = QtWidgets.QMessageBox(parent)
    box.setWindowTitle("达芬奇放置结果")
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    box.setText(result["summary"])
    failures = result.get("failures") or []
    details = list(failures[:3])
    if len(failures) > 3:
        details.append("其余失败原因可展开详情查看。")
    if any(row.get("subtitle") in {"saved", "media_pool", "pending"} for row in result["rows"]):
        details.append("字幕待处理的任务可在详情中查看原因和 SRT 路径。")
    if any(row.get("music") == "pending" for row in result["rows"]):
        details.append("待补配乐的任务需对齐 A2 后再批量导出。")
    if details:
        box.setInformativeText("\n".join(details))
    box.setDetailedText("\n\n".join(lines))
    box.exec()
    return True


def _gap_worker(payload, context):
    context.check_canceled()
    action = payload["action"]
    context.report("正在核对画面和同期声的帧边界" if action == "gap_plan" else "正在补齐画面单帧断口", None)
    return request(action, **{key: value for key, value in payload.items() if key != "action"})


def submit_gap_repair(context, task_dirs, parent):
    title = "达芬奇画面单帧断口"

    def failed(reason):
        QtWidgets.QMessageBox.warning(parent, title, reason)

    def finished(result):
        QtWidgets.QMessageBox.information(parent, title, result["summary"])

    def preview(result):
        rows = result["repairs"]
        if not rows:
            finished(result)
            return
        box = QtWidgets.QMessageBox(parent)
        box.setWindowTitle(title)
        box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        box.setText(f"{result['reference']['timeline']}\n{result['summary']}")
        box.setInformativeText("只补齐这些画面片段的最后一帧，保留同期声、配乐、字幕和任务间隔。")
        box.setDetailedText("\n".join(f"任务 {row['task']} · V{row['track']} · 补帧 {row['end']}" for row in rows))
        apply = box.addButton("补齐已确认帧", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() == apply:
            submit("gap_repair", finished, reference=result["reference"], repairs=rows)

    def submit(action, completed, **payload):
        try:
            handle = context.submit_background_task(
                title=title, runner=_gap_worker, payload={"action": action, "task_dirs": task_dirs, **payload},
                retryable=False, resources=("resolve:timeline-write",), kind="media",
            )
            handle.completed.connect(completed)
            handle.failed.connect(failed)
        except Exception as error:
            failed(str(error))

    submit("gap_plan", preview)
