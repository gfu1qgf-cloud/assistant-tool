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
    """Focused RPG Loadout & Inventory view with a compact preview/render jump bar."""

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self._syncing = False
        self.setAcceptDrops(True)
        self.setObjectName("quickBatchPanel")
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)
        root.setSpacing(6)

        # Full-height RPG Loadout Board + Inventory Bag (no redundant lower queue table)
        from .loadout_ui import LoadoutBoard
        self.loadout_board = LoadoutBoard(owner, self)
        root.addWidget(self.loadout_board, 1)
        if hasattr(owner, "layer_panel") and owner.layer_panel is not None:
            owner.layer_panel.changed.connect(self.loadout_board.refresh)

        # Compact bottom action & preview-task switcher bar (unified dark navy-cyan theme)
        bar = QtWidgets.QFrame(self)
        bar.setObjectName("quickBatchFooter")
        bar.setStyleSheet(
            "QFrame#quickBatchFooter {"
            " background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #0E182B, stop:1 #09101E);"
            " border: 1.5px solid #2A4060; border-radius: 10px; }"
            "QLabel#quickQueueMeta { color: #7C93B0; font-size: 11px; background: transparent; }"
            "QComboBox#quickPreviewCombo {"
            " background: #101B30; color: #E2F1FF; border: 1px solid #2A4060; border-radius: 6px;"
            " padding: 3px 24px 3px 9px; font-size: 11px; min-height: 22px; }"
            "QComboBox#quickPreviewCombo:hover, QComboBox#quickPreviewCombo:focus {"
            " border-color: #38BDF8; background: #15243E; }"
            "QComboBox#quickPreviewCombo:disabled { background: #0B1221; color: #475569; border-color: #1E293B; }"
            "QComboBox#quickPreviewCombo::drop-down {"
            " subcontrol-origin: padding; subcontrol-position: top right; width: 20px;"
            " border-left: 1px solid #223554; border-top-right-radius: 6px; border-bottom-right-radius: 6px;"
            " background: #13213A; }"
            "QComboBox#quickPreviewCombo QAbstractItemView {"
            " background: #0C1526; color: #E2F1FF; border: 1px solid #38BDF8;"
            " selection-background-color: #173454; selection-color: #69F7D7; outline: 0; padding: 3px; }"
            "QPushButton[footerBtn='secondary'] {"
            " background: #101B30; color: #CBD5E1; border: 1px solid #2A4060; border-radius: 6px;"
            " padding: 4px 11px; font-size: 11px; font-weight: 600; min-height: 22px; }"
            "QPushButton[footerBtn='secondary']:hover {"
            " background: #172B47; color: #E2F1FF; border-color: #38BDF8; }"
            "QPushButton[footerBtn='secondary']:pressed { background: #0D192B; }"
            "QPushButton[footerBtn='secondary']:disabled { background: #0B1221; color: #475569; border-color: #1E293B; }"
            "QPushButton[footerBtn='primary'] {"
            " background: #133955; color: #69F7D7; border: 1px solid #38BDF8; border-radius: 6px;"
            " padding: 4px 13px; font-size: 11px; font-weight: 700; min-height: 22px; }"
            "QPushButton[footerBtn='primary']:hover {"
            " background: #1B4E73; color: #E2F1FF; border-color: #69F7D7; }"
            "QPushButton[footerBtn='primary']:pressed { background: #0F2D45; }"
        )
        launch_row = QtWidgets.QHBoxLayout(bar)
        launch_row.setContentsMargins(10, 6, 10, 6)
        launch_row.setSpacing(8)

        lbl = QtWidgets.QLabel("预览任务", bar)
        lbl.setStyleSheet("color: #9DD9F3; font-size: 11px; font-weight: 700; background: transparent;")
        launch_row.addWidget(lbl)

        self.preview_job_combo = QtWidgets.QComboBox(bar)
        self.preview_job_combo.setObjectName("quickPreviewCombo")
        self.preview_job_combo.setMinimumWidth(140)
        self.preview_job_combo.setMaximumWidth(240)
        self.preview_job_combo.setToolTip("切换右侧实时预览当前查看的队列任务")
        self.preview_job_combo.currentIndexChanged.connect(self._on_preview_job_changed)
        launch_row.addWidget(self.preview_job_combo)

        self.queue_meta_label = QtWidgets.QLabel("队列：0", bar)
        self.queue_meta_label.setObjectName("quickQueueMeta")
        launch_row.addWidget(self.queue_meta_label)

        launch_row.addStretch()

        self.auto_pair_btn = QtWidgets.QPushButton("一键搭配", bar)
        self.auto_pair_btn.setProperty("footerBtn", "secondary")
        self.auto_pair_btn.setToolTip("按当前文案池与背景池自动配对入队。")
        self.auto_pair_btn.clicked.connect(lambda: quick_auto_pair(self.owner))

        self.edit_in_studio_btn = QtWidgets.QPushButton("去工坊精调", bar)
        self.edit_in_studio_btn.setProperty("footerBtn", "secondary")
        self.edit_in_studio_btn.setToolTip("切换到完整「工坊精调」界面细调图层与参数。")
        self.edit_in_studio_btn.clicked.connect(lambda: self.owner.set_workspace_mode("studio"))

        self.goto_render_btn = QtWidgets.QPushButton("前往渲染队列 →", bar)
        self.goto_render_btn.setProperty("footerBtn", "primary")
        self.goto_render_btn.setToolTip("直接跳转到原有渲染队列面板管理任务并开始批量渲染。")
        self.goto_render_btn.clicked.connect(self._jump_to_render_queue)

        for btn in (self.auto_pair_btn, self.edit_in_studio_btn, self.goto_render_btn):
            btn.setAutoDefault(False)
        launch_row.addWidget(self.auto_pair_btn)
        launch_row.addWidget(self.edit_in_studio_btn)
        launch_row.addWidget(self.goto_render_btn)
        root.addWidget(bar)

        self._editable_buttons = (self.auto_pair_btn,)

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

    def refresh(self):
        if hasattr(self, "loadout_board"):
            self.loadout_board.refresh()
        state = self.owner.state
        jobs = state.get("jobs", [])
        pending_count = sum(1 for job in jobs if job.get("status") != "已完成")
        self.queue_meta_label.setText(
            f"队列 {len(jobs)} 条 · 待完成 {pending_count}" if jobs else "队列为空"
        )

        active_job_id = None
        if hasattr(self.owner, "jobs"):
            cur = self.owner.jobs.currentRow()
            if 0 <= cur < len(jobs):
                active_job_id = jobs[cur].get("id")

        self._syncing = True
        try:
            self.preview_job_combo.clear()
            if not jobs:
                self.preview_job_combo.addItem("（暂无队列任务）", "")
                self.preview_job_combo.setEnabled(False)
            else:
                self.preview_job_combo.setEnabled(True)
                target_idx = 0
                for idx, job in enumerate(jobs):
                    name = job.get("label") or job.get("name") or (Path(job["path"]).stem if job.get("path") else f"任务 #{idx + 1}")
                    self.preview_job_combo.addItem(f"{idx + 1}. {name}", job.get("id", ""))
                    if active_job_id and job.get("id") == active_job_id:
                        target_idx = idx
                self.preview_job_combo.setCurrentIndex(target_idx)
        finally:
            self._syncing = False

    def _on_preview_job_changed(self, index):
        if self._syncing or index < 0:
            return
        job_id = self.preview_job_combo.itemData(index)
        if job_id and hasattr(self.owner, "select_job_for_preview"):
            self.owner.select_job_for_preview(job_id)

    def _jump_to_render_queue(self):
        self.owner.set_workspace_mode("studio")
        if hasattr(self.owner, "right_tabs") and hasattr(self.owner, "render_queue_panel"):
            rq = self.owner.render_queue_panel
            if hasattr(rq, "tabs") and hasattr(rq, "queue_page"):
                rq.tabs.setCurrentWidget(rq.queue_page)
            self.owner.right_tabs.setCurrentWidget(rq)
