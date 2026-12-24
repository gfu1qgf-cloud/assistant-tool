"""Focused mass-production ("快捷产线") panel & one-click batch shortcuts.

Strictly additive: reuses the existing studio state, pairing, selection, and
render-queue APIs without modifying rendering, persistence, or layer schemas.
"""
from pathlib import Path

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .pools import apply_pairs, pairing_plan
from .render_selection import identifiers as selected_render_ids


def inspect_job_readiness(job, settings, *, active_voice=""):
    """Read-only lightweight pre-flight check for a single queue job."""
    status = str(job.get("status") or "")
    if status == "已完成":
        return "done", "已完成"
    if status == "失败" or job.get("error"):
        detail = str(job.get("error") or "上次渲染失败").strip().splitlines()[0][:60]
        return "error", f"失败：{detail}"
    bg_path = str(job.get("path") or "").strip()
    if bg_path and not Path(bg_path).is_file():
        return "error", "背景文件缺失"
    voice_path = str(active_voice or "").strip()
    if voice_path and not Path(voice_path).is_file():
        return "error", "人声文件缺失"
    title = str(job.get("title") or "").strip()
    body = str(job.get("body") or "").strip()
    if not title and not body:
        return "warn", "标题与正文均为空"
    if len(body) > 320:
        return "warn", f"正文较长（{len(body)} 字）"
    bg_pool_id = str((settings or {}).get("background_pool_id") or "")
    if not bg_path and bg_pool_id == "":
        return "warn", "未指定背景（将仅用画布/控件）"
    return "ready", "就绪"


def quick_auto_pair(owner):
    """One-click auto-pairing using existing copy/background pools without dialog friction."""
    if owner.is_batch_busy():
        return False
    if (owner.edit_timer.isActive() or owner.render_settings_timer.isActive()) and not owner.persist_editor():
        return False
    copies = owner.state.get("copy_pool", [])
    videos = owner.state.get("backgrounds", [])
    if not copies and not videos:
        owner.status.setText("资源池为空：请先导入文案、任务目录或背景素材，再一键搭配。")
        return False
    mode = "copies" if copies else "videos"
    try:
        pairs = pairing_plan(copies, videos, mode=mode)
        added, updated = apply_pairs(owner.state, pairs)
        if any(pair.get("voice_path") or (pair.get("copy") or {}).get("voice_path") for pair in pairs):
            if "use_voice" in owner.controls:
                owner.controls["use_voice"].setChecked(True)
        if not owner.persist_editor(stage_queue=True):
            return False
        owner.refresh_queue_tables()
        owner.status.setText(f"一键搭配完成：新增 {added} 条、更新 {updated} 条（重复组合已自动复用）。")
        return True
    except Exception as error:
        owner.status.setText(f"一键搭配失败：{error}")
        return False


def quick_run_pending(owner):
    """Stage all checked pending jobs and immediately start the render queue if ready."""
    if owner.is_batch_busy():
        return False
    owner.start_batch(False)
    active_profile = owner.state.get("active_profile", "")
    has_staged = any(
        plan.get("profile_id") == active_profile and plan.get("status") == "staged"
        for plan in owner.state.get("render_plans", ())
    )
    if has_staged and hasattr(owner, "render_queue_panel"):
        owner.render_queue_panel.start()
        return True
    return False


class QuickBatchPanel(QtWidgets.QWidget):
    """Streamlined mass-production view mounted alongside the full studio splitter."""

    LEVEL_META = {
        "ready": ("🟢 就绪", "#22C55E"),
        "warn": ("🟡 提醒", "#F59E0B"),
        "error": ("🔴 异常", "#FB7185"),
        "done": ("✅ 完成", "#38BDF8"),
    }

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self._syncing = False
        self.setAcceptDrops(True)
        self.setObjectName("quickBatchPanel")
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)
        root.setSpacing(6)

        self.vsplit = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical, self)
        self.vsplit.setChildrenCollapsible(False)

        # 0. RPG Loadout / Equipment Board + Inventory Bag (pure projection over owner.state)
        from .loadout_ui import LoadoutBoard
        self.loadout_board = LoadoutBoard(owner, self.vsplit)
        self.vsplit.addWidget(self.loadout_board)
        if hasattr(owner, "layer_panel") and owner.layer_panel is not None:
            owner.layer_panel.changed.connect(self.loadout_board.refresh)

        lower = QtWidgets.QWidget(self.vsplit)
        lower_layout = QtWidgets.QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 2, 0, 0)
        lower_layout.setSpacing(6)

        # 1. Drop zone + resource summary cards
        drop_card = QtWidgets.QFrame(lower)
        drop_card.setObjectName("quickBatchDropCard")
        drop_card.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        drop_layout = QtWidgets.QVBoxLayout(drop_card)
        drop_layout.setContentsMargins(10, 8, 10, 8)
        drop_layout.setSpacing(6)

        stats_row = QtWidgets.QHBoxLayout()
        stats_row.setSpacing(10)
        self.copy_stat = QtWidgets.QLabel("文案池：0", drop_card)
        self.bg_stat = QtWidgets.QLabel("背景池：0", drop_card)
        self.music_stat = QtWidgets.QLabel("音乐池：0", drop_card)
        self.queue_stat = QtWidgets.QLabel("生成队列：0", drop_card)
        for label in (self.copy_stat, self.bg_stat, self.music_stat, self.queue_stat):
            label.setStyleSheet("font-weight: 600; padding: 3px 8px;")
            stats_row.addWidget(label)
        stats_row.addStretch()
        drop_hint = WrappedHint("直接把任务文件夹、背景视频/图片或音乐拖到这里，自动分类入池。", drop_card)
        stats_row.addWidget(drop_hint)
        drop_layout.addLayout(stats_row)

        feed_row = QtWidgets.QHBoxLayout()
        feed_row.setSpacing(6)
        self.import_sheet_btn = QtWidgets.QPushButton("导入表格文案…", drop_card)
        self.import_folder_btn = QtWidgets.QPushButton("导入任务目录…", drop_card)
        self.add_bg_btn = QtWidgets.QPushButton("添加背景素材…", drop_card)
        self.add_music_btn = QtWidgets.QPushButton("添加音乐…", drop_card)
        self.refresh_btn = QtWidgets.QPushButton("刷新关联 (F5)", drop_card)
        self.import_sheet_btn.clicked.connect(owner.import_sheet_text)
        self.import_folder_btn.clicked.connect(owner.add_task_folder)
        self.add_bg_btn.clicked.connect(owner.add_videos)
        self.add_music_btn.clicked.connect(owner.add_music)
        self.refresh_btn.clicked.connect(owner.refresh_associations)
        for btn in (self.import_sheet_btn, self.import_folder_btn, self.add_bg_btn, self.add_music_btn, self.refresh_btn):
            btn.setAutoDefault(False)
            feed_row.addWidget(btn)
        feed_row.addStretch()
        drop_layout.addLayout(feed_row)
        lower_layout.addWidget(drop_card)

        # 2. Pre-flight radar + filter + bulk selection controls
        radar_row = QtWidgets.QHBoxLayout()
        radar_row.setSpacing(8)
        self.radar_summary = QtWidgets.QLabel("预检：暂无队列任务", lower)
        self.radar_summary.setStyleSheet("font-weight: 600;")
        radar_row.addWidget(self.radar_summary)
        radar_row.addStretch()
        radar_row.addWidget(QtWidgets.QLabel("筛选：", lower))
        self.filter_combo = QtWidgets.QComboBox(lower)
        self.filter_combo.addItem("全部任务", "all")
        self.filter_combo.addItem("仅看异常与提醒", "issues")
        self.filter_combo.addItem("待完成", "pending")
        self.filter_combo.addItem("已完成", "done")
        self.filter_combo.currentIndexChanged.connect(self.refresh)
        radar_row.addWidget(self.filter_combo)
        self.check_pending_btn = QtWidgets.QPushButton("全选待完成", lower)
        self.check_ready_btn = QtWidgets.QPushButton("仅勾选就绪项", lower)
        self.uncheck_all_btn = QtWidgets.QPushButton("取消全选", lower)
        self.check_pending_btn.clicked.connect(lambda: self._bulk_check("pending"))
        self.check_ready_btn.clicked.connect(lambda: self._bulk_check("ready"))
        self.uncheck_all_btn.clicked.connect(lambda: self._bulk_check("none"))
        for btn in (self.check_pending_btn, self.check_ready_btn, self.uncheck_all_btn):
            btn.setAutoDefault(False)
            radar_row.addWidget(btn)
        lower_layout.addLayout(radar_row)

        # 3. Clean batch queue table
        self.table = QtWidgets.QTableWidget(0, 4, lower)
        self.table.setHorizontalHeaderLabels(["任务 / 成品名称", "预检", "状态", "素材与文案摘要"])
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 220)
        self.table.setColumnWidth(1, 86)
        self.table.setColumnWidth(2, 76)
        self.table.itemChanged.connect(self._check_toggled)
        self.table.currentCellChanged.connect(self._preview_selected_row)
        self.table.cellDoubleClicked.connect(self._open_row_in_studio)
        lower_layout.addWidget(self.table, 1)

        self.vsplit.addWidget(lower)
        self.vsplit.setSizes([430, 260])
        root.addWidget(self.vsplit, 1)

        # 4. Bottom launch strip
        launch_row = QtWidgets.QHBoxLayout()
        launch_row.setSpacing(8)
        self.auto_pair_btn = QtWidgets.QPushButton("一键自动搭配入队", self)
        self.custom_pair_btn = QtWidgets.QPushButton("详细搭配…", self)
        self.edit_in_studio_btn = QtWidgets.QPushButton("在工坊微调所选", self)
        self.stage_btn = QtWidgets.QPushButton("加入渲染计划", self)
        self.run_now_btn = QtWidgets.QPushButton("一键加入并开始生成", self)
        self.auto_pair_btn.setToolTip("按当前文案池与背景池自动配对入队，无需逐项确认弹窗。")
        self.run_now_btn.setToolTip("将当前所有已勾选的待完成任务加入渲染计划，并立即启动批量生成。")
        self.auto_pair_btn.clicked.connect(lambda: quick_auto_pair(self.owner))
        self.custom_pair_btn.clicked.connect(self.owner.compose_queue)
        self.edit_in_studio_btn.clicked.connect(self._open_selected_in_studio)
        self.stage_btn.clicked.connect(lambda: self.owner.start_batch(False))
        self.run_now_btn.clicked.connect(lambda: quick_run_pending(self.owner))
        for btn in (self.auto_pair_btn, self.custom_pair_btn, self.edit_in_studio_btn, self.stage_btn, self.run_now_btn):
            btn.setAutoDefault(False)
        launch_row.addWidget(self.auto_pair_btn)
        launch_row.addWidget(self.custom_pair_btn)
        launch_row.addWidget(self.edit_in_studio_btn)
        launch_row.addStretch()
        launch_row.addWidget(self.stage_btn)
        launch_row.addWidget(self.run_now_btn)
        root.addLayout(launch_row)

        self._editable_buttons = (
            self.import_sheet_btn, self.import_folder_btn, self.add_bg_btn, self.add_music_btn,
            self.refresh_btn, self.check_pending_btn, self.check_ready_btn, self.uncheck_all_btn,
            self.auto_pair_btn, self.custom_pair_btn, self.stage_btn, self.run_now_btn,
        )

    def set_busy(self, busy):
        for btn in self._editable_buttons:
            btn.setEnabled(not busy)
        if hasattr(self, "loadout_board"):
            self.loadout_board.set_busy(busy)

    def dragEnterEvent(self, event):
        if not self.owner.is_batch_busy() and event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        if self.owner.is_batch_busy():
            return
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        if paths:
            self.owner.add_files(paths)
            event.acceptProposedAction()

    def _job_voice(self, job):
        try:
            return self.owner.active_voice(job) or ""
        except Exception:
            return ""

    def refresh(self):
        if hasattr(self, "loadout_board"):
            self.loadout_board.refresh()
        state = self.owner.state
        jobs = state.get("jobs", [])
        settings = state.get("settings", {})
        self.copy_stat.setText(f"文案池：{len(state.get('copy_pool', []))}")
        self.bg_stat.setText(f"背景池：{len(state.get('backgrounds', []))}")
        self.music_stat.setText(f"音乐池：{len(state.get('music', []))}")
        pending_count = sum(1 for job in jobs if job.get("status") != "已完成")
        self.queue_stat.setText(f"生成队列：{len(jobs)}（待完成 {pending_count}）")

        selected = set(selected_render_ids(state))
        counts = {"ready": 0, "warn": 0, "error": 0, "done": 0}
        rows = []
        mode = self.filter_combo.currentData()
        for job in jobs:
            voice = self._job_voice(job)
            level, reason = inspect_job_readiness(job, settings, active_voice=voice)
            counts[level] = counts.get(level, 0) + 1
            if mode == "issues" and level not in {"warn", "error"}:
                continue
            if mode == "pending" and level == "done":
                continue
            if mode == "done" and level != "done":
                continue
            rows.append((job, level, reason, voice))

        self.radar_summary.setText(
            f"预检：🟢 就绪 {counts['ready']}  ·  🟡 提醒 {counts['warn']}  ·  🔴 异常 {counts['error']}  ·  ✅ 已完成 {counts['done']}"
            if jobs else "预检：队列为空，可先导入素材后点「一键自动搭配入队」"
        )

        active_job_id = None
        if hasattr(self.owner, "jobs"):
            cur = self.owner.jobs.currentRow()
            if 0 <= cur < len(jobs):
                active_job_id = jobs[cur].get("id")

        self._syncing = True
        try:
            self.table.setRowCount(len(rows))
            active_table_row = -1
            for row_idx, (job, level, reason, voice) in enumerate(rows):
                name = job.get("label") or job.get("name") or (Path(job["path"]).stem if job.get("path") else "未命名任务")
                name_item = QtWidgets.QTableWidgetItem(name)
                name_item.setData(QtCore.Qt.ItemDataRole.UserRole, job["id"])
                name_item.setFlags(name_item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
                name_item.setCheckState(
                    QtCore.Qt.CheckState.Checked if job["id"] in selected else QtCore.Qt.CheckState.Unchecked
                )
                badge_text, color = self.LEVEL_META[level]
                badge_item = QtWidgets.QTableWidgetItem(badge_text)
                badge_item.setForeground(QtGui.QColor(color))
                badge_item.setToolTip(reason)
                status_item = QtWidgets.QTableWidgetItem(str(job.get("status") or ""))
                bg_name = Path(job["path"]).name if job.get("path") else "无背景"
                voice_name = Path(voice).name if voice else "无人声"
                title_preview = " ".join(str(job.get("title") or job.get("body") or "").split())
                if len(title_preview) > 28:
                    title_preview = title_preview[:27] + "…"
                summary = f"{reason} · 背景：{bg_name} · 人声：{voice_name}"
                if title_preview:
                    summary += f" · 「{title_preview}」"
                summary_item = QtWidgets.QTableWidgetItem(summary)
                self.table.setItem(row_idx, 0, name_item)
                self.table.setItem(row_idx, 1, badge_item)
                self.table.setItem(row_idx, 2, status_item)
                self.table.setItem(row_idx, 3, summary_item)
                if active_job_id and job["id"] == active_job_id:
                    active_table_row = row_idx
            if active_table_row >= 0:
                self.table.setCurrentCell(active_table_row, 0)
        finally:
            self._syncing = False

    def _preview_selected_row(self, row, _col, _prev_row, _prev_col):
        if self._syncing or row < 0:
            return
        item = self.table.item(row, 0)
        if item is None:
            return
        job_id = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if job_id and hasattr(self.owner, "select_job_for_preview"):
            self.owner.select_job_for_preview(job_id)

    def _check_toggled(self, item):
        if self._syncing or item.column() != 0 or self.owner.is_batch_busy():
            return
        job_id = item.data(QtCore.Qt.ItemDataRole.UserRole)
        checked = item.checkState() == QtCore.Qt.CheckState.Checked
        for job in self.owner.state.get("jobs", []):
            if job["id"] == job_id:
                job["render_checked"] = checked
                break
        self.owner.persist_editor(stage_queue=True, capture=False)
        self.owner.refresh_queue_tables()

    def _bulk_check(self, target):
        if self.owner.is_batch_busy():
            return
        settings = self.owner.state.get("settings", {})
        for job in self.owner.state.get("jobs", []):
            if target == "none":
                job["render_checked"] = False
            elif target == "pending":
                job["render_checked"] = job.get("status") != "已完成"
            elif target == "ready":
                level, _ = inspect_job_readiness(job, settings, active_voice=self._job_voice(job))
                job["render_checked"] = level == "ready"
        self.owner.persist_editor(stage_queue=True, capture=False)
        self.owner.refresh_queue_tables()

    def _open_row_in_studio(self, row, _col=0):
        item = self.table.item(row, 0)
        if item is None:
            return
        job_id = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if job_id:
            self.owner.open_job_in_studio(job_id)

    def _open_selected_in_studio(self):
        row = self.table.currentRow()
        if row >= 0:
            self._open_row_in_studio(row)
        else:
            self.owner.set_workspace_mode("studio")
