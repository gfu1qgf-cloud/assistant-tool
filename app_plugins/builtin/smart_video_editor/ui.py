
from model.ExternalFFmpeg import find_cli
import copy
import weakref
import difflib
import html
import logging
import re
import shutil
import time
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets, is_qobject_deleted
from PYUI.wrapped_hint import WrappedHint
from model.FileLocations import open_file_location

from .engine import (
    apply_clip_review,
    format_smart_video_export_blockers,
    render_task_problem_report,
    refresh_renamed_task_signatures,
    save_analysis_reports,
    select_duplicate_group_clip,
    set_smart_video_clip_included,
    set_smart_video_missing_review,
    smart_video_export_blockers,
    smart_video_extra_clip_findings,
    smart_video_missing_findings,
    smart_video_task_review_decision,
)
from .timeline_review import SmartVideoTimelineReview
from .review_style import blocker_style, dialog_intro, style_dialog, surface
from .renaming import (
    apply_video_rename_plan,
    build_video_rename_plan,
    update_bundle_video_paths,
)


STATUS_TEXT = {
    "green": "通过",
    "orange": "需核对",
    "pink": "严重异常",
}
STATUS_COLORS = {
    "green": "#D9EAD3",
    "orange": "#FCE5CD",
    "pink": "#F4CCCC",
}


def _comparison_tokens(text):
    return re.findall(
        r"[\w]+(?:['’\-][\w]+)*|[^\w\s]",
        str(text or ""),
        flags=re.UNICODE,
    )


def _comparison_html(expected, recognized):
    """Build a compact two-line word diff for fast human review."""
    expected_tokens = _comparison_tokens(expected)
    recognized_tokens = _comparison_tokens(recognized)
    matcher = difflib.SequenceMatcher(
        None,
        [token.casefold() for token in expected_tokens],
        [token.casefold() for token in recognized_tokens],
        autojunk=False,
    )
    expected_parts = []
    recognized_parts = []

    def span(tokens, color, title):
        value = " ".join(html.escape(token) for token in tokens)
        if not value:
            return ""
        return (
            f'<span style="background:{color};padding:1px 3px;" '
            f'title="{html.escape(title)}">{value}</span>'
        )

    for tag, expected_start, expected_end, recognized_start, recognized_end in matcher.get_opcodes():
        expected_slice = expected_tokens[expected_start:expected_end]
        recognized_slice = recognized_tokens[recognized_start:recognized_end]
        if tag == "equal":
            expected_parts.append(" ".join(html.escape(token) for token in expected_slice))
            recognized_parts.append(" ".join(html.escape(token) for token in recognized_slice))
        elif tag == "delete":
            expected_parts.append(span(expected_slice, "#F4CCCC", "视频中未可靠识别到"))
        elif tag == "insert":
            recognized_parts.append(span(recognized_slice, "#FCE5CD", "视频识别出的额外内容"))
        else:
            expected_parts.append(span(expected_slice, "#F4CCCC", "正确文案"))
            recognized_parts.append(span(recognized_slice, "#FCE5CD", "视频识别内容"))

    expected_line = " ".join(part for part in expected_parts if part)
    recognized_line = " ".join(part for part in recognized_parts if part)
    if (
        [token.casefold() for token in expected_tokens]
        == [token.casefold() for token in recognized_tokens]
    ):
        return '<div style="color:#2E7D32;font-weight:600;">✓ 文案与识别内容一致</div>'
    return (
        '<div style="line-height:1.55;">'
        '<b>正确：</b>' + expected_line + '<br>'
        '<b>识别：</b>' + recognized_line + '<br>'
        '<span style="color:#666;font-size:9pt;">红色＝应有但未可靠识别；橙色＝视频识别出的不同内容</span>'
        '</div>'
    )


def _read_only_item(text, data=None):
    item = QtWidgets.QTableWidgetItem(str(text or ""))
    item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
    if data is not None:
        item.setData(QtCore.Qt.UserRole, data)
    return item


class SmartVideoSourceDialog(QtWidgets.QDialog):
    """Let the user confirm which task clips belong to this edit run."""

    def __init__(self, jobs, parent=None, *, notice=""):
        super().__init__(parent)
        self.jobs = copy.deepcopy(list(jobs))
        self.selected_jobs = []
        self._changing_checks = False
        self._source_items = [[] for _job in self.jobs]
        self._directory_items = {}
        self._visible_sources = []
        self._expanded_before_search = None
        self.setWindowTitle("智能剪辑：选择视频片段")
        self.resize(900, 560)

        layout = QtWidgets.QVBoxLayout(self)
        note = WrappedHint(
            "勾选需要分析的素材，双击视频可预览。分析会按朗读内容排序。",
            self,
        )
        note.setWordWrap(True)
        if notice:
            note.setText(note.text() + "\n\n" + str(notice))
        dialog_intro(layout, "选择视频片段", note)

        selection_bar = QtWidgets.QHBoxLayout()
        self.source_search = QtWidgets.QLineEdit(self)
        self.source_search.setPlaceholderText("搜索文件名、目录或任务编号")
        self.source_search.setClearButtonEnabled(True)
        self.source_search.setToolTip("Ctrl+F 搜索。筛选只改变显示，可用“仅选匹配”快速更新整批选择。")
        selection_bar.addWidget(self.source_search, 1)
        self.check_visible_button = QtWidgets.QPushButton("勾选可见", self)
        self.uncheck_visible_button = QtWidgets.QPushButton("取消可见勾选", self)
        for button, state in ((self.check_visible_button, QtCore.Qt.Checked),
                              (self.uncheck_visible_button, QtCore.Qt.Unchecked)):
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, value=state: self._set_visible_sources_checked(value))
            selection_bar.addWidget(button)
        self.only_matches_button = QtWidgets.QPushButton("仅选匹配", self)
        self.only_matches_button.setAutoDefault(False)
        self.only_matches_button.setToolTip("勾选所有匹配视频，同时取消其他视频的勾选。")
        self.only_matches_button.clicked.connect(
            lambda: self._set_visible_sources_checked(QtCore.Qt.Checked, only=True))
        selection_bar.addWidget(self.only_matches_button)
        layout.addLayout(selection_bar)

        self.tree = QtWidgets.QTreeWidget(self)
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["任务 / 目录 / 视频", "任务文案", "所在目录"])
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.itemDoubleClicked.connect(self._open_item)
        layout.addWidget(self.tree, 1)

        self.tree.blockSignals(True)
        for job_index, job in enumerate(self.jobs):
            script = str(job.get("script") or "").strip()
            parent_item = QtWidgets.QTreeWidgetItem([
                str(job.get("label") or job.get("task_id") or "任务"),
                script[:120],
                str(job.get("task_dir") or ""),
            ])
            parent_item.setData(0, QtCore.Qt.UserRole, ("task", job_index))
            parent_item.setIcon(0, self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_DirIcon))
            parent_item.setToolTip(2, str(job.get("task_dir") or ""))
            parent_item.setFlags(parent_item.flags() | QtCore.Qt.ItemIsUserCheckable)
            parent_item.setCheckState(0, QtCore.Qt.Checked)
            if not script:
                parent_item.setForeground(0, QtGui.QBrush(QtGui.QColor("#B3261E")))
                parent_item.setToolTip(0, "没有任务语音文案，无法进行可靠核对")
            self.tree.addTopLevelItem(parent_item)
            for source_index, source in enumerate(job.get("sources", [])):
                path = Path(source)
                child = QtWidgets.QTreeWidgetItem([
                    path.name,
                    "",
                    str(path.parent),
                ])
                child.setData(
                    0,
                    QtCore.Qt.UserRole,
                    ("source", job_index, source_index, str(path)),
                )
                child.setFlags(child.flags() | QtCore.Qt.ItemIsUserCheckable)
                child.setCheckState(0, QtCore.Qt.Checked)
                child.setToolTip(0, str(path))
                child.setIcon(0, self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_FileIcon))
                self._source_parent(job_index, job, parent_item, path).addChild(child)
                self._source_items[job_index].append(child)
            if not job.get("sources"):
                missing = QtWidgets.QTreeWidgetItem(["没有找到可用视频", "", ""])
                missing.setForeground(0, QtGui.QBrush(QtGui.QColor("#B3261E")))
                parent_item.addChild(missing)
                parent_item.setCheckState(0, QtCore.Qt.Unchecked)
        self.tree.blockSignals(False)
        self.tree.expandAll()
        header = self.tree.header()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.Stretch)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.Stretch)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel,
            parent=self,
        )
        buttons.button(QtWidgets.QDialogButtonBox.Ok).setText("开始分析")
        buttons.button(QtWidgets.QDialogButtonBox.Ok).setObjectName("editorPrimary")
        buttons.button(QtWidgets.QDialogButtonBox.Cancel).setText("取消")
        expand_button = buttons.addButton("展开全部", QtWidgets.QDialogButtonBox.ButtonRole.ActionRole)
        collapse_button = buttons.addButton("收起目录", QtWidgets.QDialogButtonBox.ButtonRole.ActionRole)
        expand_button.clicked.connect(self.tree.expandAll)
        collapse_button.clicked.connect(self._collapse_directories)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        footer = QtWidgets.QHBoxLayout()
        self.source_selection_count = QtWidgets.QLabel(self)
        footer.addWidget(self.source_selection_count, 1)
        footer.addWidget(buttons)
        layout.addLayout(footer)
        self.source_search.textChanged.connect(self._filter_sources)
        search_shortcut = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+F"), self)
        search_shortcut.activated.connect(self.source_search.setFocus)
        self._filter_sources()
        style_dialog(self, layout)

    def _filter_sources(self, text=""):
        terms = text.casefold().split()
        visible = []
        groups = [self.tree.topLevelItem(index) for index in range(self.tree.topLevelItemCount())]
        if terms and self._expanded_before_search is None:
            self._expanded_before_search = [
                (item, item.isExpanded()) for item in [*groups, *self._directory_items.values()]
            ]
        self.tree.setUpdatesEnabled(False)
        try:
            for root in groups:
                index = root.data(0, QtCore.Qt.UserRole)[1]
                self._filter_source_group(root, f"{root.text(0)} {self.jobs[index].get('task_id', '')}".casefold(),
                                          terms, visible)
            if not terms and self._expanded_before_search is not None:
                for item, expanded in self._expanded_before_search:
                    item.setExpanded(expanded)
                self._expanded_before_search = None
        finally:
            self.tree.setUpdatesEnabled(True)
        self._visible_sources = visible
        self._update_source_count()

    def _filter_source_group(self, node, task_text, terms, visible):
        data = node.data(0, QtCore.Qt.UserRole)
        if data and data[0] == "source":
            matches = all(term in f"{task_text} {data[3].casefold()}" for term in terms)
            node.setHidden(not matches)
            if matches:
                visible.append(node)
            return matches
        child_matches = [self._filter_source_group(node.child(i), task_text, terms, visible)
                         for i in range(node.childCount())]
        matches = not terms or any(child_matches)
        node.setHidden(not matches)
        if terms and matches:
            node.setExpanded(True)
        return matches

    def _update_source_count(self):
        selected = sum(item.checkState(0) == QtCore.Qt.Checked
                       for items in self._source_items for item in items)
        shown_selected = sum(item.checkState(0) == QtCore.Qt.Checked for item in self._visible_sources)
        text = f"已选 {selected} 个视频"
        filtered = bool(self.source_search.text().strip())
        self.check_visible_button.setText("勾选匹配" if filtered else "全选素材")
        self.uncheck_visible_button.setText("取消匹配勾选" if filtered else "全部取消勾选")
        self.only_matches_button.setVisible(filtered)
        if filtered:
            text += f" · 匹配 {len(self._visible_sources)} 个"
            if selected > shown_selected:
                text += f" · 含 {selected - shown_selected} 个隐藏"
        self.source_selection_count.setText(text)
        self.check_visible_button.setEnabled(shown_selected < len(self._visible_sources))
        self.uncheck_visible_button.setEnabled(shown_selected > 0)
        self.only_matches_button.setEnabled(bool(self._visible_sources) and (
            shown_selected < len(self._visible_sources) or selected != shown_selected))

    @staticmethod
    def _sync_source_parent(parent):
        states = [parent.child(index).checkState(0) for index in range(parent.childCount())
                  if parent.child(index).data(0, QtCore.Qt.UserRole)]
        if states:
            parent.setCheckState(0, states[0] if all(state == states[0] for state in states)
                                 else QtCore.Qt.PartiallyChecked)

    def _set_visible_sources_checked(self, state, *, only=False):
        with QtCore.QSignalBlocker(self.tree):
            if only:
                for items in self._source_items:
                    for item in items:
                        item.setCheckState(0, QtCore.Qt.Unchecked)
            for item in self._visible_sources:
                item.setCheckState(0, state)
            for index in range(self.tree.topLevelItemCount()):
                root = self.tree.topLevelItem(index)
                groups = [item for item in self._descendants(root) if item.childCount()]
                for item in reversed(groups):
                    self._sync_source_parent(item)
                self._sync_source_parent(root)
        self._update_source_count()

    def _source_parent(self, job_index, job, task_item, source):
        directory = source.absolute().parent
        root = Path(job["task_dir"]).absolute() if job.get("task_dir") else None
        try:
            relative = directory.relative_to(root) if root is not None else None
        except ValueError:
            relative = None
        if relative is not None:
            directories = []
            current = root
            for name in relative.parts:
                current = current / name
                directories.append(current)
        else:
            # External sources keep their real ancestry, including the drive.
            directories = list(reversed([directory, *directory.parents]))
        parent = task_item
        for path in directories:
            key = (job_index, path)
            folder = self._directory_items.get(key)
            if folder is None:
                folder = QtWidgets.QTreeWidgetItem([path.name or str(path), "", str(path)])
                folder.setData(0, QtCore.Qt.UserRole, ("directory", job_index, str(path)))
                folder.setFlags(folder.flags() | QtCore.Qt.ItemIsUserCheckable)
                folder.setCheckState(0, QtCore.Qt.Checked)
                folder.setToolTip(0, str(path))
                folder.setToolTip(2, str(path))
                folder.setIcon(0, self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_DirIcon))
                parent.addChild(folder)
                self._directory_items[key] = folder
            parent = folder
        return parent

    @staticmethod
    def _descendants(item):
        for index in range(item.childCount()):
            child = item.child(index)
            yield child
            yield from SmartVideoSourceDialog._descendants(child)

    def _collapse_directories(self):
        self.tree.collapseAll()
        for index in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(index).setExpanded(True)

    def _on_item_changed(self, item, column):
        if self._changing_checks or column != 0:
            return
        data = item.data(0, QtCore.Qt.UserRole)
        if not data:
            return
        self._changing_checks = True
        try:
            if data[0] in ("task", "directory"):
                state = item.checkState(0)
                if state not in (QtCore.Qt.Checked, QtCore.Qt.Unchecked):
                    return
                for child in self._descendants(item):
                    if child.data(0, QtCore.Qt.UserRole):
                        child.setCheckState(0, state)
            parent = item.parent()
            while parent is not None:
                self._sync_source_parent(parent)
                parent = parent.parent()
        finally:
            self._changing_checks = False
        self._update_source_count()

    def _open_item(self, item, _column):
        data = item.data(0, QtCore.Qt.UserRole)
        if not data or data[0] != "source":
            return
        path = Path(data[3])
        if not path.is_file():
            QtWidgets.QMessageBox.warning(self, "打开视频", f"文件不存在：\n{path}")
            return
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path.resolve())))

    def accept(self):
        selected = []
        missing_scripts = []
        for job_index, job in enumerate(self.jobs):
            # Keep input order, independent of folder grouping or tree sorting.
            sources = [child.data(0, QtCore.Qt.UserRole)[3]
                       for child in self._source_items[job_index]
                       if child.checkState(0) == QtCore.Qt.Checked]
            if not sources:
                continue
            if not str(job.get("script") or "").strip():
                missing_scripts.append(str(job.get("label") or job.get("task_id")))
                continue
            selected_job = copy.deepcopy(job)
            selected_job["sources"] = sources
            selected.append(selected_job)
        if missing_scripts:
            QtWidgets.QMessageBox.warning(
                self,
                "缺少任务文案",
                "以下任务没有语音文案，不能进行智能核对：\n"
                + "\n".join(missing_scripts),
            )
            return
        if not selected:
            QtWidgets.QMessageBox.information(
                self, "没有视频", "请至少勾选一个带任务文案的视频。"
            )
            return
        self.selected_jobs = selected
        super().accept()

    @classmethod
    def get_jobs(cls, jobs, parent=None, *, notice=""):
        dialog = cls(jobs, parent, notice=notice)
        if dialog.exec() == QtWidgets.QDialog.Accepted:
            return dialog.selected_jobs
        return None


class SmartVideoPendingDialog(QtWidgets.QDialog):
    """Browse persisted missing-segment tasks and request a fresh analysis."""

    def __init__(self, records, parent=None):
        super().__init__(parent)
        self.records = copy.deepcopy(list(records or []))
        self.action = ""
        self.selected_records = []
        self.setWindowTitle("待处理智能剪辑")
        self.resize(1050, 560)

        layout = QtWidgets.QVBoxLayout(self)
        style_dialog(self, layout)
        note = WrappedHint(
            "这里保留了上次没有处理的缺段任务，以及选择暂缓生成的任务。"
            "选择任务后可重新加载视频并分析；双击可打开任务目录。",
            self,
        )
        note.setWordWrap(True)
        dialog_intro(layout, "待处理任务", note)

        self.tree = QtWidgets.QTreeWidget(self)
        self.tree.setColumnCount(5)
        self.tree.setHeaderLabels([
            "状态", "记录时间", "任务", "检测到的缺段", "任务目录",
        ])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.tree.itemDoubleClicked.connect(self.open_selected_directory)
        layout.addWidget(self.tree, 1)
        for index, record in enumerate(self.records):
            missing_text = " / ".join(
                str(item.get("text") or "").replace("\n", " / ")
                for item in record.get("missing_blocks", [])
            )
            updated_at = int(record.get("updated_at") or 0)
            timestamp = (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(updated_at))
                if updated_at else "—"
            )
            row = QtWidgets.QTreeWidgetItem([
                "已暂缓" if record.get("status") == "skipped" else "待处理",
                timestamp,
                str(record.get("label") or record.get("task_id") or "任务"),
                missing_text or ("人工选择暂缓整个任务" if record.get("status") == "skipped" else ""),
                str(record.get("task_dir") or ""),
            ])
            row.setData(0, QtCore.Qt.UserRole, index)
            if record.get("status") == "skipped":
                row.setBackground(0, QtGui.QColor(STATUS_COLORS["orange"]))
            else:
                row.setBackground(0, QtGui.QColor(STATUS_COLORS["pink"]))
            self.tree.addTopLevelItem(row)
        header = self.tree.header()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QtWidgets.QHeaderView.Stretch)
        header.setSectionResizeMode(4, QtWidgets.QHeaderView.Stretch)
        if self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

        buttons = QtWidgets.QHBoxLayout()
        open_button = QtWidgets.QPushButton("打开任务目录", self)
        remove_button = QtWidgets.QPushButton("移除所选记录", self)
        reanalyze_button = QtWidgets.QPushButton("重新加载视频并分析", self)
        reanalyze_button.setObjectName("editorPrimary")
        close_button = QtWidgets.QPushButton("关闭", self)
        open_button.clicked.connect(self.open_selected_directory)
        remove_button.clicked.connect(lambda: self.choose_action("remove"))
        reanalyze_button.clicked.connect(lambda: self.choose_action("reanalyze"))
        close_button.clicked.connect(self.reject)
        buttons.addWidget(open_button)
        buttons.addWidget(remove_button)
        buttons.addStretch(1)
        buttons.addWidget(close_button)
        buttons.addWidget(reanalyze_button)
        layout.addLayout(buttons)

    def selected_record_values(self):
        rows = self.tree.selectedItems()
        if not rows and self.tree.currentItem() is not None:
            rows = [self.tree.currentItem()]
        indexes = sorted({
            int(row.data(0, QtCore.Qt.UserRole)) for row in rows
            if row.data(0, QtCore.Qt.UserRole) is not None
        })
        return [self.records[index] for index in indexes]

    def open_selected_directory(self, *_args):
        records = self.selected_record_values()
        if not records:
            QtWidgets.QMessageBox.information(self, "打开目录", "请先选择一个任务。")
            return
        path = Path(records[0].get("task_dir") or "")
        if not path.is_dir():
            QtWidgets.QMessageBox.warning(self, "打开目录", f"任务目录不存在：\n{path}")
            return
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path.resolve())))

    def choose_action(self, action):
        records = self.selected_record_values()
        if not records:
            QtWidgets.QMessageBox.information(self, "待处理智能剪辑", "请先选择任务。")
            return
        self.action = str(action)
        self.selected_records = records
        self.accept()


class SmartVideoReviewDialog(QtWidgets.QDialog):
    COL_INCLUDE = 0
    COL_ORDER = 1
    COL_TASK = 2
    COL_FILE = 3
    COL_STATUS = 4
    COL_SCORE = 5
    COL_START = 6
    COL_END = 7
    COL_REMOVED = 8
    COL_ISSUES = 9
    COL_EXPECTED = 10
    COL_RECOGNIZED = 11

    def __init__(
        self,
        bundle,
        parent=None,
        save_subtitle_defaults=None,
        save_breath_defaults=None,
        reanalyze_task=None,
        workflow_services=None,
        export_current_task=None,
    ):
        super().__init__(parent)
        self.bundle = copy.deepcopy(bundle)
        self.reviewed_bundle = None
        self._loading_detail = False
        self._export_blockers = []
        self._reanalyze_task_callback = reanalyze_task
        self._task_refresh_handle = None
        self._task_refresh_running = False
        self._task_refresh_generation = 0
        self._task_refresh_applied = False
        self._closing = False
        self._export_current_callback = export_current_task
        self._single_exports = {}
        self._submitting_single = False
        self._finished_exports = QtCore.QTimer(self)
        self._finished_exports.setSingleShot(True)
        self._finished_exports.timeout.connect(self._remove_exported_tasks)
        self.setWindowTitle("智能剪辑：视频与文案核对")
        self.resize(1480, 860)

        layout = QtWidgets.QVBoxLayout(self)
        style_dialog(self, layout)
        # Preserve the 820px review viewport on smaller displays.
        layout.setContentsMargins(10, 6, 10, 6)
        summary = self.bundle.get("summary", {})
        label = WrappedHint(
            "共 {clip_count} 个片段：通过 {green_count}，需核对 {orange_count}，"
            "严重异常 {pink_count}，确认缺段 {missing_count} 段，"
            "识别边界待核对 {unverified_count} 处。"
            "橘色表示有明显单词差异；粉色必须人工确认。"
            "自动排序不合适时，可直接修改“顺序”；也可修改起止时间或取消问题片段。".format(**{
                "clip_count": summary.get("clip_count", 0),
                "green_count": summary.get("green_count", 0),
                "orange_count": summary.get("orange_count", 0),
                "pink_count": summary.get("pink_count", 0),
                "missing_count": summary.get("missing_count", 0),
                "unverified_count": summary.get("unverified_count", 0),
            }),
            self,
        )
        label.setWordWrap(True)
        self.summary_label = label
        review_header = dialog_intro(layout, "智能剪辑", label, summary_only=True)
        self.task_refresh_status = WrappedHint("可点击任务旁的刷新，重新选择当前任务的视频片段。", self)
        self.task_refresh_status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.task_refresh_status.setWordWrap(True)
        self.task_refresh_status.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.task_refresh_status.setObjectName("editorMuted")
        self.task_refresh_status.setVisible(callable(reanalyze_task))
        layout.addWidget(self.task_refresh_status)

        self.blocker_banner = WrappedHint(self)
        self.blocker_banner.setWordWrap(True)
        self.blocker_banner.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self.blocker_banner.setStyleSheet(blocker_style(True))
        blocker_header = QtWidgets.QHBoxLayout()
        blocker_header.addWidget(self.blocker_banner, 1)
        self.blocker_controls = QtWidgets.QWidget(self)
        blocker_header.addWidget(self.blocker_controls)
        layout.addLayout(blocker_header)
        self.blocker_panel = QtWidgets.QWidget(self)
        blocker_layout = QtWidgets.QVBoxLayout(self.blocker_panel)
        blocker_layout.setContentsMargins(0, 0, 0, 0)
        blocker_toolbar = QtWidgets.QHBoxLayout(self.blocker_controls)
        blocker_toolbar.setContentsMargins(0, 0, 0, 0)
        self.blocker_filter_combo = QtWidgets.QComboBox(self)
        self.blocker_filter_combo.addItem("全部阻碍", "all")
        self.blocker_filter_combo.addItem("疑似多余片段", "extra_clip")
        self.blocker_filter_combo.addItem("未处理缺段", "missing")
        blocker_toolbar.addWidget(self.blocker_filter_combo)
        self.blocker_count_label = QtWidgets.QLabel(self)
        blocker_toolbar.addWidget(self.blocker_count_label)
        self.locate_blocker_button = QtWidgets.QPushButton("定位", self)
        self.exclude_blocker_button = QtWidgets.QPushButton("排除此片段", self)
        self.approve_blocker_button = QtWidgets.QPushButton("确认保留", self)
        self.approve_blocker_button.setObjectName("editorAction")
        self.exclude_blocker_button.setToolTip("只从本次成片排除所选多余片段，不删除原文件。")
        self.approve_blocker_button.setToolTip("请先试听；确认此片段确实需要保留后，解除它的导出阻碍。")
        for button in (self.locate_blocker_button, self.exclude_blocker_button, self.approve_blocker_button):
            blocker_toolbar.addWidget(button)
        self.blocker_tree = QtWidgets.QTreeWidget(self)
        self.blocker_tree.setObjectName("editorBlockers")
        self.blocker_tree.setColumnCount(3)
        self.blocker_tree.setHeaderLabels(["问题", "任务", "具体片段 / 缺失原文（点击定位）"])
        self.blocker_tree.setRootIsDecorated(False)
        self.blocker_tree.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.blocker_tree.setTextElideMode(QtCore.Qt.ElideRight)
        self.blocker_tree.setColumnWidth(0, 115)
        self.blocker_tree.setColumnWidth(1, 240)
        self.blocker_tree.header().setStretchLastSection(True)
        self.blocker_tree.setToolTip("仅显示当前真正阻碍导出的项目；悬停查看完整文件名和原因。")
        blocker_layout.addWidget(self.blocker_tree)
        layout.addWidget(self.blocker_panel)
        self.blocker_filter_combo.currentIndexChanged.connect(self._populate_blocker_list)
        self.blocker_tree.currentItemChanged.connect(self._update_blocker_actions)
        self.blocker_tree.itemClicked.connect(lambda *_: self._locate_selected_blocker())
        self.blocker_tree.itemActivated.connect(lambda *_: self._locate_selected_blocker())
        self.locate_blocker_button.clicked.connect(self._locate_selected_blocker)
        self.exclude_blocker_button.clicked.connect(self._exclude_selected_blocker)
        self.approve_blocker_button.clicked.connect(self._approve_selected_blocker)

        self.main_splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical, self)
        table_page = QtWidgets.QWidget(self.main_splitter)
        table_layout = QtWidgets.QVBoxLayout(table_page)
        table_layout.setContentsMargins(0, 0, 0, 0)
        review_toolbar = QtWidgets.QHBoxLayout()
        self.problem_only_checkbox = QtWidgets.QCheckBox("只看需要核对的片段", table_page)
        self.previous_problem_button = QtWidgets.QPushButton("◀ 上一个问题", table_page)
        self.next_problem_button = QtWidgets.QPushButton("下一个问题 ▶", table_page)
        self.problem_position_label = QtWidgets.QLabel("", table_page)
        self.problem_only_checkbox.setToolTip(
            "隐藏完全通过的片段；取消勾选即可查看全部视频"
        )
        self.previous_problem_button.setToolTip("快捷键：Shift+F8")
        self.next_problem_button.setToolTip("快捷键：F8")
        review_toolbar.addWidget(self.problem_only_checkbox)
        review_toolbar.addSpacing(12)
        review_toolbar.addWidget(self.previous_problem_button)
        review_toolbar.addWidget(self.next_problem_button)
        review_toolbar.addWidget(self.problem_position_label)
        review_toolbar.addStretch(1)
        table_layout.addLayout(review_toolbar)

        self.table = QtWidgets.QTableWidget(table_page)
        self.table.setColumnCount(12)
        self.table.setHorizontalHeaderLabels([
            "生成", "顺序", "任务", "视频片段", "结果", "相似度", "起点/秒", "终点/秒",
            "预计删除/秒", "问题", "任务正确文案", "视频识别内容",
        ])
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.cellDoubleClicked.connect(self._cell_double_clicked)
        self.table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._clip_context_menu)
        self.table.currentCellChanged.connect(self._load_clip_detail)
        self.table.currentCellChanged.connect(
            lambda _row, _column, _old_row, _old_column: self._update_problem_position()
        )
        self._populate_clip_table()
        self._problem_rows = self._collect_problem_rows()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(self.COL_FILE, QtWidgets.QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setColumnHidden(self.COL_EXPECTED, True)
        self.table.setColumnHidden(self.COL_RECOGNIZED, True)
        table_layout.addWidget(self.table, 1)
        self.main_splitter.addWidget(table_page)

        self.detail_tabs = QtWidgets.QTabWidget(self.main_splitter)
        clip_detail = QtWidgets.QWidget(self.detail_tabs)
        clip_detail_layout = QtWidgets.QVBoxLayout(clip_detail)
        clip_detail_layout.setContentsMargins(7, 7, 7, 7)
        self.detail_title = WrappedHint("请在上方选择一个视频片段", clip_detail)
        self.detail_title.setWordWrap(True)
        self.detail_title.setStyleSheet("font-weight:600;")
        clip_detail_layout.addWidget(self.detail_title)

        text_splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal, clip_detail)
        expected_group = QtWidgets.QGroupBox("任务正确文案（可修改）", text_splitter)
        expected_layout = QtWidgets.QVBoxLayout(expected_group)
        self.detail_expected = QtWidgets.QPlainTextEdit(expected_group)
        self.detail_expected.setPlaceholderText("此片段没有可靠对应文案")
        self.detail_expected.textChanged.connect(self._detail_expected_changed)
        expected_layout.addWidget(self.detail_expected)
        recognized_group = QtWidgets.QGroupBox("视频实际识别内容（只读）", text_splitter)
        recognized_layout = QtWidgets.QVBoxLayout(recognized_group)
        self.detail_recognized = QtWidgets.QPlainTextEdit(recognized_group)
        self.detail_recognized.setReadOnly(True)
        recognized_layout.addWidget(self.detail_recognized)
        text_splitter.addWidget(expected_group)
        text_splitter.addWidget(recognized_group)
        text_splitter.setSizes([700, 700])
        clip_detail_layout.addWidget(text_splitter, 1)

        self.detail_diff = QtWidgets.QTextBrowser(clip_detail)
        self.detail_diff.setOpenExternalLinks(False)
        self.detail_diff.setMaximumHeight(125)
        self.detail_diff.setPlaceholderText("选择片段后显示逐词差异")
        clip_detail_layout.addWidget(self.detail_diff)

        issue_header = QtWidgets.QHBoxLayout()
        issue_header.addWidget(QtWidgets.QLabel(
            "具体问题与自动裁切依据（双击问题可试听附近时间）", clip_detail
        ))
        issue_header.addStretch(1)
        self.acknowledge_clip_button = QtWidgets.QPushButton(
            "✓ 标记本片段已核对", clip_detail
        )
        self.clear_clip_acknowledgement_button = QtWidgets.QPushButton(
            "撤销核对标记", clip_detail
        )
        self.preview_issue_button = QtWidgets.QPushButton("试听选中问题", clip_detail)
        self.acknowledge_clip_button.setToolTip(
            "确认当前片段可以使用；保存后会从“只看问题”列表移除"
        )
        self.acknowledge_clip_button.clicked.connect(
            lambda: self._set_clip_acknowledged(True)
        )
        self.clear_clip_acknowledgement_button.clicked.connect(
            lambda: self._set_clip_acknowledged(False)
        )
        self.preview_issue_button.clicked.connect(self.preview_selected_issue)
        issue_header.addWidget(self.acknowledge_clip_button)
        issue_header.addWidget(self.clear_clip_acknowledgement_button)
        issue_header.addWidget(self.preview_issue_button)
        clip_detail_layout.addLayout(issue_header)
        self.issue_tree = QtWidgets.QTreeWidget(clip_detail)
        self.issue_tree.setColumnCount(7)
        self.issue_tree.setHeaderLabels([
            "级别", "时间", "文案行", "问题类型", "正确内容", "识别内容", "具体说明",
        ])
        self.issue_tree.setRootIsDecorated(False)
        self.issue_tree.setAlternatingRowColors(True)
        self.issue_tree.itemDoubleClicked.connect(
            lambda _item, _column: self.preview_selected_issue()
        )
        issue_tree_header = self.issue_tree.header()
        issue_tree_header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        issue_tree_header.setSectionResizeMode(6, QtWidgets.QHeaderView.Stretch)
        clip_detail_layout.addWidget(self.issue_tree, 2)
        self.detail_tabs.addTab(clip_detail, "所选片段完整核对")

        missing_page = QtWidgets.QWidget(self.detail_tabs)
        missing_layout = QtWidgets.QVBoxLayout(missing_page)
        self.missing_tree = QtWidgets.QTreeWidget(missing_page)
        self.missing_tree.setColumnCount(5)
        self.missing_tree.setHeaderLabels([
            "级别", "任务", "原文位置", "未覆盖原文", "相邻片段与说明",
        ])
        self.missing_tree.setRootIsDecorated(False)
        missing_header = self.missing_tree.header()
        missing_header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        missing_header.setSectionResizeMode(3, QtWidgets.QHeaderView.Stretch)
        missing_header.setSectionResizeMode(4, QtWidgets.QHeaderView.Stretch)
        missing_layout.addWidget(self.missing_tree)
        missing_actions = QtWidgets.QHBoxLayout()
        self.approve_missing_button = QtWidgets.QPushButton(
            "人工确认：这个任务没问题", missing_page
        )
        self.skip_missing_button = QtWidgets.QPushButton(
            "暂缓这个任务，先导出其余任务", missing_page
        )
        self.clear_missing_decision_button = QtWidgets.QPushButton(
            "清除所选决定", missing_page
        )
        self.preview_missing_before_button = QtWidgets.QPushButton(
            "试听缺口前一段", missing_page
        )
        self.preview_missing_after_button = QtWidgets.QPushButton(
            "试听缺口后一段", missing_page
        )
        self.approve_missing_button.setToolTip(
            "只在你试听后确认识别误报时使用；视频选择或裁切变化后，本决定自动失效"
        )
        self.skip_missing_button.setToolTip(
            "这个任务本次不导出，并保存到“工具 → 待处理智能剪辑”"
        )
        self.approve_missing_button.clicked.connect(
            lambda: self._set_missing_decision("approved")
        )
        self.skip_missing_button.clicked.connect(
            lambda: self._set_missing_decision("skipped")
        )
        self.clear_missing_decision_button.clicked.connect(
            lambda: self._set_missing_decision("")
        )
        self.preview_missing_before_button.clicked.connect(
            lambda: self.preview_missing_neighbor("previous")
        )
        self.preview_missing_after_button.clicked.connect(
            lambda: self.preview_missing_neighbor("following")
        )
        missing_actions.addWidget(self.preview_missing_before_button)
        missing_actions.addWidget(self.preview_missing_after_button)
        missing_actions.addSpacing(12)
        missing_actions.addWidget(self.approve_missing_button)
        missing_actions.addWidget(self.skip_missing_button)
        missing_actions.addWidget(self.clear_missing_decision_button)
        missing_actions.addStretch(1)
        missing_layout.addLayout(missing_actions)
        self.coverage_tab_index = self.detail_tabs.addTab(
            missing_page,
            "缺段 / 识别未覆盖",
        )
        self.main_splitter.addWidget(self.detail_tabs)
        self.main_splitter.setSizes([330, 420])
        self.review_mode_tabs = QtWidgets.QTabWidget(self)
        self.review_mode_tabs.setObjectName("editorModes")
        self.review_mode_tabs.tabBar().setObjectName("editorModeBar")
        self.timeline_review = SmartVideoTimelineReview(
            self.bundle,
            self.review_mode_tabs,
            save_subtitle_defaults=save_subtitle_defaults,
            save_breath_defaults=save_breath_defaults,
            import_services=workflow_services,
        )
        self.timeline_tab_index = self.review_mode_tabs.addTab(
            self.timeline_review, "时间线核对"
        )
        self.advanced_tab_index = self.review_mode_tabs.addTab(
            self.main_splitter, "表格精调"
        )
        self.timeline_review.clipSelected.connect(self._select_table_clip)
        self.timeline_review.acknowledgeRequested.connect(
            self._acknowledge_clip_from_timeline
        )
        self.timeline_review.taskDecisionRequested.connect(
            self._set_missing_decision_from_timeline
        )
        self.timeline_review.markerSelected.connect(self._timeline_marker_selected)
        self.timeline_review.orderChanged.connect(self._timeline_task_changed)
        self.timeline_review.openAdvancedRequested.connect(
            self._open_advanced_review
        )
        self.timeline_review.reanalysisRequested.connect(self._request_task_reanalysis)
        self.timeline_review.reanalysisCancelRequested.connect(self._cancel_task_reanalysis)
        self.timeline_review.set_task_refresh_available(callable(reanalyze_task))
        self.review_mode_tabs.currentChanged.connect(self._review_mode_changed)
        layout.addWidget(self.review_mode_tabs, 1)

        hint = WrappedHint(
            "双击“视频片段”可播放原视频。识别内容只用于校时和核对；"
            "最终 SRT 使用“任务正确文案”。点击取消不会丢失分析报告，下次会复用识别缓存。",
            self,
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#666;")
        layout.addWidget(hint)

        footer = surface(QtWidgets.QWidget(self), "editorFooter")
        footer_layout = QtWidgets.QVBoxLayout(footer)
        footer_layout.setContentsMargins(9, 4, 9, 4)
        footer_layout.setSpacing(4)
        export_row = QtWidgets.QHBoxLayout()
        export_label = QtWidgets.QLabel("导出方式", self)
        export_label.setObjectName("editorSectionTitle")
        export_row.addWidget(export_label)
        self.export_mode_combo = QtWidgets.QComboBox(self)
        self.export_mode_combo.addItem("导出到达芬奇", "resolve")
        self.export_mode_combo.addItem("合并视频 + SRT", "joined")
        self.export_mode_combo.addItem("导出分段视频（不拼接）", "segments")
        self.export_mode_combo.addItem("仅导出 SRT", "srt_only")
        self.export_mode_combo.addItem("仅导出合并视频（无字幕）", "video_only")
        self.export_mode_combo.setToolTip(
            "达芬奇：使用核对后的原素材和保留区间，选择目标时间线后自动放置。\n"
            "分段模式按核对后的顺序，每个保留的原视频输出一个编号 MP4；应用气口和手动裁切。"
            "不合并不同片段、不生成 SRT、不改原视频。\n"
            "仅 SRT：按当前核对后的顺序、裁切和气口导出字幕，不生成视频，不重新识别；视频后处理不适用。\n"
            "仅导出合并视频：输出一条完整 MP4，保留剪辑与接缝补画面，不加载字幕模型、不生成 SRT。"
        )
        self.export_mode_combo.setCurrentIndex(max(0, self.export_mode_combo.findData(self.bundle.get("settings", {}).get("export_mode", "resolve"))))
        export_row.addWidget(self.export_mode_combo)
        from .seam_cover_ui import SeamCoverControls
        self.seam_cover_controls = SeamCoverControls(self.bundle.get("settings", {}), self, compact=True)
        export_row.addWidget(self.seam_cover_controls)
        from .postprocess_ui import PostprocessControls
        self.postprocess_controls = PostprocessControls(self.bundle.get("settings", {}), workflow_services, self)
        export_row.addWidget(self.postprocess_controls, 1)
        export_row.addStretch(1)

        footer_layout.addLayout(export_row)
        button_layout = QtWidgets.QHBoxLayout()
        self.export_readiness = WrappedHint(self)
        self.export_readiness.setObjectName("editorMuted")
        self.export_readiness.setWordWrap(True)
        button_layout.addWidget(self.export_readiness, 1)
        self.next_blocker_button = QtWidgets.QPushButton("下一处阻碍", self)
        self.next_blocker_button.setObjectName("editorAction")
        self.next_blocker_button.setAutoDefault(False)
        self.next_blocker_button.setToolTip("依次定位仍阻碍导出的问题（F7）")
        self.next_blocker_button.clicked.connect(self._cycle_export_blocker)
        self.next_blocker_button.hide()
        button_layout.addWidget(self.next_blocker_button)
        self.track_editor_button = QtWidgets.QPushButton("口播精剪／多轨…", self)
        self.track_editor_button.setAutoDefault(False)
        self.track_editor_button.setToolTip("编辑当前任务：按实际识别词精剪，或加入独立的视频、音频、图片、文字和字幕轨。")
        self.track_editor_button.clicked.connect(self._open_track_editor)
        self.track_editor_button.setEnabled(bool(self.bundle.get("tasks")))
        self._track_editor_services = workflow_services
        button_layout.addWidget(self.track_editor_button)
        self._last_located_blocker = None
        blocker_shortcut = QtGui.QShortcut(QtGui.QKeySequence("F7"), self)
        blocker_shortcut.activated.connect(self.next_blocker_button.click)
        open_button = QtWidgets.QPushButton("打开所选视频", self)
        self.rename_videos_button = QtWidgets.QPushButton("按顺序命名原视频…", self)
        self.rename_videos_button.setToolTip(
            "按当前“顺序”列给原视频文件加上 [01]、[02] 等前缀；会真正修改磁盘文件名。"
        )
        report_button = QtWidgets.QPushButton("打开可读问题报告", self)
        copy_report_button = QtWidgets.QPushButton("复制全部问题", self)
        save_button = QtWidgets.QPushButton("保存核对结果", self)
        self.save_review_button = save_button
        cancel_button = QtWidgets.QPushButton("取消", self)
        self.export_button = QtWidgets.QPushButton("确认并生成视频与 SRT", self)
        self.export_current_button = QtWidgets.QPushButton("后台导出当前任务", self)
        self.export_current_button.setAutoDefault(False)
        self.export_current_button.setVisible(callable(export_current_task))
        self.export_current_button.clicked.connect(self._export_current_task)
        self.single_export_status = WrappedHint(parent=self)
        self.single_export_status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.single_export_status.hide()
        self.export_button.setDefault(True)
        open_button.clicked.connect(self.open_selected_video)
        self.rename_videos_button.clicked.connect(self.rename_source_videos)
        report_button.clicked.connect(self.open_selected_report)
        copy_report_button.clicked.connect(self.copy_problem_report)
        save_button.clicked.connect(self.save_review)
        cancel_button.clicked.connect(self.reject)
        self.export_button.clicked.connect(self.accept)
        self.export_mode_combo.currentIndexChanged.connect(lambda _index: self._refresh_export_blockers())
        button_layout.addWidget(save_button)
        button_layout.addWidget(cancel_button)
        button_layout.addWidget(self.export_current_button)
        button_layout.addWidget(self.export_button)
        footer_layout.addLayout(button_layout)
        layout.addWidget(footer)
        layout.addWidget(self.single_export_status)
        from .review_layout import arrange_review_footer
        arrange_review_footer(self, review_header, (open_button, report_button, copy_report_button, save_button, cancel_button), hint)
        label.setToolTip(label.text())
        label.setText("共 {clip_count} 个片段 · 通过 {green_count} · 需核对 {orange_count} · 严重异常 {pink_count}".format(
            clip_count=summary.get("clip_count", 0), green_count=summary.get("green_count", 0),
            orange_count=summary.get("orange_count", 0), pink_count=summary.get("pink_count", 0)))
        self.table.itemChanged.connect(self._review_item_changed)
        self.problem_only_checkbox.toggled.connect(self._apply_problem_filter)
        self.previous_problem_button.clicked.connect(lambda: self.jump_problem(-1))
        self.next_problem_button.clicked.connect(lambda: self.jump_problem(1))
        self.missing_tree.currentItemChanged.connect(
            lambda _current, _previous: self._update_missing_preview_buttons()
        )
        self.missing_tree.itemDoubleClicked.connect(self._open_extra_clip_from_findings)
        self._next_problem_shortcut = QtWidgets.QShortcut(QtGui.QKeySequence("F8"), self)
        self._previous_problem_shortcut = QtWidgets.QShortcut(
            QtGui.QKeySequence("Shift+F8"), self
        )
        self._next_problem_shortcut.activated.connect(lambda: self.jump_problem(1))
        self._previous_problem_shortcut.activated.connect(lambda: self.jump_problem(-1))
        self._refresh_export_blockers(select_tab=True)
        self.problem_only_checkbox.setChecked(bool(self._problem_rows))
        self.problem_only_checkbox.setEnabled(bool(self._problem_rows))
        self._apply_problem_filter()
        if self._problem_rows:
            self.table.setCurrentCell(self._problem_rows[0], self.COL_FILE)
        elif self.table.rowCount():
            self.table.setCurrentCell(0, self.COL_FILE)
        self.review_mode_tabs.setCurrentIndex(self.timeline_tab_index)
        self.timeline_review.task_combo.currentIndexChanged.connect(self._update_current_export_button)
        self.table.currentCellChanged.connect(self._update_current_export_button)
        self.review_mode_tabs.currentChanged.connect(self._update_current_export_button)
        if self._export_blockers:
            self._locate_selected_blocker()

    @QtCore.pyqtSlot(int)
    def _request_task_reanalysis(self, task_index):
        if self._task_refresh_running or self._closing or not callable(self._reanalyze_task_callback):
            return
        try:
            self._task_refresh_generation += 1
            handle = self._reanalyze_task_callback(self, task_index)
            if handle is None:
                return
            from model.BackgroundTasks import BackgroundTaskHandle
            if not isinstance(handle, BackgroundTaskHandle):
                raise TypeError("任务刷新必须由主程序后台任务管理，不能返回窗口自建线程。")
            self._task_refresh_handle, self._task_refresh_applied = handle, False
            handle.progressChanged.connect(self._task_reanalysis_progress)
            handle.failed.connect(self._task_reanalysis_failed)
            handle.finished.connect(self._task_reanalysis_finished)
            self._set_task_refresh_running(True)
            self.task_refresh_status.setText("当前任务已加入后台分析；可取消刷新，关闭本窗口也不会丢失任务。")
        except Exception as error:
            QtWidgets.QMessageBox.warning(self, "不能刷新当前任务", str(error))

    def _set_task_refresh_running(self, running):
        self._task_refresh_running = bool(running)
        self.timeline_review.set_task_refresh_state(running)
        self.track_editor_button.setEnabled(not running and bool(self.bundle.get("tasks")))
        self.main_splitter.setEnabled(not running)
        self.blocker_panel.setEnabled(not running)
        self.blocker_controls.setEnabled(not running)
        self.rename_videos_button.setEnabled(not running)
        self.save_review_button.setEnabled(not running)
        self.postprocess_controls.setEnabled(not running)
        self.timeline_review.body_splitter.setEnabled(not running)
        self.timeline_review.timeline_scroll.setEnabled(not running)
        self.timeline_review.clip_actions_menu.setEnabled(not running)
        self.timeline_review.view_actions_menu.setEnabled(not running)
        self._refresh_export_blockers()

    @QtCore.pyqtSlot()
    def _cancel_task_reanalysis(self):
        try:
            if self._task_refresh_handle is not None and self._task_refresh_handle.isRunning():
                self.timeline_review.set_task_refresh_state(True, canceling=True)
                self.task_refresh_status.setText("已请求取消刷新，原核对结果保留；等待当前安全步骤结束。")
                self._task_refresh_handle.requestInterruption()
        except Exception as error:
            QtWidgets.QMessageBox.warning(self, "取消刷新未完成", str(error))

    @QtCore.pyqtSlot(str, object)
    def _task_reanalysis_progress(self, message, _percent):
        if not self._closing and self._task_refresh_running:
            self.task_refresh_status.setText(str(message)[:180])
            self.task_refresh_status.setToolTip(str(message))

    @QtCore.pyqtSlot(str)
    def _task_reanalysis_failed(self, message):
        if self._closing:
            return
        try:
            handle = self._task_refresh_handle
            if handle is not None and handle.manager.get(handle.task_id)["status"] == "canceled":
                self.task_refresh_status.setText("已取消刷新，原核对结果保留。")
                return
            self.task_refresh_status.setText("刷新失败，原核对结果保留：" + str(message))
            QtWidgets.QMessageBox.warning(self, "当前任务刷新失败", "没有替换原核对结果。\n\n" + str(message))
        except Exception:
            logging.getLogger(__name__).exception("显示智能剪辑刷新失败提示时出错")

    @QtCore.pyqtSlot()
    def _task_reanalysis_finished(self):
        if self._closing or self._task_refresh_handle is None:
            return
        try:
            status = self._task_refresh_handle.manager.get(self._task_refresh_handle.task_id)["status"]
            self._task_refresh_handle = None
            self._set_task_refresh_running(False)
            if status == "canceled":
                self.task_refresh_status.setText("已取消刷新，原核对结果保留。")
            elif status == "succeeded":
                self.task_refresh_status.setText("当前任务已刷新；其他任务的核对修改未变。" if self._task_refresh_applied else
                    "分析已完成，但结果未能应用；原结果保留，新结果可从后台任务打开。")
        except Exception as error:
            self.task_refresh_status.setText("刷新状态恢复失败，请关闭后从后台结果重新打开：" + str(error))

    def apply_task_reanalysis(self, task_index, result, generation):
        if QtCore.QThread.currentThread() != self.thread():
            raise RuntimeError("核对界面刷新必须通过主线程结果信号处理。")
        if self._closing or not self.isVisible() or generation != self._task_refresh_generation:
            return False
        from .review_reanalysis import merge_task_result
        updated = merge_task_result(self.bundle, task_index, result)
        # Replacing a file at the SAME path must reload its decoder and aspect,
        # not just seek the old paused/preloaded stream.
        self.timeline_review.player.reset_source()
        for clip in updated['tasks'][task_index]['clips']:
            self.timeline_review._media_aspect_cache.pop(str(clip.get('source') or ''), None)
        previous_signals, self._loading_detail = self.table.blockSignals(True), True
        try:
            self.bundle = updated
            self._populate_clip_table()
            self._problem_rows = self._collect_problem_rows()
        finally:
            self.table.blockSignals(previous_signals)
            self._loading_detail = False
        summary = updated["summary"]
        self.summary_label.setText("共 {clip_count} 个片段 · 通过 {green_count} · 需核对 {orange_count} · 严重异常 {pink_count}".format(**summary))
        self._refresh_export_blockers()
        self.timeline_review.refresh(updated, preserve_time=False)
        self.timeline_review._select_task_index(task_index)
        if updated["tasks"][task_index].get("clips"):
            self._select_table_clip(task_index, 0)
        self._task_refresh_applied = True
        return True

    def _populate_clip_table(self):
        rows = [
            (task_index, clip_index, task, clip)
            for task_index, task in enumerate(self.bundle.get("tasks", []))
            for clip_index, clip in enumerate(task.get("clips", []))
        ]
        self.table.setRowCount(len(rows))
        for row, (task_index, clip_index, task, clip) in enumerate(rows):
            include_item = QtWidgets.QTableWidgetItem()
            include_item.setFlags(
                (include_item.flags() | QtCore.Qt.ItemIsUserCheckable)
                & ~QtCore.Qt.ItemIsEditable
            )
            include_item.setCheckState(
                QtCore.Qt.Checked if clip.get("included", True) else QtCore.Qt.Unchecked
            )
            include_item.setData(QtCore.Qt.UserRole, (task_index, clip_index))
            self.table.setItem(row, self.COL_INCLUDE, include_item)
            self.table.setItem(
                row,
                self.COL_ORDER,
                QtWidgets.QTableWidgetItem(str(clip.get("export_order", clip_index + 1))),
            )
            self.table.setItem(row, self.COL_TASK, _read_only_item(task.get("label", "")))
            self.table.setItem(
                row,
                self.COL_FILE,
                _read_only_item(clip.get("file_name", ""), clip.get("source", "")),
            )
            status = str(clip.get("status") or "pink")
            reviewed = bool(clip.get("review_acknowledged"))
            status_item = _read_only_item(
                "人工已核对" if reviewed else STATUS_TEXT.get(status, status)
            )
            status_item.setBackground(QtGui.QColor(
                STATUS_COLORS["green"]
                if reviewed
                else STATUS_COLORS.get(status, "#FFFFFF")
            ))
            status_item.setToolTip(str(clip.get("issue_reason") or ""))
            self.table.setItem(row, self.COL_STATUS, status_item)
            self.table.setItem(
                row,
                self.COL_SCORE,
                _read_only_item(f"{float(clip.get('similarity') or 0.0) * 100:.1f}%"),
            )
            self.table.setItem(row, self.COL_START, QtWidgets.QTableWidgetItem(
                f"{float(clip.get('trim_start') or 0.0):.3f}"
            ))
            self.table.setItem(row, self.COL_END, QtWidgets.QTableWidgetItem(
                f"{float(clip.get('trim_end') or 0.0):.3f}"
            ))
            self.table.setItem(
                row,
                self.COL_REMOVED,
                _read_only_item(f"{float(clip.get('removed_seconds') or 0.0):.2f}"),
            )
            problem_count = sum(
                issue.get("severity") != "info"
                for issue in clip.get("issues", [])
            )
            self.table.setItem(
                row,
                self.COL_ISSUES,
                _read_only_item(str(problem_count) if problem_count else "—"),
            )
            self.table.setItem(
                row, self.COL_EXPECTED, QtWidgets.QTableWidgetItem(clip.get("expected_text", ""))
            )
            recognized = _read_only_item(clip.get("recognized_text", ""))
            recognized.setToolTip(str(clip.get("recognized_text") or ""))
            self.table.setItem(row, self.COL_RECOGNIZED, recognized)

    @staticmethod
    def _blocker_key(block):
        return (
            block.get("task_index"), block.get("kind"), block.get("clip_index"),
            block.get("script_word_start"), block.get("script_word_end"),
            block.get("text"),
        )

    def _selected_export_blocker(self):
        item = self.blocker_tree.currentItem()
        block = item.data(0, QtCore.Qt.UserRole) if item else None
        return block if isinstance(block, dict) else None

    def _populate_blocker_list(self, _index=None):
        selected = self._selected_export_blocker()
        selected_key = self._blocker_key(selected) if selected else None
        mode = str(self.blocker_filter_combo.currentData() or "all")
        visible = [
            block for block in self._export_blockers
            if mode == "all"
            or (mode == "extra_clip" and block.get("kind") == "extra_clip")
            or (mode == "missing" and block.get("kind") != "extra_clip")
        ]
        self.blocker_tree.blockSignals(True)
        try:
            self.blocker_tree.clear()
            selected_item = None
            for block in visible:
                extra = block.get("kind") == "extra_clip"
                content = str(block.get("file_name") if extra else block.get("text") or "")
                item = QtWidgets.QTreeWidgetItem([
                    "疑似多余片段" if extra else "未处理缺段",
                    str(block.get("task_label") or "任务"), content,
                ])
                item.setData(0, QtCore.Qt.UserRole, copy.deepcopy(block))
                tooltip = "\n".join([
                    str(block.get("task_label") or "任务"), content,
                    str(block.get("issue_reason") or ""),
                ])
                for column in range(3):
                    item.setToolTip(column, tooltip)
                self.blocker_tree.addTopLevelItem(item)
                if self._blocker_key(block) == selected_key:
                    selected_item = item
            if visible:
                self.blocker_tree.setCurrentItem(selected_item or self.blocker_tree.topLevelItem(0))
            else:
                item = QtWidgets.QTreeWidgetItem(["—", "", "当前筛选下没有导出阻碍"])
                item.setFlags(item.flags() & ~QtCore.Qt.ItemIsSelectable)
                self.blocker_tree.addTopLevelItem(item)
        finally:
            self.blocker_tree.blockSignals(False)
        row_height = self.blocker_tree.sizeHintForRow(0)
        visible_rows = max(1, min(2, len(visible)))
        self.blocker_tree.setFixedHeight(
            self.blocker_tree.header().sizeHint().height()
            + max(row_height, self.blocker_tree.fontMetrics().height() + 2) * visible_rows
            + 2 * self.blocker_tree.frameWidth()
        )
        self.blocker_count_label.setText(f"显示 {len(visible)} / 共 {len(self._export_blockers)} 项")
        self.blocker_panel.setVisible(bool(self._export_blockers))
        self.blocker_controls.setVisible(bool(self._export_blockers))
        self._update_blocker_actions()

    def _update_blocker_actions(self, *_args):
        block = self._selected_export_blocker()
        extra = bool(block and block.get("kind") == "extra_clip")
        self.locate_blocker_button.setEnabled(bool(block))
        self.exclude_blocker_button.setEnabled(extra)
        self.approve_blocker_button.setEnabled(extra)

    def _locate_selected_blocker(self):
        block = self._selected_export_blocker()
        if block is None:
            return
        self._last_located_blocker = self._blocker_key(block)
        self.review_mode_tabs.setCurrentIndex(self.timeline_tab_index)
        self.timeline_review.select_export_blocker(block)

    def _cycle_export_blocker(self):
        if not self._export_blockers or self._task_refresh_running:
            return
        # The footer navigates the complete queue, including categories hidden
        # by the separate problem-list filter.
        self.blocker_filter_combo.setCurrentIndex(self.blocker_filter_combo.findData("all"))
        keys = [self._blocker_key(block) for block in self._export_blockers]
        last = self._last_located_blocker
        index = (keys.index(last) + 1) % len(keys) if last in keys else 0
        self.blocker_tree.setCurrentItem(self.blocker_tree.topLevelItem(index))
        self._locate_selected_blocker()

    def _exclude_selected_blocker(self):
        block = self._selected_export_blocker()
        if block is None or block.get("kind") != "extra_clip":
            return
        self._locate_selected_blocker()
        self.timeline_review._set_clip_included(int(block["clip_index"]), False)

    def _approve_selected_blocker(self):
        block = self._selected_export_blocker()
        if block is None or block.get("kind") != "extra_clip":
            return
        self._acknowledge_clip_from_timeline(int(block["task_index"]), int(block["clip_index"]))

    def _row_for_clip(self, task_index, clip_index):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, self.COL_INCLUDE)
            if item is None:
                continue
            if item.data(QtCore.Qt.UserRole) == (task_index, clip_index):
                return row
        return -1

    def _select_table_clip(self, task_index, clip_index):
        row = self._row_for_clip(task_index, clip_index)
        if row >= 0 and row != self.table.currentRow():
            self.table.setCurrentCell(row, self.COL_FILE)

    def _acknowledge_clip_from_timeline(self, task_index, clip_index):
        row = self._row_for_clip(task_index, clip_index)
        if row < 0:
            return
        self.table.setCurrentCell(row, self.COL_FILE)
        self._set_clip_acknowledged(True)
        self.timeline_review.refresh(self.bundle, preserve_time=True)

    def _timeline_marker_selected(self, marker):
        if marker.get("kind") not in {"missing", "unverified"}:
            return
        block = marker.get("block") or {}
        for index in range(self.missing_tree.topLevelItemCount()):
            item = self.missing_tree.topLevelItem(index)
            value = item.data(0, QtCore.Qt.UserRole)
            if isinstance(value, dict) and value.get("text") == block.get("text"):
                self.missing_tree.setCurrentItem(item)
                break

    def _timeline_task_changed(self, task_index):
        clips = self.bundle.get("tasks", [])[task_index].get("clips", [])
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                include_item = self.table.item(row, self.COL_INCLUDE)
                if include_item is None:
                    continue
                row_task, clip_index = include_item.data(QtCore.Qt.UserRole)
                if int(row_task) != int(task_index) or clip_index >= len(clips):
                    continue
                clip = clips[clip_index]
                include_item.setCheckState(
                    QtCore.Qt.Checked
                    if clip.get("included", True)
                    else QtCore.Qt.Unchecked
                )
                self.table.item(row, self.COL_ORDER).setText(
                    str(clip.get("export_order", clip_index + 1))
                )
                self.table.item(row, self.COL_START).setText(
                    f"{float(clip.get('trim_start') or 0.0):.3f}"
                )
                self.table.item(row, self.COL_END).setText(
                    f"{float(clip.get('trim_end') or 0.0):.3f}"
                )
                self.table.item(row, self.COL_REMOVED).setText(
                    f"{float(clip.get('removed_seconds') or 0.0):.2f}"
                )
                problem_count = sum(
                    issue.get("severity") != "info"
                    for issue in clip.get("issues", [])
                )
                self.table.item(row, self.COL_ISSUES).setText(
                    str(problem_count) if problem_count else "—"
                )
                self.table.item(row, self.COL_EXPECTED).setText(
                    str(clip.get("expected_text") or "")
                )
                status = str(clip.get("status") or "green")
                reviewed = bool(clip.get("review_acknowledged"))
                status_item = self.table.item(row, self.COL_STATUS)
                status_item.setText(
                    "人工已核对" if reviewed else STATUS_TEXT.get(status, status)
                )
                status_item.setBackground(QtGui.QColor(
                    STATUS_COLORS["green"]
                    if reviewed else STATUS_COLORS.get(status, "#FFFFFF")
                ))
                status_item.setToolTip(str(clip.get("issue_reason") or ""))
        finally:
            self.table.blockSignals(False)
        self._refresh_problem_rows()
        self._refresh_export_blockers(select_tab=False)

    def _open_advanced_review(self):
        self.review_mode_tabs.setCurrentIndex(self.advanced_tab_index)
        marker_item = self.timeline_review.issue_tree.currentItem()
        marker = (
            marker_item.data(0, QtCore.Qt.UserRole)
            if marker_item is not None else None
        )
        if isinstance(marker, dict) and marker.get("kind") in {"missing", "unverified"}:
            self.detail_tabs.setCurrentIndex(self.coverage_tab_index)

    def _open_track_editor(self):
        if self._task_refresh_running or self._closing:
            return
        index = self.timeline_review.task_combo.currentData()
        tasks = self.bundle.get("tasks", [])
        if type(index) is not int or not 0 <= index < len(tasks):
            QtWidgets.QMessageBox.information(self, "口播精剪／多轨", "请选择一个可核对的任务。")
            return
        dialog = None
        try:
            from .advanced_editor_ui import AdvancedEditorDialog
            self.collect()
            self.timeline_review.pause_for_review()
            dialog = AdvancedEditorDialog(tasks[index], self.bundle["settings"], self._track_editor_services, self)
            if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted and dialog.result_task is not None:
                from .advanced_timeline import active_tracks
                tasks[index] = dialog.result_task
                self._timeline_task_changed(index)
                self.timeline_review.refresh(self.bundle, preserve_time=True)
                if active_tracks(tasks[index]) and self.export_mode_combo.currentData() not in {"joined", "video_only"}:
                    self.export_mode_combo.setCurrentIndex(self.export_mode_combo.findData("joined"))
        except (OSError, ValueError, TypeError) as error:
            QtWidgets.QMessageBox.warning(self, "无法打开高级时间线", str(error))
        finally:
            if dialog is not None:
                dialog.deleteLater()

    def _review_mode_changed(self, index):
        if index != self.timeline_tab_index:
            return
        try:
            self.collect()
        except ValueError as error:
            QtWidgets.QMessageBox.warning(self, "核对内容无效", str(error))
            self.review_mode_tabs.setCurrentIndex(self.advanced_tab_index)
            return
        self.timeline_review.refresh(self.bundle, preserve_time=True)
        item = self.table.item(self.table.currentRow(), self.COL_INCLUDE)
        if item is not None:
            task_index, clip_index = item.data(QtCore.Qt.UserRole)
            self.timeline_review.select_clip(task_index, clip_index)

    @staticmethod
    def _coverage_position(block):
        if block.get("kind") == "extra_clip":
            return "疑似多余片段"
        start_line = int(block.get("script_start_line", 0)) + 1
        end_line = int(block.get("script_end_line", 0)) + 1
        line_text = (
            f"第 {start_line} 行"
            if start_line == end_line
            else f"第 {start_line}-{end_line} 行"
        )
        start_word = int(block.get("script_word_start", 0)) + 1
        end_word = int(block.get("script_word_end", start_word - 1)) + 1
        return f"{line_text}（原文词 {start_word}-{end_word}）"

    @staticmethod
    def _coverage_context(block):
        parts = []
        if block.get("previous_clip"):
            parts.append(f"前一片段：{block['previous_clip']}")
        if block.get("following_clip"):
            parts.append(f"后一片段：{block['following_clip']}")
        if block.get("before_text"):
            parts.append(
                "前文：" + str(block["before_text"]).replace("\n", " / ")
            )
        if block.get("after_text"):
            parts.append(
                "后文：" + str(block["after_text"]).replace("\n", " / ")
            )
        parts.append(str(block.get("issue_reason") or ""))
        return "；".join(part for part in parts if part)

    def _collect_problem_rows(self):
        extra_clips = {
            (int(item["task_index"]), int(item["clip_index"]))
            for item in smart_video_extra_clip_findings(self.bundle)
            if item.get("review_decision") != "approved"
        }
        affected_tasks = {
            int(item.get("task_index", -1))
            for item in smart_video_missing_findings(self.bundle)
        }
        for task_index, task in enumerate(self.bundle.get("tasks", [])):
            if task.get("unverified_blocks"):
                affected_tasks.add(task_index)
        result = []
        for row in range(self.table.rowCount()):
            include_item = self.table.item(row, self.COL_INCLUDE)
            data = include_item.data(QtCore.Qt.UserRole) if include_item else None
            clip = self._clip_for_row(row)
            task_index = int(data[0]) if data else -1
            clip_index = int(data[1]) if data else -1
            has_issue = bool(
                clip
                and (
                    (task_index, clip_index) in extra_clips
                    or (
                        not clip.get("review_acknowledged")
                        and (
                            str(clip.get("status") or "green") in {"orange", "pink"}
                            or any(
                                str(issue.get("severity") or "info") in {"orange", "pink"}
                                for issue in clip.get("issues", [])
                            )
                        )
                    )
                )
            )
            if has_issue or task_index in affected_tasks:
                result.append(row)
        return result

    def _visible_problem_rows(self):
        return [row for row in self._problem_rows if not self.table.isRowHidden(row)]

    def _apply_problem_filter(self, *_args):
        only_problems = self.problem_only_checkbox.isChecked()
        problem_rows = set(self._problem_rows)
        for row in range(self.table.rowCount()):
            self.table.setRowHidden(row, only_problems and row not in problem_rows)
        current_row = self.table.currentRow()
        visible = self._visible_problem_rows()
        if only_problems and current_row not in problem_rows and visible:
            self.table.setCurrentCell(visible[0], self.COL_FILE)
        self._update_problem_position()

    def _update_problem_position(self):
        visible = self._visible_problem_rows()
        if not visible:
            self.problem_position_label.setText("没有待核对片段")
            self.previous_problem_button.setEnabled(False)
            self.next_problem_button.setEnabled(False)
            return
        current_row = self.table.currentRow()
        try:
            position = visible.index(current_row) + 1
        except ValueError:
            position = 0
        self.problem_position_label.setText(
            f"问题 {position if position else '—'} / {len(visible)}"
        )
        self.previous_problem_button.setEnabled(True)
        self.next_problem_button.setEnabled(True)

    def jump_problem(self, step=1):
        rows = self._visible_problem_rows()
        if not rows:
            return
        current_row = self.table.currentRow()
        try:
            index = rows.index(current_row)
        except ValueError:
            index = -1 if step >= 0 else 0
        target_row = rows[(index + step) % len(rows)]
        self.table.setCurrentCell(target_row, self.COL_FILE)
        self.table.scrollToItem(
            self.table.item(target_row, self.COL_FILE),
            QtWidgets.QAbstractItemView.PositionAtCenter,
        )
        self.detail_tabs.setCurrentIndex(0)
        for item_index in range(self.issue_tree.topLevelItemCount()):
            item = self.issue_tree.topLevelItem(item_index)
            issue = item.data(0, QtCore.Qt.UserRole)
            if issue and str(issue.get("severity") or "info") != "info":
                self.issue_tree.setCurrentItem(item)
                break
        self._update_problem_position()

    def _refresh_problem_rows(self):
        self._problem_rows = self._collect_problem_rows()
        has_problems = bool(self._problem_rows)
        if not has_problems and self.problem_only_checkbox.isChecked():
            self.problem_only_checkbox.setChecked(False)
        self.problem_only_checkbox.setEnabled(has_problems)
        self._apply_problem_filter()

    def _set_clip_acknowledged(self, acknowledged):
        row = self.table.currentRow()
        clip = self._clip_for_row(row)
        if clip is None:
            return
        try:
            self.collect()
        except ValueError as error:
            QtWidgets.QMessageBox.warning(self, "核对内容无效", str(error))
            return
        if acknowledged:
            clip["review_acknowledged"] = True
        else:
            clip.pop("review_acknowledged", None)
        row_data = self.table.item(row, self.COL_INCLUDE).data(QtCore.Qt.UserRole)
        if row_data and any(
            (item["task_index"], item["clip_index"]) == tuple(row_data)
            for item in smart_video_extra_clip_findings(self.bundle)
        ):
            clip["extra_clip_approved"] = bool(acknowledged)
        status = str(clip.get("status") or "green")
        status_item = self.table.item(row, self.COL_STATUS)
        if status_item is not None:
            status_item.setText(
                "人工已核对" if acknowledged else STATUS_TEXT.get(status, status)
            )
            status_item.setBackground(QtGui.QColor(
                STATUS_COLORS["green"]
                if acknowledged
                else STATUS_COLORS.get(status, "#FFFFFF")
            ))
        try:
            save_analysis_reports(self.bundle)
        except OSError as error:
            QtWidgets.QMessageBox.warning(self, "保存核对标记", str(error))
            return
        self._refresh_export_blockers()
        self._update_clip_review_buttons(clip)
        if acknowledged:
            self.jump_problem(1)

    def _update_clip_review_buttons(self, clip=None):
        clip = clip if clip is not None else self._clip_for_row(self.table.currentRow())
        has_clip = clip is not None
        reviewed = bool(clip and clip.get("review_acknowledged"))
        selected = self.table.item(self.table.currentRow(), self.COL_INCLUDE)
        selected_data = selected.data(QtCore.Qt.UserRole) if selected else None
        extra_clips = {
            (item["task_index"], item["clip_index"])
            for item in smart_video_extra_clip_findings(self.bundle)
            if item.get("review_decision") != "approved"
        }
        needs_review = bool(
            clip and (
                str(clip.get("status") or "green") != "green"
                or (tuple(selected_data) in extra_clips if selected_data else False)
            )
        )
        extra_blocked = bool(selected_data and tuple(selected_data) in extra_clips)
        self.acknowledge_clip_button.setEnabled(
            has_clip and needs_review and (not reviewed or extra_blocked)
        )
        self.clear_clip_acknowledgement_button.setEnabled(has_clip and reviewed)

    def _selected_missing_block(self):
        item = self.missing_tree.currentItem()
        if item is None:
            return None
        block = item.data(0, QtCore.Qt.UserRole + 1)
        return block if isinstance(block, dict) else None

    def _open_extra_clip_from_findings(self, item, _column):
        block = item.data(0, QtCore.Qt.UserRole + 1)
        if not isinstance(block, dict) or block.get("kind") != "extra_clip":
            return
        task_index = int(block["task_index"])
        clip_index = int(block["clip_index"])
        self.timeline_review.select_clip(task_index, clip_index)
        self.review_mode_tabs.setCurrentIndex(self.timeline_tab_index)

    def _missing_neighbor_clip(self, block, side):
        if not isinstance(block, dict):
            return None
        try:
            task_index = int(block.get("task_index", -1))
        except (TypeError, ValueError):
            return None
        tasks = self.bundle.get("tasks", [])
        if task_index < 0 or task_index >= len(tasks):
            return None
        name_field = "previous_clip" if side == "previous" else "following_clip"
        file_name = str(block.get(name_field) or "").strip()
        if not file_name:
            return None
        for clip in tasks[task_index].get("clips", []):
            if str(clip.get("file_name") or "").strip() == file_name:
                return clip
        return None

    def _update_missing_preview_buttons(self):
        block = self._selected_missing_block()
        is_missing = bool(block and block.get("kind") != "extra_clip")
        self.approve_missing_button.setEnabled(is_missing)
        self.skip_missing_button.setEnabled(bool(block))
        self.clear_missing_decision_button.setEnabled(bool(block))
        self.preview_missing_before_button.setEnabled(
            self._missing_neighbor_clip(block, "previous") is not None
        )
        self.preview_missing_after_button.setEnabled(
            self._missing_neighbor_clip(block, "following") is not None
        )

    def preview_missing_neighbor(self, side):
        block = self._selected_missing_block()
        clip = self._missing_neighbor_clip(block, side)
        if clip is None:
            direction = "前" if side == "previous" else "后"
            QtWidgets.QMessageBox.information(
                self, "试听缺段", f"这个缺口没有可试听的{direction}一片段。"
            )
            return
        boundary = float(
            (
                clip.get("trim_end")
                if side == "previous"
                else clip.get("trim_start")
            )
            or 0.0
        )
        original_duration = float(clip.get("original_duration") or 0.0)
        if side == "previous":
            start = max(0.0, boundary - 6.0)
            end = min(original_duration or boundary + 2.0, boundary + 2.0)
        else:
            start = max(0.0, boundary - 2.0)
            end = min(original_duration or boundary + 6.0, boundary + 6.0)
        self._play_clip_range(
            Path(clip.get("source", "")),
            start,
            max(start + 2.0, end),
            boundary,
            "试听缺段",
        )

    def _apply_current_include_states(self):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, self.COL_INCLUDE)
            if item is not None:
                task_index, clip_index = item.data(QtCore.Qt.UserRole)
                task = self.bundle["tasks"][task_index]
                set_smart_video_clip_included(task, clip_index, item.checkState() == QtCore.Qt.Checked)

    def _refresh_export_blockers(self, select_tab=False):
        self._apply_current_include_states()
        mode = self.export_mode_combo.currentData()
        export_label = {"srt_only": "确认并导出 SRT", "segments": "确认并导出分段视频",
                        "video_only": "确认并导出视频", "resolve": "确认并选择达芬奇位置"}.get(mode, "确认并生成视频与 SRT")
        self.postprocess_controls.setEnabled(not self._task_refresh_running and mode not in ("srt_only", "resolve"))
        self.seam_cover_controls.setEnabled(not self._task_refresh_running and self.export_mode_combo.currentData() in ("joined", "video_only"))
        missing_findings = smart_video_missing_findings(self.bundle)
        extra_findings = smart_video_extra_clip_findings(self.bundle)
        findings = missing_findings + extra_findings
        blockers = smart_video_export_blockers(self.bundle)
        self._export_blockers = blockers
        self._populate_blocker_list()
        blocker_keys = {
            (
                block.get("task_label"),
                int(block.get("script_word_start", -1)),
                int(block.get("script_word_end", -1)),
            )
            for block in blockers
        }
        unverified = []
        for task_index, task in enumerate(self.bundle.get("tasks", [])):
            task_label = str(task.get("label") or task.get("task_id") or "任务")
            for block in task.get("unverified_blocks", []):
                key = (
                    task_label,
                    int(block.get("script_word_start", -1)),
                    int(block.get("script_word_end", -1)),
                )
                if key in blocker_keys:
                    continue
                unverified.append({
                    **block,
                    "task_index": task_index,
                    "task_label": task_label,
                })

        self.missing_tree.clear()
        for block, severity, color in (
            [(
                item,
                {
                    "approved": "人工通过",
                    "skipped": "本次暂缓",
                }.get(item.get("review_decision"), "未处理"),
                STATUS_COLORS["green"]
                if item.get("review_decision") == "approved"
                else STATUS_COLORS["orange"]
                if item.get("review_decision") == "skipped"
                else STATUS_COLORS["pink"],
            ) for item in findings]
            + [(item, "必须核对", STATUS_COLORS["orange"]) for item in unverified]
        ):
            row = QtWidgets.QTreeWidgetItem([
                severity,
                str(block.get("task_label") or "任务"),
                self._coverage_position(block),
                str(block.get("text") or ""),
                self._coverage_context(block),
            ])
            brush = QtGui.QBrush(QtGui.QColor(color))
            for column in range(self.missing_tree.columnCount()):
                row.setBackground(column, brush)
            task_index = block.get("task_index", -1)
            row.setData(
                0,
                QtCore.Qt.UserRole,
                int(task_index) if task_index is not None else -1,
            )
            row.setData(0, QtCore.Qt.UserRole + 1, copy.deepcopy(block))
            self.missing_tree.addTopLevelItem(row)
        self.detail_tabs.setTabText(
            self.coverage_tab_index,
            f"缺段 {len(missing_findings)} / 多余 {len(extra_findings)}"
            f"（未处理 {len(blockers)}） / "
            f"边界待核对 {len(unverified)}",
        )
        if self.missing_tree.topLevelItemCount() and self.missing_tree.currentItem() is None:
            self.missing_tree.setCurrentItem(self.missing_tree.topLevelItem(0))
        self._update_missing_preview_buttons()

        blocked = bool(blockers)
        unresolved_missing = sum(item.get("kind") != "extra_clip" for item in blockers)
        unresolved_extra = len(blockers) - unresolved_missing
        self.export_button.setEnabled(not blocked and not self._task_refresh_running
                                      and not self._single_exports and bool(self.bundle.get("tasks")))
        self.export_button.setToolTip(
            "请先处理缺段和疑似多余片段。" if blocked else ""
        )
        skipped_tasks = {
            index for index, task in enumerate(self.bundle.get("tasks", []))
            if smart_video_task_review_decision(task) == "skipped"
        }
        blocked_tasks = {item["task_index"] for item in blockers}
        ready_count = len(self.bundle.get("tasks", [])) - len(skipped_tasks | blocked_tasks)
        self.export_readiness.setText(
            f"待处理 {len(blocked_tasks)} 个任务 · {len(blockers)} 处阻碍"
            f" · 无阻碍 {ready_count} · 已跳过 {len(skipped_tasks)}"
            if blockers else f"可导出 {ready_count} 个任务 · 已跳过 {len(skipped_tasks)}"
        )
        self.next_blocker_button.setVisible(blocked)
        self.next_blocker_button.setEnabled(blocked and not self._task_refresh_running)
        self.blocker_banner.setVisible(bool(findings or skipped_tasks))
        if blocked:
            self.export_button.setText(export_label)
            self.blocker_banner.setStyleSheet(blocker_style(True))
            self.blocker_banner.setText(
                f"不能导出  ·  缺段 {unresolved_missing} 个  ·  多余片段 {unresolved_extra} 个"
            )
            self.blocker_banner.setToolTip("多余片段可排除或确认保留；若整个任务口播或素材有误，可直接跳过当前任务，让其余任务继续生成。")
            if select_tab:
                self.detail_tabs.setCurrentIndex(self.coverage_tab_index)
        elif findings or skipped_tasks:
            approved_tasks = {
                item.get("task_index") for item in findings
                if item.get("review_decision") == "approved"
            }
            self.blocker_banner.setStyleSheet(blocker_style(False))
            self.blocker_banner.setText(
                f"人工核对已完成：缺段通过 {len(approved_tasks)} 个任务，"
                f"本次暂缓 {len(skipped_tasks)} 个任务，"
                f"确认保留疑似多余片段 {sum(item.get('review_decision') == 'approved' for item in extra_findings)} 个。"
            )
            self.export_button.setText(
                "导出其余任务" if skipped_tasks else
                export_label
            )
        else:
            self.export_button.setText(export_label)
        if not blocked and self.bundle.get("tasks") and all(
            smart_video_task_review_decision(task) == "skipped"
            for task in self.bundle["tasks"]
        ):
            self.export_button.setText("保存暂缓并结束")
            self.export_button.setToolTip("本次所有任务均暂缓，保存待处理记录后结束，不生成视频。")
        self._refresh_problem_rows()
        self._update_current_export_button()
        return blockers

    def _set_missing_decision(self, decision):
        item = self.missing_tree.currentItem()
        block = self._selected_missing_block()
        if block and block.get("kind") == "extra_clip" and decision == "approved":
            QtWidgets.QMessageBox.information(
                self, "处理多余片段", "请到时间线右键排除该片段，或试听后在片段详情中标记已核对。"
            )
            return
        task_index = item.data(0, QtCore.Qt.UserRole) if item is not None else -1
        try:
            task_index = int(task_index)
        except (TypeError, ValueError):
            task_index = -1
        if task_index < 0 or task_index >= len(self.bundle.get("tasks", [])):
            QtWidgets.QMessageBox.information(
                self, "处理缺段", "请先选择一条红色、绿色或橙色的缺段记录。"
            )
            return
        self._set_missing_decision_for_task(
            task_index, decision, select_advanced=True
        )

    def _set_missing_decision_from_timeline(self, task_index, decision):
        self._set_missing_decision_for_task(
            task_index, decision, select_advanced=False
        )

    def _set_missing_decision_for_task(
        self, task_index, decision, select_advanced=False
    ):
        self.timeline_review.pause_for_review()
        try:
            task_index = int(task_index)
        except (TypeError, ValueError):
            task_index = -1
        if task_index < 0 or task_index >= len(self.bundle.get("tasks", [])):
            QtWidgets.QMessageBox.information(
                self, "处理缺段", "当前任务不存在，无法保存处理决定。"
            )
            return
        try:
            self.collect(skipping_task_index=task_index if decision == "skipped" else None)
        except ValueError as error:
            QtWidgets.QMessageBox.warning(self, "核对内容无效", str(error))
            return
        task = self.bundle["tasks"][task_index]
        if decision == "approved":
            answer = QtWidgets.QMessageBox.question(
                self,
                "人工确认缺段误报",
                "请确认你已经试听过这个任务，并确定视频内容完整。\n\n"
                "继续后将允许导出，并使用完整任务原文生成 SRT。",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                QtWidgets.QMessageBox.No,
            )
            if answer != QtWidgets.QMessageBox.Yes:
                return
        try:
            set_smart_video_missing_review(task, decision)
            save_analysis_reports(self.bundle)
        except (OSError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, "处理缺段", str(error))
            return
        self._refresh_export_blockers(select_tab=select_advanced)
        self.timeline_review.refresh(self.bundle, preserve_time=True)

    def _review_item_changed(self, item):
        if item is None:
            return
        row = item.row()
        clip = self._clip_for_row(row)
        if (
            clip is not None
            and item.column() == self.COL_INCLUDE
            and clip.get("duplicate_group_id")
        ):
            task = self._task_for_row(row)
            task_index, clip_index = self.table.item(
                row, self.COL_INCLUDE
            ).data(QtCore.Qt.UserRole)
            if item.checkState() == QtCore.Qt.Checked:
                try:
                    select_duplicate_group_clip(
                        task,
                        clip_index,
                        self.bundle.get("settings", {}),
                    )
                except (IndexError, TypeError, ValueError) as error:
                    QtWidgets.QMessageBox.warning(
                        self, "切换重复片段", str(error)
                    )
                self._timeline_task_changed(task_index)
                self.timeline_review.refresh(self.bundle, preserve_time=True)
                self.timeline_review.select_clip(task_index, clip_index)
            elif clip.get("duplicate_selected"):
                self.table.blockSignals(True)
                item.setCheckState(QtCore.Qt.Checked)
                self.table.blockSignals(False)
            return
        if (
            clip is not None
            and (clip.get("review_acknowledged") or clip.get("extra_clip_approved"))
            and item.column() in {
                self.COL_INCLUDE,
                self.COL_ORDER,
                self.COL_START,
                self.COL_END,
                self.COL_EXPECTED,
            }
        ):
            clip.pop("review_acknowledged", None)
            clip.pop("extra_clip_approved", None)
            status = str(clip.get("status") or "green")
            status_item = self.table.item(row, self.COL_STATUS)
            if status_item is not None:
                status_item.setText(STATUS_TEXT.get(status, status))
                status_item.setBackground(QtGui.QColor(
                    STATUS_COLORS.get(status, "#FFFFFF")
                ))
            self._refresh_problem_rows()
            self._update_clip_review_buttons(clip)
        if item.column() == self.COL_INCLUDE:
            self._refresh_export_blockers(select_tab=True)

    def _clip_for_row(self, row):
        item = self.table.item(row, self.COL_INCLUDE)
        if item is None:
            return None
        task_index, clip_index = item.data(QtCore.Qt.UserRole)
        return self.bundle["tasks"][task_index]["clips"][clip_index]

    def _task_for_row(self, row):
        item = self.table.item(row, self.COL_INCLUDE)
        if item is None:
            return None
        task_index, _clip_index = item.data(QtCore.Qt.UserRole)
        return self.bundle["tasks"][task_index]

    def _load_clip_detail(
        self, current_row, _current_column=-1, _previous_row=-1, _previous_column=-1
    ):
        clip = self._clip_for_row(current_row)
        self._loading_detail = True
        try:
            self.issue_tree.clear()
            if clip is None:
                self.detail_title.setText("请在上方选择一个视频片段")
                self.detail_expected.clear()
                self.detail_recognized.clear()
                self.detail_diff.clear()
                return
            threshold = clip.get(
                "silence_threshold_db",
                self.bundle.get("settings", {}).get("silence_threshold_db", -35),
            )
            minimum = clip.get(
                "min_silence_ms",
                self.bundle.get("settings", {}).get("min_silence_ms", 350),
            )
            self.detail_title.setText(
                f"{clip.get('file_name', '')}　｜　{STATUS_TEXT.get(clip.get('status'), clip.get('status', ''))}"
                f"　｜　裁切 {float(clip.get('trim_start') or 0):.3f}-"
                f"{float(clip.get('trim_end') or 0):.3f} 秒 / "
                f"原片 {float(clip.get('original_duration') or 0):.3f} 秒"
                f"　｜　静音阈值 {threshold} dB，最短 {minimum} ms"
            )
            self.detail_expected.setPlainText(str(clip.get("expected_text") or ""))
            self.detail_recognized.setPlainText(str(clip.get("recognized_text") or ""))
            self._refresh_detail_diff()
            severity_text = {
                "info": "裁切依据",
                "orange": "需核对",
                "pink": "严重",
                "green": "轻微",
            }
            severity_color = {
                "info": "#D9EAF7",
                "orange": STATUS_COLORS["orange"],
                "pink": STATUS_COLORS["pink"],
                "green": STATUS_COLORS["green"],
            }
            for issue in clip.get("issues", []):
                start = float(issue.get("start") or 0.0)
                end = float(issue.get("end") or start)
                line_start = issue.get("line_start")
                line_end = issue.get("line_end")
                if line_start is None:
                    line_text = "—"
                elif line_start == line_end or line_end is None:
                    line_text = str(line_start)
                else:
                    line_text = f"{line_start}-{line_end}"
                severity = str(issue.get("severity") or "orange")
                item = QtWidgets.QTreeWidgetItem([
                    severity_text.get(severity, severity),
                    f"{start:.3f}-{end:.3f}s",
                    line_text,
                    str(issue.get("title") or issue.get("kind") or ""),
                    str(issue.get("expected") or ""),
                    str(issue.get("recognized") or ""),
                    str(issue.get("detail") or ""),
                ])
                item.setData(0, QtCore.Qt.UserRole, copy.deepcopy(issue))
                brush = QtGui.QBrush(
                    QtGui.QColor(severity_color.get(severity, "#FFFFFF"))
                )
                for column in range(self.issue_tree.columnCount()):
                    item.setBackground(column, brush)
                self.issue_tree.addTopLevelItem(item)
            for item_index in range(self.issue_tree.topLevelItemCount()):
                item = self.issue_tree.topLevelItem(item_index)
                issue = item.data(0, QtCore.Qt.UserRole)
                if issue and str(issue.get("severity") or "info") != "info":
                    self.issue_tree.setCurrentItem(item)
                    break
            if not clip.get("issues"):
                item = QtWidgets.QTreeWidgetItem([
                    "通过", "—", "—", "未发现问题", "", "",
                    "未发现单词差异，也没有需要人工确认的切点。",
                ])
                brush = QtGui.QBrush(QtGui.QColor(STATUS_COLORS["green"]))
                for column in range(self.issue_tree.columnCount()):
                    item.setBackground(column, brush)
                self.issue_tree.addTopLevelItem(item)
        finally:
            self._loading_detail = False
            self._update_clip_review_buttons(clip)

    def _detail_expected_changed(self):
        if self._loading_detail:
            return
        row = self.table.currentRow()
        if row < 0:
            return
        item = self.table.item(row, self.COL_EXPECTED)
        if item is not None:
            item.setText(self.detail_expected.toPlainText())
        self._refresh_detail_diff()

    def _refresh_detail_diff(self):
        self.detail_diff.setHtml(_comparison_html(
            self.detail_expected.toPlainText(),
            self.detail_recognized.toPlainText(),
        ))

    def _play_clip_range(self, path, start, end, focus_time, title):
        path = Path(path)
        if not path.is_file():
            QtWidgets.QMessageBox.warning(self, title, f"文件不存在：\n{path}")
            return
        start = max(0.0, float(start or 0.0))
        end = max(start + 0.25, float(end or start + 4.0))
        duration = max(0.25, end - start)
        configured = str(
            self.bundle.get("settings", {}).get("ffmpeg_path") or ""
        ).strip()
        ffplay = ""
        if configured:
            sibling = Path(configured).with_name("ffplay.exe")
            if sibling.is_file():
                ffplay = str(sibling)
        ffplay = ffplay or find_cli("ffplay") or ""
        if ffplay:
            QtCore.QProcess.startDetached(ffplay, [
                "-loglevel", "quiet", "-autoexit", "-ss", f"{start:.3f}",
                "-t", f"{duration:.3f}", str(path.resolve()),
            ])
            return
        QtWidgets.QApplication.clipboard().setText(f"{float(focus_time):.3f}")
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path.resolve())))
        QtWidgets.QMessageBox.information(
            self,
            title,
            "没有找到 ffplay，已用默认播放器打开视频。\n"
            f"定位时间 {float(focus_time):.3f} 秒已复制。",
        )

    def preview_selected_issue(self):
        row = self.table.currentRow()
        clip = self._clip_for_row(row)
        if clip is None:
            return
        issue_item = self.issue_tree.currentItem()
        issue = issue_item.data(0, QtCore.Qt.UserRole) if issue_item else None
        focus_time = float((issue or {}).get("start") or 0.0)
        start = max(0.0, focus_time - 1.5)
        end = float((issue or {}).get("end") or focus_time + 3.0) + 1.5
        self._play_clip_range(
            Path(clip.get("source", "")),
            start,
            max(start + 3.0, end),
            focus_time,
            "试听问题",
        )

    def open_selected_report(self):
        row = self.table.currentRow()
        task = self._task_for_row(row)
        if task is None:
            QtWidgets.QMessageBox.information(self, "问题报告", "请先选择一个片段。")
            return
        try:
            self.collect()
            save_analysis_reports(self.bundle)
        except (OSError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, "问题报告", str(error))
            return
        path = Path(task.get("text_report_path") or "")
        if not path.is_file():
            QtWidgets.QMessageBox.warning(self, "问题报告", f"报告不存在：\n{path}")
            return
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path.resolve())))

    def copy_problem_report(self):
        try:
            self.collect()
        except ValueError as error:
            QtWidgets.QMessageBox.warning(self, "复制问题", str(error))
            return
        settings = self.bundle.get("settings", {})
        text = "\n\n".join(
            render_task_problem_report(task, settings).strip()
            for task in self.bundle.get("tasks", [])
        )
        QtWidgets.QApplication.clipboard().setText(text)
        QtWidgets.QMessageBox.information(
            self, "复制问题", "完整问题、时间点和自动裁切依据已复制。"
        )

    def _cell_double_clicked(self, row, column):
        if column == self.COL_FILE:
            self.open_video_for_row(row)

    def open_video_for_row(self, row):
        clip = self._clip_for_row(row)
        if clip is None:
            return
        path = Path(clip.get("source", ""))
        if not path.is_file():
            QtWidgets.QMessageBox.warning(self, "打开视频", f"文件不存在：\n{path}")
            return
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path.resolve())))

    def open_selected_video(self):
        row = self.table.currentRow()
        if row < 0:
            QtWidgets.QMessageBox.information(self, "打开视频", "请先选中一个片段。")
            return
        self.open_video_for_row(row)

    def open_video_location_for_row(self, row):
        clip = self._clip_for_row(row)
        return open_file_location(clip.get("source") if clip else None, self)

    def open_selected_video_location(self, _checked=False):
        return self.open_video_location_for_row(self.table.currentRow())

    def _clip_context_menu(self, position):
        item = self.table.itemAt(position)
        if item is None:
            return
        row = item.row()
        self.table.setCurrentCell(row, self.COL_FILE)
        menu = QtWidgets.QMenu(self.table)
        menu.addAction("打开视频", lambda: self.open_video_for_row(row))
        menu.addAction("打开文件位置", lambda: self.open_video_location_for_row(row))
        menu.exec(self.table.viewport().mapToGlobal(position))

    def rename_source_videos(self):
        try:
            self.collect()
            plan = build_video_rename_plan(self.bundle)
        except (OSError, TypeError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, "视频命名", str(error))
            return
        if not plan:
            QtWidgets.QMessageBox.information(self, "视频命名", "原视频已经按当前顺序命名。")
            return
        examples = "\n".join(
            f"{source.name} → {target.name}" for source, target in plan[:5]
        )
        if len(plan) > 5:
            examples += f"\n……另有 {len(plan) - 5} 个视频"
        answer = QtWidgets.QMessageBox.question(
            self,
            "确认命名原视频",
            f"将重命名 {len(plan)} 个磁盘上的原视频（不改视频内容）：\n\n"
            f"{examples}\n\n继续吗？",
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No,
        )
        if answer != QtWidgets.QMessageBox.Yes:
            return
        self.timeline_review.close_player()
        try:
            apply_video_rename_plan(plan)
        except OSError as error:
            QtWidgets.QMessageBox.warning(self, "视频命名失败", str(error))
            return
        update_bundle_video_paths(self.bundle, plan)
        try:
            refresh_renamed_task_signatures(self.bundle)
        except OSError as error:
            QtWidgets.QMessageBox.warning(
                self, "视频已命名", f"原视频已完成命名，但刷新分析缓存失败：\n{error}"
            )
            return
        for row in range(self.table.rowCount()):
            clip = self._clip_for_row(row)
            if clip is not None:
                item = self.table.item(row, self.COL_FILE)
                item.setText(str(clip.get("file_name") or ""))
                item.setToolTip(str(clip.get("source") or ""))
        self.timeline_review.refresh(self.bundle, preserve_time=True)
        try:
            save_analysis_reports(self.bundle)
        except OSError as error:
            QtWidgets.QMessageBox.warning(
                self, "视频已命名", f"原视频已完成命名，但保存分析报告失败：\n{error}"
            )
            return
        QtWidgets.QMessageBox.information(self, "视频命名", f"已命名 {len(plan)} 个原视频。")

    def collect(self, skipping_task_index=None, *, only_task_index=None):
        self.timeline_review.apply_pending_subtitle_settings()
        self.bundle.setdefault("settings", {})["export_mode"] = self.export_mode_combo.currentData()
        self.bundle["settings"].update(self.postprocess_controls.selection())
        self.bundle["settings"].update(self.seam_cover_controls.selection())
        skipped_tasks = {
            index for index, task in enumerate(self.bundle.get("tasks", []))
            if smart_video_task_review_decision(task) == "skipped"
        }
        for row in range(self.table.rowCount()):
            clip = self._clip_for_row(row)
            include_item = self.table.item(row, self.COL_INCLUDE)
            task_index, _clip_index = include_item.data(QtCore.Qt.UserRole)
            if only_task_index is not None and task_index != only_task_index:
                continue
            # A task-level skip must also be possible while other tasks have
            # unfinished table drafts. Export still collects those normally.
            if skipping_task_index is not None and task_index != skipping_task_index:
                continue
            skip_validation = task_index == skipping_task_index or task_index in skipped_tasks
            try:
                export_order = int(
                    self.table.item(row, self.COL_ORDER).text().strip()
                )
                if export_order < 1:
                    raise ValueError("顺序必须是大于 0 的整数")
                start = float(self.table.item(row, self.COL_START).text().strip())
                end = float(self.table.item(row, self.COL_END).text().strip())
                expected = self.table.item(row, self.COL_EXPECTED).text().strip()
                reviewed_clip = copy.deepcopy(clip) if skip_validation else clip
                apply_clip_review(
                    reviewed_clip,
                    include_item.checkState() == QtCore.Qt.Checked,
                    start,
                    end,
                    expected,
                )
                reviewed_clip["export_order"] = export_order
                if skip_validation:
                    clip.clear()
                    clip.update(reviewed_clip)
            except (TypeError, ValueError) as error:
                # Invalid table drafts must not force a deferred task to be
                # repaired before the rest can export. Keep its stored plan.
                if skip_validation:
                    continue
                self.table.selectRow(row)
                raise ValueError(f"第 {row + 1} 行：{error}") from error
        return self.bundle

    def _current_export_index(self):
        if self.review_mode_tabs.currentIndex() == self.advanced_tab_index:
            item = self.table.item(self.table.currentRow(), self.COL_INCLUDE)
            index = item.data(QtCore.Qt.UserRole)[0] if item is not None else None
        else:
            index = self.timeline_review.task_combo.currentData()
        return index if type(index) is int and 0 <= index < len(self.bundle["tasks"]) else None

    def _update_current_export_button(self, *_args):
        if not callable(self._export_current_callback):
            self.export_current_button.setEnabled(False)
            return
        from .review_reanalysis import task_identity
        index = self._current_export_index()
        enabled = index is not None and not self._task_refresh_running and not self._submitting_single
        if enabled:
            task = self.bundle["tasks"][index]
            enabled = (bool(task.get("task_dir")) and task_identity(task) not in self._single_exports
                       and smart_video_task_review_decision(task) != "skipped")
        self.export_current_button.setEnabled(enabled)

    def _single_export_message(self, message):
        self.single_export_status.setText(message[:200])
        self.single_export_status.setToolTip(message)
        self.single_export_status.show()

    def _task_table_draft(self, task_index):
        columns = (self.COL_ORDER, self.COL_START, self.COL_END, self.COL_EXPECTED)
        return tuple(
            (item.checkState(), *(self.table.item(row, column).text() for column in columns))
            for row in range(self.table.rowCount())
            if (item := self.table.item(row, self.COL_INCLUDE)).data(QtCore.Qt.UserRole)[0] == task_index
        )

    def _export_current_task(self):
        from .review_reanalysis import task_identity
        index = self._current_export_index()
        if index is None or not self.export_current_button.isEnabled():
            return
        self._submitting_single = True
        self._update_current_export_button()
        try:
            self.collect(only_task_index=index)
            task = self.bundle["tasks"][index]
            key = task_identity(task)
            label = str(task.get("label") or task.get("task_id") or "当前任务")
            bundle = copy.deepcopy({**self.bundle, "tasks": [task]})
            bundle["resolve_skipped_ids"] = [
                str(other.get("task_id") or "") for other in self.bundle["tasks"]
                if other.get("task_dir") and Path(other["task_dir"]).parent == Path(task["task_dir"]).parent
                and smart_video_task_review_decision(other) == "skipped"
            ]
            if smart_video_task_review_decision(task) == "skipped":
                raise ValueError("请先清除当前任务的跳过决定。")
            self._validate_export_selection(bundle)
            blockers = smart_video_export_blockers(bundle)
            if blockers:
                raise ValueError(format_smart_video_export_blockers(blockers))
            save_analysis_reports(bundle)
            draft = self._task_table_draft(index)
            handle = self._export_current_callback(bundle, review=self)
            if handle is None:
                return
            self._single_exports[key] = {"task": bundle["tasks"][0], "draft": draft, "label": label}
            self.export_button.setEnabled(False)
            self._single_export_message(f"{label} 已加入后台导出。")
        except (OSError, TypeError, ValueError, RuntimeError) as error:
            self._single_export_message(str(error))
            return
        finally:
            self._submitting_single = False
            self._update_current_export_button()

        dialog = weakref.ref(self)
        result = {}

        def completed(value):
            nonlocal result
            result = value

        def finished():
            handle.completed.disconnect(completed)
            handle.finished.disconnect(finished)
            view = dialog()
            if view is not None and not is_qobject_deleted(view) and not view._closing:
                view._finish_single_export(key, handle.manager.get(handle.task_id), result or {})

        handle.completed.connect(completed)
        handle.finished.connect(finished)

    def _finish_single_export(self, key, state, result):
        entry = self._single_exports[key]
        rows = result.get("rows", ())
        files = result.get("completed", ())
        placed = len(rows) == 1 and rows[0].get("state") == "placed" and not rows[0].get("recovery_unconfirmed")
        published = len(files) == 1 and files[0].get("status") != "skipped"
        if state["status"] == "succeeded" and (published or placed):
            entry["summary"] = result.get("summary", "")
            self._finished_exports.start(0)
            return
        del self._single_exports[key]
        skipped = result.get("skipped") or files
        message = state.get("error") or (skipped[0].get("message") if skipped else None) or "本次未生成成品。"
        self._single_export_message(f"{entry['label']} 保留在列表。{message}")
        self._refresh_export_blockers()

    def _remove_exported_tasks(self):
        from .review_reanalysis import task_identity
        if self._closing:
            return
        if (self._task_refresh_running or self._submitting_single or
                QtWidgets.QApplication.activeModalWidget() not in (None, self) or
                self.table.state() == QtWidgets.QAbstractItemView.State.EditingState):
            self._finished_exports.start(250)
            return
        completed = {key: entry for key, entry in self._single_exports.items() if "summary" in entry}
        removed = set()
        for index, task in enumerate(self.bundle["tasks"]):
            entry = completed.get(task_identity(task)) if task.get("task_dir") else None
            if entry is None:
                continue
            if task == entry["task"] and self._task_table_draft(index) == entry["draft"]:
                removed.add(index)
                self._single_export_message(f"{entry['label']} 已完成并移出列表。{entry['summary']}")
            else:
                self._single_export_message(f"{entry['label']} 已导出提交时的版本，之后的修改仍在列表中。{entry['summary']}")
        for key in completed:
            del self._single_exports[key]
        if removed:
            self._remove_task_rows(removed)
        self._refresh_export_blockers()

    def _remove_task_rows(self, removed):
        from .review_reanalysis import analysis_summary
        tasks = self.bundle["tasks"]
        retained = [index for index in range(len(tasks)) if index not in removed]
        remap = {old: new for new, old in enumerate(retained)}
        timeline = self.timeline_review
        previous = timeline.task_index
        same_task = previous in remap
        playing = same_task and timeline.player.is_playing()
        anchor = timeline._manual_delete_anchor
        self.bundle["tasks"] = [tasks[index] for index in retained]
        summary = self.bundle["summary"] = analysis_summary(self.bundle)
        with QtCore.QSignalBlocker(self.table):
            for row in reversed(range(self.table.rowCount())):
                item = self.table.item(row, self.COL_INCLUDE)
                index, clip = item.data(QtCore.Qt.UserRole)
                if index in removed:
                    self.table.removeRow(row)
                else:
                    item.setData(QtCore.Qt.UserRole, (remap[index], clip))
        self._load_clip_detail(self.table.currentRow())
        self.summary_label.setText("共 {clip_count} 个片段 · 通过 {green_count} · 需核对 {orange_count} · 严重异常 {pink_count}".format(**summary))
        timeline.task_index = remap.get(previous, min(previous, len(retained) - 1))
        timeline.refresh(self.bundle, preserve_time=same_task)
        if same_task and timeline.task_combo.currentData() == remap[previous]:
            if anchor is not None:
                timeline._manual_delete_anchor = (remap[previous], *anchor[1:])
                timeline._update_breath_control_state()
            if playing:
                timeline._seek_output(timeline.output_position, autoplay=True)

    def _validate_export_selection(self, bundle):
        from .advanced_timeline import require_layer_export
        export_tasks = [task for task in bundle.get("tasks", [])
                        if smart_video_task_review_decision(task) != "skipped"]
        mode = self.export_mode_combo.currentData()
        require_layer_export(export_tasks, mode)
        self.postprocess_controls.selection(validate=bool(export_tasks) and mode not in ("srt_only", "resolve"))
        self.seam_cover_controls.selection(validate=bool(export_tasks) and mode in ("joined", "video_only"))
        if not bundle.get("tasks") or (export_tasks and not any(
            clip.get("included", True) for task in export_tasks for clip in task.get("clips", [])
        )):
            raise ValueError("至少保留一个需要生成的片段。")

    def save_review(self):
        if self._task_refresh_running:
            return
        try:
            self.collect()
            save_analysis_reports(self.bundle)
        except (OSError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, "保存核对结果", str(error))
            return
        QtWidgets.QMessageBox.information(
            self, "保存核对结果", "已保存到各任务的智能剪辑结果目录。"
        )

    def accept(self):
        if self._single_exports:
            self._single_export_message("已有任务在后台导出。其他任务可以继续逐项提交。")
            return
        if self._task_refresh_running:
            QtWidgets.QMessageBox.information(self, "当前任务正在刷新", "请等待分析完成或取消刷新后，再确认导出。")
            return
        try:
            bundle = self.collect()
            self._validate_export_selection(bundle)
            blockers = smart_video_export_blockers(bundle)
            if blockers:
                save_analysis_reports(bundle)
                self._refresh_export_blockers(select_tab=True)
                QtWidgets.QMessageBox.critical(
                    self,
                    "还有片段问题未处理",
                    "当前核对结果已经保存。请先处理下列缺段或疑似多余片段：\n\n"
                    + format_smart_video_export_blockers(blockers),
                )
                return
            save_analysis_reports(bundle)
        except (OSError, ValueError) as error:
            QtWidgets.QMessageBox.warning(self, "核对内容无效", str(error))
            return
        self.reviewed_bundle = bundle
        self.timeline_review.close_player()
        super().accept()

    def reject(self):
        self._closing = True
        self.timeline_review.close_player()
        super().reject()

    def closeEvent(self, event):
        self._closing = True
        self.timeline_review.close_player()
        super().closeEvent(event)

    @classmethod
    def get_reviewed_bundle(
        cls,
        bundle,
        parent=None,
        save_subtitle_defaults=None,
        save_breath_defaults=None,
        reanalyze_task=None,
        on_closed_bundle=None,
        workflow_services=None,
        default_destination=None,
        export_current_task=None,
    ):
        dialog = cls(
            bundle,
            parent,
            save_subtitle_defaults=save_subtitle_defaults,
            save_breath_defaults=save_breath_defaults,
            reanalyze_task=reanalyze_task,
            workflow_services=workflow_services,
            export_current_task=export_current_task,
        )
        if default_destination is not None:
            index = dialog.export_mode_combo.findData(default_destination)
            if index >= 0:
                dialog.export_mode_combo.setCurrentIndex(index)
        if callable(getattr(workflow_services, "open_workflow_editor", None)):
            from .postprocess_ui import exec_review
            accepted = exec_review(dialog) == QtWidgets.QDialog.Accepted
        else:
            accepted = dialog.exec() == QtWidgets.QDialog.Accepted
        if callable(on_closed_bundle):
            on_closed_bundle(copy.deepcopy(dialog.bundle))
        if accepted:
            return dialog.reviewed_bundle
        return None


class SmartVideoExportResultDialog(QtWidgets.QDialog):
    def __init__(self, result, parent=None):
        super().__init__(parent)
        self.setWindowTitle("智能剪辑完成")
        self.resize(900, 480)
        layout = QtWidgets.QVBoxLayout(self)
        style_dialog(self, layout)
        completed = result.get("completed", [])
        failed = result.get("failed", [])
        skipped = result.get("skipped", [])
        label = QtWidgets.QLabel(
            f"成功 {len(completed)} 个任务，暂缓 {len(skipped)} 个任务，"
            f"失败 {len(failed)} 个任务。"
            "双击成功项可打开导出文件，双击暂缓项可打开任务目录。"
            + ("后处理失败项可双击打开保留的原成片。" if any(item.get("stage") == "postprocess" for item in failed) else "")
            + ("失败详情已写入程序日志。" if failed else ""),
            self,
        )
        dialog_intro(layout, "导出结果", label)
        tree = QtWidgets.QTreeWidget(self)
        tree.setColumnCount(4)
        tree.setHeaderLabels(["任务", "状态", "视频 / 原因", "SRT"])
        tree.setRootIsDecorated(False)
        tree.setAlternatingRowColors(True)
        tree.setTextElideMode(QtCore.Qt.ElideMiddle)
        tree.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        for item in completed:
            status = ("已跳过" if item.get("status") == "skipped" else
                      "SRT 已导出" if item.get("export_mode") == "srt_only" else
                      "视频已导出（无字幕）" if item.get("export_mode") == "video_only" else
                      f"已生成 {item.get('segment_count', 0)} 段" if item.get("export_mode") == "segments" else "已生成")
            video = str(item.get("video") or item.get("message") or "")
            srt = str(item.get("srt") or "")
            row = QtWidgets.QTreeWidgetItem([
                str(item.get("task_id") or ""),
                status,
                self._short_path(video),
                self._short_path(srt),
            ])
            row.setData(0, QtCore.Qt.UserRole, str(item.get("video") or item.get("srt") or ""))
            row.setToolTip(2, video)
            row.setToolTip(3, srt)
            tree.addTopLevelItem(row)
        for item in failed:
            reason = str(item.get("error") or "")
            row = QtWidgets.QTreeWidgetItem([
                str(item.get("label") or item.get("task_id") or ""),
                "后处理失败" if item.get("stage") == "postprocess" else "失败",
                reason,
                "",
            ])
            row.setToolTip(2, reason)
            row.setData(0, QtCore.Qt.UserRole, str(item.get("original_video") or ""))
            row.setBackground(1, QtGui.QColor("#F4CCCC"))
            tree.addTopLevelItem(row)
        for item in skipped:
            reason = str(item.get("message") or "")
            row = QtWidgets.QTreeWidgetItem([
                str(item.get("label") or item.get("task_id") or ""),
                "缺段暂缓",
                reason,
                "",
            ])
            row.setData(0, QtCore.Qt.UserRole, str(item.get("task_dir") or ""))
            row.setToolTip(2, reason)
            row.setBackground(1, QtGui.QColor(STATUS_COLORS["orange"]))
            tree.addTopLevelItem(row)
        tree.itemDoubleClicked.connect(self._open_item)
        header = tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.Interactive)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.Stretch)
        header.setSectionResizeMode(3, QtWidgets.QHeaderView.Stretch)
        tree.setColumnWidth(0, 180)
        tree.setColumnWidth(1, 90)
        self.tree = tree
        layout.addWidget(tree, 1)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close, self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _short_path(value):
        value = str(value or "")
        if not value:
            return ""
        name = Path(value).name
        return name or value

    def _open_item(self, item, _column):
        value = str(item.data(0, QtCore.Qt.UserRole) or "")
        if not value:
            return
        path = Path(value)
        if path.is_file() or path.is_dir():
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path.resolve())))
