"""Nonblocking status and manual refresh for daily quantity statistics."""

from contextlib import contextmanager
from datetime import datetime

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint

from model.ClipboardHelper import set_internal_clipboard_text
from model.DailyQuantityStats import (
    MANUAL_REVIEW_STATES,
    _review_index,
    apply_quantity_review,
    daily_quantity_panel_snapshot,
    effective_batch_slot,
    inspect_daily_quantity,
    preview_external_day,
    reconcile_daily_quantity,
    scan_daily_drive_date,
    scan_external_video_folder,
    set_daily_quantity_manual_review,
    update_external_video_records,
)
from model.TaskResultOrganizer import get_upload_batch
from model.DailyQuantityCopy import auto_write_ready
from .task_delivery_quantity_copy import DailyQuantityCopyPanel
from .task_delivery_quantity_selection import QuantityOverviewTable
from model.ReviewSubmissionHistory import read_review_history


_CLASSIFICATION_HIGHLIGHT_ROLE = int(QtCore.Qt.ItemDataRole.UserRole) + 1
_CLASSIFICATION_BACKGROUND = QtGui.QBrush(QtGui.QColor("#FFD36A"))
_CLASSIFICATION_FOREGROUND = QtGui.QBrush(QtGui.QColor("#372300"))
_MISSING_CLASSIFICATION = "统计分页/类别未填"
_UNKNOWN_CLASSIFICATION = "类别不在当前分类列表中，请核对"


class _NoWheelComboBox(QtWidgets.QComboBox):
    """Scrolling the inventory must not silently change a classification."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(12)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)

    def wheelEvent(self, event):
        event.ignore()


class _NoWheelDateEdit(QtWidgets.QDateEdit):
    def wheelEvent(self, event):
        event.ignore()


class DailyQuantityThread(QtCore.QThread):
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, config, root, parent=None, *, manual=False, only_dates=None, cache_only=False,
                 review_edit=None, external_edits=()):
        super().__init__(parent)
        self.config = dict(config)
        self.root = str(root)
        self.manual = bool(manual)
        self.only_dates = None if only_dates is None else tuple(only_dates)
        self.cache_only = cache_only
        self.review_edit = review_edit
        self.external_edits = tuple(dict(edit) for edit in external_edits)
        self.saved_external_edits = ()
        self.saving_external_edits = False

    def run(self):
        try:
            if self.external_edits:
                self.saving_external_edits = True
                update_external_video_records(self.config, self.root, self.external_edits)
                self.saved_external_edits = self.external_edits
                self.saving_external_edits = False
            if self.review_edit is not None:
                self.completed.emit(set_daily_quantity_manual_review(self.config, self.root, *self.review_edit))
                return
            if self.cache_only:
                from model.DailyQuantityStats import cached_daily_quantity_preview
                self.completed.emit(cached_daily_quantity_preview(self.config,self.root,self.only_dates[0]));return
            options = {'only_dates': self.only_dates} if self.only_dates is not None else {}
            write_cloud = auto_write_ready(self.config)
            self.completed.emit(reconcile_daily_quantity(self.config, self.root, verify_content=write_cloud,
                                                         manual_refresh=self.manual,
                                                         write_cloud=write_cloud, **options))
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class DailyQuantityViewThread(QtCore.QThread):
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, config, root, day, sections, show_list, parent=None):
        super().__init__(parent)
        self.config, self.root, self.day = dict(config), root, day
        self.sections, self.show_list = frozenset(sections), show_list

    def run(self):
        try:
            self.completed.emit(daily_quantity_panel_snapshot(self.config, self.root, self.day, self.sections))
        except (OSError, ValueError) as exc:
            self.failed.emit(str(exc))
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class DailyQuantityInspectionThread(QtCore.QThread):
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, config, root, parent=None):
        super().__init__(parent)
        self.config, self.root = dict(config), str(root)

    def run(self):
        try:
            self.completed.emit(inspect_daily_quantity(self.config, self.root))
        except (Exception, SystemExit) as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class DailyQuantityFolderThread(QtCore.QThread):
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, config, root, link, day, slot, parent=None):
        super().__init__(parent)
        self.config = dict(config)
        self.root = str(root)
        self.link = link
        self.day = day
        self.slot = slot

    def run(self):
        try:
            self.completed.emit(scan_external_video_folder(
                self.config, self.root, self.link, self.day, self.slot
            ))
        except (Exception, SystemExit) as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class DailyQuantityDateThread(QtCore.QThread):
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, config, root, day, parent=None):
        super().__init__(parent)
        self.config = dict(config)
        self.root = str(root)
        self.day = day

    def run(self):
        try:
            self.completed.emit(scan_daily_drive_date(
                self.config, self.root, self.day
            ))
        except (Exception, SystemExit) as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class DailyQuantityDialog(QtWidgets.QDialog):
    edit_sheet_requested = QtCore.pyqtSignal()
    edit_categories_requested = QtCore.pyqtSignal()
    refresh_requested = QtCore.pyqtSignal()
    refresh_dates_requested = QtCore.pyqtSignal(object)
    review_requirement_requested = QtCore.pyqtSignal(object, object)
    manual_review_requested = QtCore.pyqtSignal(object, object)
    scan_requested = QtCore.pyqtSignal(str, str, str)
    scan_date_requested = QtCore.pyqtSignal(str)
    drive_account_requested = QtCore.pyqtSignal()
    view_date_requested = QtCore.pyqtSignal(str)
    review_check_requested = QtCore.pyqtSignal()
    inspect_requested = QtCore.pyqtSignal()
    view_pending_requested = QtCore.pyqtSignal(str, bool)
    ignore_requested = QtCore.pyqtSignal(object, bool)
    auto_write_requested = QtCore.pyqtSignal(bool)
    copy_date_requested = QtCore.pyqtSignal(str)
    selected_write_requested = QtCore.pyqtSignal(object)
    all_overview_requested = QtCore.pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("每日数量统计")
        self.resize(1120, 740)
        layout = QtWidgets.QVBoxLayout(self)
        self._daily_counts = []
        self._overall_count = 0
        self._has_summary = False
        self._inventory_preview = None
        self._preview_day = ""
        self._show_preview = False
        self._visible_records = []
        self._pending_review_count = 0
        self._populating_records = False
        self._inventory_edit_depth = 0
        self._inventory_preview_dirty = False
        self._sync_progress = {}
        self._progress_refresh_failed = False
        self._inspection = {}
        self._pending_view = None

        toolbar = QtWidgets.QHBoxLayout()
        toolbar.addWidget(QtWidgets.QLabel("交付日期"))
        batch_date, batch_slot = get_upload_batch({})
        self.folder_day = _NoWheelDateEdit()
        self.folder_day.setDisplayFormat("yyyy-MM-dd")
        self.folder_day.setCalendarPopup(True)
        self.folder_day.setMaximumDate(QtCore.QDate.currentDate())
        self.folder_day.setToolTip("交付日期不能在未来；滚轮不会修改日期或年份。")
        self.folder_day.setDate(QtCore.QDate(batch_date.year, batch_date.month, batch_date.day))
        self.folder_day.dateChanged.connect(self._show_daily_summary)
        toolbar.addWidget(self.folder_day)
        self.view_date_button = QtWidgets.QPushButton("查看已存清单")
        self.view_date_button.clicked.connect(lambda: self.view_date_requested.emit(
            self.folder_day.date().toString("yyyy-MM-dd")
        ))
        toolbar.addWidget(self.view_date_button)
        self.scan_date_button = QtWidgets.QPushButton("扫描网盘日期目录")
        self.scan_date_button.clicked.connect(lambda: self.scan_date_requested.emit(
            self.folder_day.date().toString("yyyy-MM-dd")
        ))
        toolbar.addWidget(self.scan_date_button)
        self.drive_account_button = QtWidgets.QPushButton("网盘账号…")
        self.drive_account_button.setToolTip("选择可访问交付目录的任务交付 Google Drive 账号。")
        self.drive_account_button.clicked.connect(self.drive_account_requested.emit)
        toolbar.addWidget(self.drive_account_button)
        toolbar.addStretch(1)
        self.refresh_button = QtWidgets.QPushButton("保存并刷新数量")
        self.refresh_button.setToolTip("只刷新上方所选交付日期，不把其他日期的历史记录冒充本次手动核对。")
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        toolbar.addWidget(self.refresh_button)
        layout.addLayout(toolbar)
        self.drive_scan_notice = WrappedHint(self)
        self.drive_scan_notice.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.drive_scan_notice.hide()
        layout.addWidget(self.drive_scan_notice)
        self.auto_write=QtWidgets.QCheckBox('自动填写云端每日数量表（默认关闭）')
        self.auto_write.setToolTip('关闭后只用本机记录统计和保存，不连接 Google；开启后，从下一次统计开始按原规则填写云端数字格。')
        self.auto_write.toggled.connect(self.auto_write_requested.emit)
        layout.addWidget(self.auto_write)

        progress_card = QtWidgets.QFrame(self)
        self.sync_progress_card=progress_card
        progress_card.setVisible(False)
        self.auto_write.toggled.connect(progress_card.setVisible)
        progress_card.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        progress_layout = QtWidgets.QVBoxLayout(progress_card)
        progress_row = QtWidgets.QHBoxLayout()
        self.sync_progress_heading = WrappedHint("手动刷新至：尚无手动刷新记录", progress_card)
        progress_font = self.sync_progress_heading.font()
        progress_font.setBold(True)
        progress_font.setPointSize(max(11, progress_font.pointSize() + 2))
        self.sync_progress_heading.setFont(progress_font)
        self.sync_progress_heading.setWordWrap(True)
        progress_row.addWidget(self.sync_progress_heading, 1)
        self.latest_date_button = QtWidgets.QPushButton("跳到最近手动刷新日期", progress_card)
        self.latest_date_button.setEnabled(False)
        self.latest_date_button.clicked.connect(self._jump_to_latest_date)
        progress_row.addWidget(self.latest_date_button)
        progress_layout.addLayout(progress_row)
        self.sync_progress_note = WrappedHint("仅记录点击“保存并刷新数量”的结果；自动同步不会推进手动刷新日期。", progress_card)
        self.sync_progress_note.setWordWrap(True)
        progress_layout.addWidget(self.sync_progress_note)
        layout.addWidget(progress_card)

        self.tabs = QtWidgets.QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.copy_panel=DailyQuantityCopyPanel(self)
        self.copy_tab_index=self.tabs.addTab(self.copy_panel,'当日填写表')
        self.folder_day.dateChanged.connect(lambda d:(self.copy_panel.set_day(d.toString('yyyy-MM-dd')),
                                                      self.copy_date_requested.emit(d.toString('yyyy-MM-dd'))))
        self.copy_panel.set_day(self.folder_day.date().toString('yyyy-MM-dd'))

        overview = QtWidgets.QWidget()
        overview_layout = QtWidgets.QVBoxLayout(overview)
        overview_layout.setSpacing(12)
        self.tabs.addTab(overview, "可填数据概览")
        metric_row = QtWidgets.QHBoxLayout()
        self.metric_values = {}
        for title, key in (("当日合计", "total"), ("12 点", "01"),
                           ("18 点", "02"), ("24 点", "03")):
            card = QtWidgets.QFrame()
            card.setObjectName("quantityCard")
            card.setStyleSheet(
                "QFrame#quantityCard { background:#F3F7FC; border:1px solid #D8E4F2;"
                " border-radius:7px; }"
                "QLabel { color:#24364A; border:0; background:transparent; }"
            )
            card_layout = QtWidgets.QVBoxLayout(card)
            caption = QtWidgets.QLabel(title)
            value = QtWidgets.QLabel("—")
            font = value.font()
            font.setPointSize(20)
            font.setBold(True)
            value.setFont(font)
            card_layout.addWidget(caption)
            card_layout.addWidget(value)
            self.metric_values[key] = value
            metric_row.addWidget(card, 1)
        overview_layout.addLayout(metric_row)
        self.summary_heading = WrappedHint("尚无统计结果；选择日期后查看已存清单，或保存并刷新数量。")
        heading_font = self.summary_heading.font()
        heading_font.setBold(True)
        self.summary_heading.setFont(heading_font)
        self.summary_heading.setWordWrap(True)
        overview_layout.addWidget(self.summary_heading)
        summary_actions=QtWidgets.QHBoxLayout()
        self.summary_copy_button=QtWidgets.QPushButton('复制所选 · Ctrl+C')
        self.summary_submit_button=QtWidgets.QPushButton('提交所选数值')
        self.summary_copy_button.setEnabled(False);self.summary_submit_button.setEnabled(False)
        summary_actions.addStretch(1);summary_actions.addWidget(self.summary_copy_button);summary_actions.addWidget(self.summary_submit_button)
        overview_layout.addLayout(summary_actions)
        self.summary_table = QuantityOverviewTable(0, 6)
        self.summary_table.setHorizontalHeaderLabels([
            "统计分页", "统计类别", "12点", "18点", "24点", "合计"
        ])
        self.summary_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.summary_table.itemSelectionChanged.connect(self._summary_selection_changed)
        self.summary_table.submit_requested.connect(self.selected_write_requested.emit)
        self.summary_table.message.connect(self.status_message)
        self.summary_copy_button.clicked.connect(self.summary_table.copy_selection)
        self.summary_submit_button.clicked.connect(self.summary_table.request_submission)
        self.summary_table.setAlternatingRowColors(True)
        self.summary_table.verticalHeader().setVisible(False)
        self.summary_table.horizontalHeader().setStretchLastSection(True)
        self.summary_table.setColumnWidth(0, 145)
        self.summary_table.setColumnWidth(1, 170)
        overview_layout.addWidget(self.summary_table, 1)
        self.summary_note = WrappedHint(
            "这里显示上次刷新时已归类、参与计数的视频；有待处理提示时，部分数字可能尚未写入表格。"
        )
        self.summary_note.setWordWrap(True)
        overview_layout.addWidget(self.summary_note)
        self._build_all_overview()
        self.review_queue_toggle = QtWidgets.QToolButton()
        self.review_queue_toggle.setText("待审核未计数：0")
        self.review_queue_toggle.setToolTip("查看尚未通过审核、暂不计数的视频。")
        self.review_queue_toggle.clicked.connect(self._show_review_tab)
        overview_layout.addWidget(self.review_queue_toggle, 0, QtCore.Qt.AlignLeft)

        pending_page = QtWidgets.QWidget()
        pending_layout = QtWidgets.QVBoxLayout(pending_page)
        self.pending_tab_index = self.tabs.addTab(pending_page, "待分类")
        pending_bar = QtWidgets.QHBoxLayout()
        self.inspection_status = WrappedHint("打开后自动检查所有已记录日期，不用逐日翻找。")
        self.inspection_status.setWordWrap(True)
        pending_bar.addWidget(self.inspection_status, 1)
        self.inspect_button = QtWidgets.QPushButton("重新检索")
        self.inspect_button.clicked.connect(self.inspect_requested.emit)
        pending_bar.addWidget(self.inspect_button)
        pending_layout.addLayout(pending_bar)
        pending_note = WrappedHint(
            "检索已有上传历史、网盘扫描记录和本地任务分类，不联网、不改云端数字。"
            "未读取过的流程外网盘视频，仍需先扫描其日期目录。"
        )
        pending_note.setWordWrap(True)
        pending_layout.addWidget(pending_note)
        self.pending_dates = QtWidgets.QTableWidget(0, 3)
        self.pending_dates.setHorizontalHeaderLabels(["交付日期", "待分类", "已忽略"])
        self.pending_dates.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.pending_dates.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.pending_dates.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.pending_dates.setAlternatingRowColors(True)
        self.pending_dates.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.pending_dates.setToolTip("双击日期查看待分类视频；切换到已忽略可以恢复。")
        self.pending_dates.cellDoubleClicked.connect(self._open_pending_date)
        pending_layout.addWidget(self.pending_dates, 1)
        pending_actions = QtWidgets.QHBoxLayout()
        self.show_ignored = QtWidgets.QCheckBox("查看已忽略")
        self.all_pending_button = QtWidgets.QPushButton("查看全部待分类")
        self.all_pending_button.clicked.connect(
            lambda: self.view_pending_requested.emit("", self.show_ignored.isChecked()))
        self.pending_date_button = QtWidgets.QPushButton("查看选中日期")
        self.pending_date_button.clicked.connect(self._open_pending_date)
        self.show_ignored.toggled.connect(lambda value: self.all_pending_button.setText(
            "查看全部已忽略" if value else "查看全部待分类"))
        pending_actions.addWidget(self.show_ignored)
        pending_actions.addWidget(self.all_pending_button)
        pending_actions.addWidget(self.pending_date_button)
        pending_actions.addStretch(1)
        pending_layout.addLayout(pending_actions)

        videos = QtWidgets.QWidget()
        source_layout = QtWidgets.QVBoxLayout(videos)
        self.video_tab_index = self.tabs.addTab(videos, "视频清单")
        source_note = QtWidgets.QLabel(
            "黄色行需要补选统计分页或类别；勾选表示允许计数，审核视频仍须通过审核。"
        )
        source_note.setToolTip(
            "扫描只读取清单，不下载。可从本地任务表分类，已保存的分类会保留；疑似旧任务修订版不计入当天数量。"
            "右键可批量调整勾选和时段。跨年复用月日目录时，请留意旧视频。"
        )
        source_layout.addWidget(source_note)
        source_row = QtWidgets.QHBoxLayout()
        self.folder_link = QtWidgets.QComboBox()
        self.folder_link.setEditable(True)
        self.folder_link.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.folder_link.lineEdit().setPlaceholderText("粘贴 Google Drive 文件夹链接，或选择已导入的文件夹")
        self.folder_slot = QtWidgets.QComboBox()
        for slot, label in (("01", "12点"), ("02", "18点"), ("03", "24点")):
            self.folder_slot.addItem(label, slot)
        self.folder_slot.setCurrentIndex(self.folder_slot.findData(batch_slot))
        self.scan_button = QtWidgets.QPushButton("读取指定文件夹")
        self.scan_button.setToolTip("只读取网盘文件清单，不下载视频。")
        self.scan_button.clicked.connect(self._request_scan)
        source_row.addWidget(self.folder_link, 1)
        source_row.addWidget(self.folder_slot)
        source_row.addWidget(self.scan_button)
        source_layout.addLayout(source_row)
        self.folder_status = WrappedHint("尚未扫描文件夹")
        self.folder_status.setWordWrap(True)
        source_layout.addWidget(self.folder_status)

        reviews = QtWidgets.QWidget()
        review_layout = QtWidgets.QVBoxLayout(reviews)
        self.review_tab_index = self.tabs.addTab(reviews, "待审核")
        review_header = QtWidgets.QHBoxLayout()
        review_header.addWidget(QtWidgets.QLabel(
            "待审核、需修改的视频暂不计数。人工标记只更新本地统计，可批量操作或撤销。"
        ), 1)
        self.manual_review_button = QtWidgets.QPushButton("人工标记")
        self.manual_review_button.clicked.connect(self._show_manual_review_actions)
        review_header.addWidget(self.manual_review_button)
        self.review_check_button = QtWidgets.QPushButton("联网检查审核状态")
        self.review_check_button.clicked.connect(self.review_check_requested.emit)
        review_header.addWidget(self.review_check_button)
        review_layout.addLayout(review_header)
        self.review_queue = QtWidgets.QTableWidget(0, 3)
        self.review_queue.setHorizontalHeaderLabels(["交付日期/时段", "视频", "审核状态"])
        self.review_queue.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.review_queue.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.review_queue.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.review_queue.setAlternatingRowColors(True)
        self.review_queue.verticalHeader().setVisible(False)
        self.review_queue.horizontalHeader().setStretchLastSection(True)
        self.review_queue.setColumnWidth(0, 135)
        self.review_queue.setColumnWidth(1, 450)
        self.review_queue.setToolTip("右键可人工标记；双击视频可打开网盘链接。")
        self.review_queue.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.review_queue.customContextMenuRequested.connect(self._show_review_context_menu)
        self.manual_review_button.setEnabled(False)
        self.review_queue.itemSelectionChanged.connect(self._update_manual_review_button)
        self.review_queue.cellDoubleClicked.connect(self._open_pending_review)
        review_layout.addWidget(self.review_queue, 1)

        settings = QtWidgets.QWidget()
        settings_layout = QtWidgets.QVBoxLayout(settings)
        self.settings_tab_index = self.tabs.addTab(settings, "设置与记录")
        sheet_row = QtWidgets.QHBoxLayout()
        sheet_row.addWidget(QtWidgets.QLabel("统计表链接"))
        self.sheet_url = QtWidgets.QLineEdit()
        self.sheet_url.setReadOnly(True)
        self.sheet_url.setPlaceholderText("可留空；仅提交到云端表格时需要填写")
        sheet_row.addWidget(self.sheet_url, 1)
        self.edit_sheet_button = QtWidgets.QPushButton("更改…")
        self.edit_sheet_button.clicked.connect(self.edit_sheet_requested.emit)
        sheet_row.addWidget(self.edit_sheet_button)
        settings_layout.addLayout(sheet_row)
        self.category_status = QtWidgets.QLabel("分类来自固定的本地列表，可通过“管理类别”增删改。")
        settings_layout.addWidget(self.category_status)
        settings_note = WrappedHint(
            "本地扫描、统计和复制不需要表格链接或制作人。云端填写只写指定制作人的时段，不动定额和合计。"
        )
        settings_note.setWordWrap(True)
        settings_layout.addWidget(settings_note)
        self.details_toggle = QtWidgets.QToolButton()
        self.details_toggle.setText("查看表格写入记录与待处理提示")
        self.details_toggle.setCheckable(True)
        settings_layout.addWidget(self.details_toggle, 0, QtCore.Qt.AlignLeft)
        self.details = QtWidgets.QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setVisible(False)
        self.details_toggle.toggled.connect(self.details.setVisible)
        self.details_toggle.setChecked(True)
        self.external_table = QtWidgets.QTableWidget(0, 8)
        self.external_table.setHorizontalHeaderLabels([
            "允许计数", "文件夹", "视频", "交付日期", "时段", "统计分页", "统计类别", "状态"
        ])
        self.external_table.setAlternatingRowColors(True)
        self.external_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.external_table.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.external_table.horizontalHeader().setStretchLastSection(True)
        self.external_table.setColumnWidth(0, 75)
        self.external_table.setColumnWidth(2, 250)
        self.external_table.setColumnWidth(3, 105)
        self.external_table.setColumnWidth(4, 105)
        self.external_table.setColumnWidth(5, 125)
        self.external_table.setColumnWidth(6, 155)
        self.external_table.cellDoubleClicked.connect(self._open_external_video)
        self.external_table.itemChanged.connect(self._inventory_item_changed)
        self.external_table.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.external_table.customContextMenuRequested.connect(self._show_external_context_menu)
        source_layout.addWidget(self.external_table, 1)
        bulk_row = QtWidgets.QHBoxLayout()
        self._category_options = {}
        self._category_options_ready = False
        self.bulk_sheet = _NoWheelComboBox()
        self.bulk_category = _NoWheelComboBox()
        self.bulk_sheet.addItem("选择统计分页", "")
        self.bulk_category.addItem("选择统计类别", "")
        self.bulk_sheet.currentIndexChanged.connect(self._refresh_bulk_categories)
        self.apply_bulk_button = QtWidgets.QPushButton("应用到选中视频")
        self.apply_bulk_button.clicked.connect(self._apply_bulk_category)
        bulk_row.addWidget(QtWidgets.QLabel("批量分类："))
        bulk_row.addWidget(self.bulk_sheet)
        bulk_row.addWidget(self.bulk_category)
        bulk_row.addWidget(self.apply_bulk_button)
        self.edit_categories_button = QtWidgets.QPushButton("管理类别…")
        self.edit_categories_button.setToolTip("编辑固定的本地类别；刷新统计和更换表格链接不会覆盖。")
        self.edit_categories_button.clicked.connect(self.edit_categories_requested.emit)
        bulk_row.addWidget(self.edit_categories_button)
        source_layout.addLayout(bulk_row)
        self.save_external_button = QtWidgets.QPushButton("保存分类并刷新数量")
        self.save_external_button.clicked.connect(lambda: self.refresh_dates_requested.emit(
            sorted({edit['batch_date'] for edit in self.changed_external_edits()} or
                   {self.folder_day.date().toString('yyyy-MM-dd')})))
        self.copy_list_button = QtWidgets.QPushButton("复制当前清单")
        self.copy_list_button.clicked.connect(self._copy_current_list)
        self.ignore_button = QtWidgets.QPushButton("确定忽略所选")
        self.ignore_button.setToolTip("永久保存忽略决定；不再提醒，也不计数。可在已忽略清单中恢复。")
        self.ignore_button.clicked.connect(lambda: self._request_ignore(self._selected_external_rows(), True))
        action_row = QtWidgets.QHBoxLayout()
        action_row.addWidget(self.copy_list_button)
        action_row.addWidget(self.ignore_button)
        action_row.addWidget(self.save_external_button, 1)
        source_layout.addLayout(action_row)
        settings_layout.addWidget(self.details, 1)
        settings_layout.addStretch(1)

        self.status = WrappedHint("尚未刷新")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

    def _show_review_tab(self):
        self.tabs.setCurrentIndex(self.review_tab_index)

    def set_auto_write(self, enabled):
        blocker=QtCore.QSignalBlocker(self.auto_write)
        self.auto_write.setChecked(bool(enabled));del blocker
        self.sync_progress_card.setVisible(bool(enabled))
        self.refresh_button.setText("保存并刷新数量" if enabled else "保存并刷新本地数量")
        self.refresh_button.setToolTip("同时填写云端每日数量表" if enabled else "仅更新本地记录，不连接 Google")

    def show_video_list(self):
        self.tabs.setCurrentIndex(self.video_tab_index)

    def set_inspection_busy(self, busy):
        for widget in (self.inspect_button, self.pending_dates, self.pending_date_button,
                       self.all_pending_button, self.external_table, self.ignore_button,
                       self.refresh_button, self.save_external_button, self.scan_button,
                       self.scan_date_button, self.view_date_button, self.apply_bulk_button):
            widget.setEnabled(not busy)
        if busy:
            self.inspection_status.setText("正在后台检查所有已记录日期…")

    def show_inspection(self, result):
        self._inspection = result
        self.pending_dates.setRowCount(0)
        for entry in result.get("dates", []):
            row = self.pending_dates.rowCount()
            self.pending_dates.insertRow(row)
            for col, key in enumerate(("date", "pending", "ignored")):
                item = QtWidgets.QTableWidgetItem(str(entry.get(key, "")))
                if col:
                    item.setData(QtCore.Qt.UserRole, int(entry.get(key, 0)))
                self.pending_dates.setItem(row, col, item)
        total, ignored = len(result.get("pending", [])), len(result.get("ignored", []))
        days = sum(bool(entry["pending"]) for entry in result.get("dates", []))
        self.tabs.setTabText(self.pending_tab_index, f"待分类 · {total}")
        self.inspection_status.setText(
            f"已检查 {result.get('checked', 0)} 个视频；{days} 天有待分类视频，共 {total} 个；已忽略 {ignored} 个。"
        )
        self.ignore_button.setText("恢复所选忽略" if self._pending_view and self._pending_view[1]
                                   else "确定忽略所选")

    def _open_pending_date(self, row=None, _column=None):
        if isinstance(row, bool) or row is None:
            row = self.pending_dates.currentRow()
        item = self.pending_dates.item(row, 0) if row >= 0 else None
        if item:
            self.view_pending_requested.emit(item.text(), self.show_ignored.isChecked())

    def show_pending_records(self, day, ignored=False):
        records = self._inspection.get("ignored" if ignored else "pending", [])
        selected_date = QtCore.QDate.fromString(day, "yyyy-MM-dd")
        if selected_date.isValid():
            self.folder_day.setDate(selected_date)
        self.show_external_records(records, day=day or None)
        self._pending_view = (day, ignored)
        self.ignore_button.setText("恢复所选忽略" if ignored else "确定忽略所选")
        self.ignore_button.clicked.disconnect()
        self.ignore_button.clicked.connect(
            lambda: self._request_ignore(self._selected_external_rows(), ignored=not ignored))
        self.show_video_list()
        self.folder_status.setText(
            f"{day or '所有日期'}：{'已忽略' if ignored else '待分类'} {len(self._visible_records)} 个。"
            "可多选后批量分类或忽略；分类保存后请刷新数量。"
        )
        if not day:
            self.status.setText("当前清单跨多个日期；不代表当日数量。分类和忽略保存到本地后，点击刷新数量同步云端。")

    def _request_ignore(self, rows, ignored):
        ids = [str(self.external_table.item(row, 0).data(QtCore.Qt.UserRole)) for row in rows]
        if not ids:
            self.folder_status.setText("请先选中要处理的视频；支持多选。")
            return
        action = "忽略" if ignored else "恢复"
        if QtWidgets.QMessageBox.question(
            self, f"确定{action}",
            f"确定{action}所选 {len(ids)} 个视频？\n" +
            ("忽略后不再提醒、不计数；以后可在已忽略清单中恢复。" if ignored else
             "恢复后会重新检查分类和审核状态，不会自动写入云端数字。"),
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        ) == QtWidgets.QMessageBox.StandardButton.Yes:
            self.ignore_requested.emit(ids, ignored)

    def set_sheet_url(self, url):
        url = str(url or "").strip()
        self.sheet_url.setText(url)

    def show_pending_reviews(self, records):
        labels = {**MANUAL_REVIEW_STATES,
                  "untracked": "未找到审核记录"}
        pending = sum(record.get("status") != "passed" for record in records)
        self._pending_review_count = pending
        marked = sum(bool(record.get("manual_review_status")) for record in records)
        self.review_queue.setRowCount(0)
        self.review_queue.setRowCount(len(records))
        for row, record in enumerate(records):
            date_text = "{} / {}".format(record.get("batch_date") or "日期待确认",
                                          effective_batch_slot(record.get("batch_slot")))
            status = labels.get(record.get("status"), "待审核")
            if record.get("manual_review_status"):
                status += "（人工）"
            for col, value in enumerate((date_text, record.get("file_name") or "", status)):
                item = QtWidgets.QTableWidgetItem(str(value))
                item.setToolTip(str(record.get("drive_link") or ""))
                color = {
                    "needs_changes": "#FFE3DF",
                    "pending": "#FFF1CF",
                    "untracked": "#EEF2F6",
                    "passed": "#E2F3E6",
                }.get(record.get("status"))
                if color:
                    item.setBackground(QtGui.QColor(color))
                    item.setForeground(QtGui.QColor("#202124"))
                if col == 1:
                    item.setData(QtCore.Qt.UserRole, str(record.get("drive_link") or ""))
                    item.setData(QtCore.Qt.ItemDataRole.UserRole + 1, record.get("drive_file_id"))
                self.review_queue.setItem(row, col, item)
        self._update_manual_review_button()
        self.review_queue_toggle.setText(f"待审核未计数：{pending}" + (f"｜人工标记：{marked}" if marked else ""))
        self.review_queue_toggle.setToolTip("这里也保留人工标记的已通过视频，方便更改或撤销。")
        self.tabs.setTabText(self.review_tab_index, f"待审核 · {pending}")
        self.review_queue_toggle.setStyleSheet(
            "background-color:#FFF1CF;color:#202124;font-weight:bold;" if pending else ""
        )
        self._render_sync_progress()

    def _selected_review_ids(self):
        return [self.review_queue.item(index.row(), 1).data(QtCore.Qt.ItemDataRole.UserRole + 1)
                for index in self.review_queue.selectionModel().selectedRows()
                if self.review_queue.item(index.row(), 1) is not None]

    def _update_manual_review_button(self):
        self.manual_review_button.setEnabled(self.review_queue.isEnabled() and any(self._selected_review_ids()))

    def _manual_review_menu(self, menu, file_ids):
        ids = list(dict.fromkeys(value for value in file_ids if value))
        actions = (("标记为已通过", "passed"), ("标记为需修改", "needs_changes"),
                   ("标记为待审核", "pending"), ("撤销人工标记（恢复自动判断）", None))
        for label, state in actions:
            action = menu.addAction(label)
            action.setEnabled(bool(ids))
            action.triggered.connect(lambda _checked=False, value=state: self.manual_review_requested.emit(ids, value))
        return menu

    def _show_manual_review_actions(self):
        menu = self._manual_review_menu(QtWidgets.QMenu(self), self._selected_review_ids())
        menu.exec(self.manual_review_button.mapToGlobal(self.manual_review_button.rect().bottomLeft()))

    def _show_review_context_menu(self, position):
        table = self.review_queue
        index = table.indexAt(position)
        if not index.isValid():
            return
        if not table.selectionModel().isRowSelected(index.row()):
            table.selectRow(index.row())
        menu = self._manual_review_menu(QtWidgets.QMenu(self), self._selected_review_ids())
        menu.exec(table.viewport().mapToGlobal(position))

    def _open_pending_review(self, row, _column):
        item = self.review_queue.item(row, 1)
        link = str(item.data(QtCore.Qt.UserRole) or "") if item else ""
        if link:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(link))

    def set_category_loading(self):
        self.category_status.setText("正在加载本地类别列表…")

    def show_category_options(self, options):
        self.set_category_options(options)
        count = sum(len(values) for values in options.values())
        self.category_status.setText(
            f"固定类别：{len(options)} 个统计分页、{count} 个类别（本地保存，不联网识别）"
            if count else "类别列表为空；点击“管理类别”添加，刷新不会恢复已删除的选项。"
        )

    def show_category_error(self, error):
        self.category_status.setText("分类读取失败：" + str(error))

    def _request_scan(self):
        link = self.folder_link.currentText().strip()
        if not link:
            QtWidgets.QMessageBox.warning(self, "扫描文件夹", "请先粘贴 Google Drive 文件夹链接。")
            return
        self.scan_requested.emit(
            link, self.folder_day.date().toString("yyyy-MM-dd"),
            str(self.folder_slot.currentData()),
        )

    def show_external_sources(self, sources):
        current = self.folder_link.currentText().strip()
        self.folder_link.clear()
        for source in sources:
            link = str(source.get("link") or "").strip()
            if link:
                self.folder_link.addItem(link)
                self.folder_link.setItemData(
                    self.folder_link.count() - 1,
                    f"{source.get('name') or ''} · 上次扫描 {source.get('last_scan_at') or ''}",
                    QtCore.Qt.ItemDataRole.ToolTipRole,
                )
        if current:
            self.folder_link.setCurrentText(current)
        elif self.folder_link.count():
            self.folder_link.setCurrentIndex(0)

    def show_external_records(self, records, day=None):
        table = self.external_table
        previous = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        blocker = QtCore.QSignalBlocker(table)
        try:
            self._populate_external_records(records, day)
        finally:
            self._populating_records = False
            del blocker
            table.setUpdatesEnabled(previous)

    def _populate_external_records(self, records, day):
        self._pending_view = None
        self.ignore_button.setText("确定忽略所选")
        self.ignore_button.clicked.disconnect()
        self.ignore_button.clicked.connect(lambda: self._request_ignore(self._selected_external_rows(), True))
        self._populating_records = True
        self.external_table.setRowCount(0)
        if day:
            records = [item for item in records if str(item.get("batch_date") or "") == day]
        self._visible_records = sorted(records, key=lambda item: (
            str(item.get("batch_date") or ""), str(item.get("file_name") or "")
        ))
        self.tabs.setTabText(self.video_tab_index, f"视频清单 · {len(self._visible_records)}")
        self._preview_day = day or self.folder_day.date().toString("yyyy-MM-dd")
        self.external_table.setRowCount(len(self._visible_records))
        sheets = sorted(self._category_options)
        for row, record in enumerate(self._visible_records):
            include = QtWidgets.QTableWidgetItem()
            include.setFlags((include.flags() | QtCore.Qt.ItemIsUserCheckable)
                             & ~QtCore.Qt.ItemIsEditable)
            include.setCheckState(QtCore.Qt.Checked if record.get("included", True)
                                  else QtCore.Qt.Unchecked)
            include.setToolTip("勾选表示允许计数；审核视频仍须通过审核才会实际计入。")
            include.setData(QtCore.Qt.UserRole, str(record.get("id") or ""))
            if record.get("quantity_ignored"):
                include.setCheckState(QtCore.Qt.Unchecked)
                include.setFlags(include.flags() & ~QtCore.Qt.ItemIsUserCheckable)
                include.setToolTip("已明确忽略，不参与计数。请使用右键恢复，不能直接勾选。")
            elif record.get("possible_revision"):
                include.setCheckState(QtCore.Qt.Unchecked)
                include.setFlags(include.flags() & ~QtCore.Qt.ItemIsUserCheckable)
                include.setToolTip("疑似旧任务修订版，只保留清单记录，不计入当天数量。")
            self.external_table.setItem(row, 0, include)
            for col, key in ((1, "folder_name"), (2, "file_name"), (3, "batch_date")):
                display = record.get("relative_path") if col == 2 else record.get(key)
                item = QtWidgets.QTableWidgetItem(str(display or record.get(key) or ""))
                if col in (1, 2):
                    item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
                if (record.get("daily_scan_date") or record.get("upload_history")) and col == 3:
                    item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
                if col == 2:
                    item.setToolTip(str(record.get("drive_link") or ""))
                    item.setData(QtCore.Qt.UserRole, str(record.get("drive_link") or ""))
                    item.setData(QtCore.Qt.UserRole + 1, str(record.get("file_name") or ""))
                self.external_table.setItem(row, col, item)
            slot_combo = _NoWheelComboBox(self.external_table)
            slot_combo.addItem("留空默认 03", "")
            for slot, label in (("01", "01 · 12点"), ("02", "02 · 18点"),
                                ("03", "03 · 24点")):
                slot_combo.addItem(label, slot)
            saved_slot = effective_batch_slot(record.get("batch_slot"))
            slot_combo.setCurrentIndex(max(slot_combo.findData(saved_slot), 0))
            detected_slot = record.get(
                "detected_batch_slot",
                "" if record.get("manual_batch_slot") else str(record.get("batch_slot") or ""),
            )
            locked = bool((record.get("daily_scan_date") or record.get("upload_history"))
                          and detected_slot in {"01", "02", "03"})
            slot_combo.setEnabled(not locked)
            slot_combo.setToolTip(
                "由首次上传历史或网盘 01/02/03 目录确定，不能在此修改" if locked
                else "没有时段默认计入 03（24点）；可手动修改，疑似旧任务修订版除外"
            )
            self.external_table.setCellWidget(row, 4, slot_combo)
            sheet_combo = _NoWheelComboBox(self.external_table)
            category_combo = _NoWheelComboBox(self.external_table)
            for combo in (slot_combo, sheet_combo, category_combo):
                combo.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
                combo.customContextMenuRequested.connect(
                    lambda position, widget=combo: self._show_external_context_menu(
                        self.external_table.viewport().mapFromGlobal(
                            widget.mapToGlobal(position)
                        )
                    )
                )
            self.external_table.setCellWidget(row, 5, sheet_combo)
            self.external_table.setCellWidget(row, 6, category_combo)
            self._set_combo_choices(
                sheet_combo, sheets,
                str(record.get("sheet") or ""), "选择统计分页",
            )
            self._set_combo_choices(
                category_combo,
                self._category_options.get(str(record.get("sheet") or ""), []),
                str(record.get("category") or ""), "选择统计类别",
            )
            sheet_combo.currentIndexChanged.connect(
                lambda _index, selected_row=row: self._row_sheet_changed(selected_row)
            )
            category_combo.currentIndexChanged.connect(
                lambda _index, selected_row=row: self._update_row_status(selected_row)
            )
            slot_combo.currentIndexChanged.connect(
                lambda _index, selected_row=row: self._row_slot_changed(selected_row)
            )
            state = ""
            if record.get("missing_from_folder"):
                state += " · 历史保留"
            if record.get("missing_from_daily"):
                state += " · 已移出日期目录，停计"
            if record.get("outside_daily_scan"):
                state += " · 不在日期目录，停计"
            review = self._review_badges(record)
            if review:
                state += " · " + " · ".join(review)
            if not record.get("manual_review_status") and record.get('review_required_override') is False:
                state += ' · 人工设为无需审核'
            elif not record.get("manual_review_status") and record.get('review_required_override') is True:
                state += ' · 人工设为需要审核'
            if str(record.get("batch_slot") or "").strip() in {"", "00"}:
                state += " · 默认时段 03"
            elif effective_batch_slot(record.get("batch_slot")) not in {"01", "02", "03"}:
                state += " · 时段值无效"
            if record.get("possible_duplicate"):
                state += " · 疑似重复"
            if record.get("possible_revision"):
                state += " · 疑似旧任务修订版，不计数"
            if record.get("quantity_ignored"):
                state += " · 已明确忽略，不计数"
            status_item = QtWidgets.QTableWidgetItem()
            status_item.setFlags(status_item.flags() & ~QtCore.Qt.ItemIsEditable)
            status_item.setData(QtCore.Qt.UserRole, state.partition(" · ")[2])
            self.external_table.setItem(row, 7, status_item)
            self._update_row_status(row, refresh_preview=False, check_slot=False)
        self._populating_records = False
        self.mark_external_edits_saved()
        self._refresh_inventory_preview()

    @staticmethod
    def _set_combo_choices(combo, choices, selected, placeholder):
        selected = str(selected or "").strip()
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(placeholder, "")
        for choice in choices:
            choice = str(choice).strip()
            if choice and combo.findData(choice) < 0:
                combo.addItem(" ".join(choice.split()), choice)
                combo.setItemData(combo.count() - 1, choice, QtCore.Qt.ItemDataRole.ToolTipRole)
        index = combo.findData(selected)
        if selected and index < 0:
            combo.addItem(f"⚠ 未找到：{selected}", selected)
            index = combo.count() - 1
            combo.setItemData(index, "本地可选列表中未找到此项，原值仍保留；可到“管理类别”添加。\n" + selected,
                              QtCore.Qt.ItemDataRole.ToolTipRole)
        combo.setCurrentIndex(max(index, 0))
        combo.blockSignals(False)

    def _combo_value(self, row, column):
        combo = self.external_table.cellWidget(row, column)
        return str(combo.currentData() or "").strip() if combo else ""

    def _row_sheet_changed(self, row):
        sheet = self._combo_value(row, 5)
        category_combo = self.external_table.cellWidget(row, 6)
        if category_combo is not None:
            self._set_combo_choices(
                category_combo, self._category_options.get(sheet, []),
                "", "选择统计类别",
            )
        self._update_row_status(row)

    def _row_slot_changed(self, row):
        include = self.external_table.item(row, 0)
        record = self._visible_records[row]
        slot = effective_batch_slot(self._combo_value(row, 4))
        blocked = any(record.get(flag) for flag in (
            "possible_revision", "quantity_ignored", "missing_from_daily", "outside_daily_scan"
        ))
        with self._batch_inventory_edits():
            include.setCheckState(
                QtCore.Qt.Checked if slot in {"01", "02", "03"} and not blocked else QtCore.Qt.Unchecked
            )
            self._update_row_status(row)

    def _classification_issue(self, row):
        sheet, category = self._combo_value(row, 5), self._combo_value(row, 6)
        if not sheet or not category:
            return _MISSING_CLASSIFICATION
        if self._category_options_ready:
            return _UNKNOWN_CLASSIFICATION if category not in self._category_options.get(sheet, ()) else ""
        return str(self._visible_records[row].get("classification_issue") or "")

    def _highlight_classification(self, row, status_item, issue):
        record = self._visible_records[row]
        highlighted = bool(issue and not any(record.get(flag) for flag in (
            "quantity_ignored", "possible_revision", "missing_from_daily", "outside_daily_scan",
        )))
        if highlighted == bool(status_item.data(_CLASSIFICATION_HIGHLIGHT_ROLE)):
            return
        # Decoration of the count/date cells must not trigger recalculation.
        with QtCore.QSignalBlocker(self.external_table):
            for col in (0, 1, 2, 3, 7):
                cell = self.external_table.item(row, col)
                cell.setData(QtCore.Qt.ItemDataRole.BackgroundRole, _CLASSIFICATION_BACKGROUND if highlighted else None)
                cell.setData(QtCore.Qt.ItemDataRole.ForegroundRole, _CLASSIFICATION_FOREGROUND if highlighted else None)
            font = status_item.font()
            font.setBold(highlighted)
            status_item.setFont(font)
            status_item.setData(_CLASSIFICATION_HIGHLIGHT_ROLE, highlighted)

    def _update_row_status(self, row, *, refresh_preview=True, check_slot=True):
        item = self.external_table.item(row, 7)
        if item is None:
            return
        issue = self._classification_issue(row)
        state = "待分类" if issue else "已分类"
        removed = {_MISSING_CLASSIFICATION, _UNKNOWN_CLASSIFICATION}
        if check_slot:
            removed.update(("时段待确认", "默认时段 03"))
        suffixes = [part for part in str(item.data(QtCore.Qt.UserRole) or "").split(" · ")
                    if part and part not in removed]
        if issue:
            suffixes.append(issue)
        if check_slot and not self._combo_value(row, 4):
            suffixes.append("默认时段 03")
        item.setText(state + (" · " + " · ".join(suffixes) if suffixes else ""))
        record = self._visible_records[row]
        if issue and record.get("local_classification_issue"):
            item.setToolTip(record["local_classification_issue"])
        elif not issue and record.get("classification_source") == "local_task":
            item.setToolTip("分类来自本地任务登记表。")
        else:
            item.setToolTip("")
        self._highlight_classification(row, item, issue)
        # Two valid categories can have the same “已分类” text. Refresh on
        # the actual edit instead of relying on a status-cell change signal.
        if refresh_preview:
            self._refresh_inventory_preview()

    @staticmethod
    def _review_badges(record):
        if not record.get("review_required", record.get("review_path")):
            return []
        status = record.get("review_status")
        label = MANUAL_REVIEW_STATES.get(status, "未找到审核记录" if status == "untracked" else "待审核")
        if record.get("manual_review_status"):
            label = "人工审核：" + label
        labels = ["审核暂存", label] if record.get("review_path") else [label]
        if status != "passed":
            labels.append("暂不计数")
        return labels

    def refresh_review_statuses(self, *, ids=None, manual_status=None, statuses=None, refresh_preview=True):
        """Update visible review states without discarding unsaved classifications."""
        if statuses is None:
            statuses = _review_index(read_review_history())
        labels = {"审核暂存", "暂不计数", "未找到审核记录", "人工设为无需审核", "人工设为需要审核",
                  *MANUAL_REVIEW_STATES.values()}
        changed = False
        for row, record in enumerate(self._visible_records):
            if ids is not None and str(record.get("drive_file_id") or "") not in ids:
                continue
            before = self._review_badges(record)
            if ids is not None:
                if manual_status is None:
                    record.pop("manual_review_status", None)
                else:
                    record["manual_review_status"] = manual_status
            apply_quantity_review(record, statuses)
            after = self._review_badges(record)
            if before == after:
                continue
            changed = True
            item = self.external_table.item(row, 7)
            if item is None:
                continue
            parts = [part for part in str(item.data(QtCore.Qt.UserRole) or "").split(" · ")
                     if part and part not in labels and not part.startswith("人工审核：")]
            parts.extend(after)
            if not record.get("manual_review_status") and type(record.get("review_required_override")) is bool:
                parts.append("人工设为需要审核" if record["review_required_override"] else "人工设为无需审核")
            item.setData(QtCore.Qt.UserRole, " · ".join(parts))
            self._update_row_status(row, refresh_preview=False)
        if changed and refresh_preview:
            self._refresh_inventory_preview()

    def external_edits(self):
        result = []
        for row in range(self.external_table.rowCount()):
            def value(col):
                if col in (4, 5, 6):
                    return self._combo_value(row, col)
                item = self.external_table.item(row, col)
                return item.text().strip() if item else ""
            include = self.external_table.item(row, 0)
            result.append({
                "id": include.data(QtCore.Qt.UserRole),
                "included": include.checkState() == QtCore.Qt.Checked,
                "batch_date": value(3), "batch_slot": effective_batch_slot(value(4)),
                "sheet": value(5), "category": value(6),
            })
        return result

    def changed_external_edits(self):
        """Navigation must not resave every unchanged (possibly incomplete) row."""
        return [edit for edit in self.external_edits()
                if edit != self._saved_external_edits.get(str(edit["id"]))]

    def mark_external_edits_saved(self, snapshot=None):
        if snapshot is None:
            self._saved_external_edits = {str(edit["id"]): edit for edit in self.external_edits()}
        else:
            # A completed write acknowledges exactly what its worker received.
            self._saved_external_edits.update((str(edit["id"]), dict(edit)) for edit in snapshot)

    def _inventory_item_changed(self, item):
        if item.column() in (0, 3):
            self._refresh_inventory_preview()

    @contextmanager
    def _batch_inventory_edits(self):
        self._inventory_edit_depth += 1
        try:
            yield
        finally:
            self._inventory_edit_depth -= 1
            if self._inventory_edit_depth == 0 and self._inventory_preview_dirty:
                self._inventory_preview_dirty = False
                self._refresh_inventory_preview()

    def _refresh_inventory_preview(self):
        if self._populating_records:
            return
        if self._inventory_edit_depth:
            self._inventory_preview_dirty = True
            return
        records = [
            {**record, **edit}
            for record, edit in zip(self._visible_records, self.external_edits())
        ]
        self._inventory_preview = preview_external_day(records, self._preview_day)
        self._show_preview = True
        self._show_daily_summary()
        if self._pending_view is not None and not self._pending_view[0]:
            self.status.setText("正在编辑跨日期清单；分类保存后请刷新数量。忽略和恢复会立即保存到本地。")

    def _apply_bulk_category(self):
        sheet = str(self.bulk_sheet.currentData() or "").strip()
        category = str(self.bulk_category.currentData() or "").strip()
        rows = sorted({index.row() for index in self.external_table.selectedIndexes()})
        if not rows or not sheet or not category:
            QtWidgets.QMessageBox.information(
                self, "批量分类", "请先选中视频，并选择统计分页及类别。"
            )
            return
        sheets = sorted(self._category_options)
        with self._batch_inventory_edits():
            for row in rows:
                self._set_combo_choices(
                    self.external_table.cellWidget(row, 5), sheets,
                    sheet, "选择统计分页",
                )
                self._set_combo_choices(
                    self.external_table.cellWidget(row, 6),
                    self._category_options.get(sheet, []), category, "选择统计类别",
                )
                self._update_row_status(row)

    def set_category_options(self, options):
        updated = dict(options or {})
        if self._category_options_ready and updated == self._category_options:
            return
        self._category_options_ready = True
        self._category_options = updated
        sheets = sorted(updated)
        current = self.bulk_sheet.currentData()
        current_category = self.bulk_category.currentData()
        self._set_combo_choices(
            self.bulk_sheet, sheets, current, "选择统计分页"
        )
        self._refresh_bulk_categories()
        if current_category:
            self._set_combo_choices(self.bulk_category, self._category_options.get(current, []),
                                    current_category, "选择统计类别")

        for row in range(self.external_table.rowCount()):
            sheet_combo = self.external_table.cellWidget(row, 5)
            category_combo = self.external_table.cellWidget(row, 6)
            sheet = self._combo_value(row, 5)
            category = self._combo_value(row, 6)
            self._set_combo_choices(
                sheet_combo, sheets, sheet, "选择统计分页"
            )
            self._set_combo_choices(
                category_combo, self._category_options.get(sheet, []),
                category, "选择统计类别",
            )
            self._update_row_status(row, refresh_preview=False, check_slot=False)

    def _refresh_bulk_categories(self, _index=None):
        sheet = str(self.bulk_sheet.currentData() or "").strip()
        current = str(self.bulk_category.currentData() or "").strip()
        choices = self._category_options.get(sheet, [])
        self._set_combo_choices(
            self.bulk_category, choices, current if current in choices else "",
            "选择统计类别",
        )

    def _open_external_video(self, row, column):
        if column != 2:
            return
        item = self.external_table.item(row, column)
        link = str(item.data(QtCore.Qt.UserRole) or "") if item else ""
        if link:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(link))

    def _selected_external_rows(self):
        return sorted(index.row() for index in self.external_table.selectionModel().selectedRows())

    def _show_external_context_menu(self, position):
        table = self.external_table
        index = table.indexAt(position)
        if index.isValid() and index.row() not in self._selected_external_rows():
            table.clearSelection()
            table.selectRow(index.row())
        menu = self._external_context_menu(self._selected_external_rows())
        menu.exec(table.viewport().mapToGlobal(position))

    def _external_context_menu(self, rows):
        menu = QtWidgets.QMenu(self)
        copy_name = menu.addAction("复制文件名")
        copy_name.triggered.connect(lambda: self._copy_external_values(rows, "name"))
        copy_link = menu.addAction("复制网盘链接")
        copy_link.triggered.connect(lambda: self._copy_external_values(rows, "link"))
        copy_both = menu.addAction("复制文件名和链接")
        copy_both.triggered.connect(lambda: self._copy_external_values(rows, "both"))
        for action in (copy_name, copy_link, copy_both):
            action.setEnabled(bool(rows))
        open_video = menu.addAction("在浏览器打开网盘视频")
        open_video.setEnabled(
            len(rows) == 1 and bool(self.external_table.item(rows[0], 2).data(QtCore.Qt.UserRole))
        )
        if len(rows) == 1:
            open_video.triggered.connect(lambda: self._open_external_video(rows[0], 2))
        menu.addSeparator()
        select_all = menu.addAction("选中全部可见行")
        select_all.triggered.connect(self.external_table.selectAll)
        clear = menu.addAction("清除行选择")
        clear.triggered.connect(self.external_table.clearSelection)
        clear.setEnabled(bool(rows))
        select_all.setEnabled(bool(self.external_table.rowCount()))
        review_menu = menu.addMenu('是否需要审核（选中视频）')
        selected_ids = [str(self._visible_records[row].get('drive_file_id') or '') for row in rows]
        self._manual_review_menu(menu.addMenu("人工标记审核结果"), selected_ids)
        for label, required in (('设为无需审核…', False), ('设为需要审核…', True), ('恢复自动判断…', None)):
            action = review_menu.addAction(label)
            action.setEnabled(any(selected_ids))
            action.triggered.connect(lambda _checked=False, value=required, ids=selected_ids: self._request_review_requirement(rows, value, file_ids=ids))
        slot_menu = menu.addMenu("设置交付时段并计数（选中行）")
        for slot, label in (("01", "01 · 12点"), ("02", "02 · 18点"),
                            ("03", "03 · 24点")):
            action = slot_menu.addAction(label)
            action.setEnabled(bool(rows))
            action.triggered.connect(
                lambda _checked=False, selected_slot=slot: self._set_external_slot(
                    rows, selected_slot
                )
            )
        count_menu = menu.addMenu("计入每日数量（操作选中行）")
        for label, mode in (("勾选计数", "check"), ("取消计数", "uncheck"),
                            ("反选计数", "invert")):
            action = count_menu.addAction(label)
            action.setEnabled(bool(rows))
            action.triggered.connect(
                lambda _checked=False, selected_mode=mode: self._set_external_inclusion(
                    rows, selected_mode
                )
            )
        menu.addSeparator()
        for label, ignored in (("确定忽略所选（保存，不再提醒）", True), ("恢复所选忽略", False)):
            action = menu.addAction(label)
            action.setEnabled(bool(rows))
            action.triggered.connect(lambda _checked=False, target=ignored: self._request_ignore(rows, target))
        return menu

    def _request_review_requirement(self, rows, required, *, file_ids=None):
        ids = list(dict.fromkeys(file_ids if file_ids is not None else
            [str(self._visible_records[row].get('drive_file_id') or '') for row in rows]))
        ids = [value for value in ids if value]
        if not ids: return
        label = '无需审核' if required is False else '需要审核' if required is True else '自动判断'
        text = f'将所选 {len(ids)} 个视频设为“{label}”，保存并重新核对相关日期的数量？\n'
        text += '无需审核的视频不再等待审核通过；分类、计数勾选、去重等其他规则仍然有效。\n不会伪造审核通过，也不修改审核表。'
        answer = QtWidgets.QMessageBox.question(self, '修改审核要求', text,
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No)
        if answer == QtWidgets.QMessageBox.StandardButton.Yes: self.review_requirement_requested.emit(ids, required)

    def _set_external_slot(self, rows, slot):
        changed = locked = 0
        with self._batch_inventory_edits():
            for row in rows:
                combo = self.external_table.cellWidget(row, 4)
                if combo is None or not combo.isEnabled():
                    locked += 1
                    continue
                if self._combo_value(row, 4) != slot:
                    combo.setCurrentIndex(combo.findData(slot))
                    changed += 1
        message = f"已为 {changed} 条视频设置时段 {slot}。"
        if locked:
            message += f"另有 {locked} 条时段由网盘目录确定，未修改。"
        self.folder_status.setText(message + " 点击“保存分类并刷新数量”后生效。")

    def _copy_external_values(self, rows, kind):
        lines = []
        for row in rows:
            item = self.external_table.item(row, 2)
            if item is None:
                continue
            name = str(item.data(QtCore.Qt.UserRole + 1) or "").strip()
            link = str(item.data(QtCore.Qt.UserRole) or "").strip()
            if kind == "name" and name:
                lines.append(name)
            elif kind == "link" and link:
                lines.append(link)
            elif kind == "both" and name and link:
                lines.append(f"{name}\t{link}")
        if lines:
            set_internal_clipboard_text("\n".join(lines))
            self.folder_status.setText(f"已复制 {len(lines)} 条{'文件名' if kind == 'name' else '网盘链接' if kind == 'link' else '文件名和链接'}。")
        else:
            self.folder_status.setText("所选视频没有可复制的文件名或网盘链接。")

    def _set_external_inclusion(self, rows, mode):
        changed = skipped = revisions = 0
        with self._batch_inventory_edits():
            for row in rows:
                item = self.external_table.item(row, 0)
                raw_slot = self._combo_value(row, 4)
                slot = effective_batch_slot(raw_slot)
                if item is None:
                    continue
                if self._visible_records[row].get("possible_revision"):
                    revisions += 1
                    continue
                if self._visible_records[row].get("quantity_ignored"):
                    skipped += 1
                    continue
                current = item.checkState() == QtCore.Qt.Checked
                target = mode == "check" or mode == "invert" and not current
                if target and slot not in {"01", "02", "03"}:
                    skipped += 1
                    continue
                if target and raw_slot in {"", "00"}:
                    combo = self.external_table.cellWidget(row, 4)
                    combo.setCurrentIndex(combo.findData("03"))
                if current != target:
                    item.setCheckState(QtCore.Qt.Checked if target else QtCore.Qt.Unchecked)
                    changed += 1
        message = f"已修改 {changed} 条视频的计数状态。"
        if skipped:
            message += f"另有 {skipped} 条已忽略或时段无效，未勾选；已忽略项请先恢复。"
        if revisions:
            message += f"另有 {revisions} 条疑似旧任务修订版，不计数。"
        self.folder_status.setText(message + " 点击“保存分类并刷新数量”后生效。")

    def _copy_current_list(self):
        if not self.external_table.rowCount():
            QtWidgets.QMessageBox.information(self, "复制清单", "当前日期没有已列出的视频。")
            return
        lines = ["计数\t文件夹\t视频\t交付日期\t时段\t统计分页\t统计类别\t状态\t网盘链接"]
        for row in range(self.external_table.rowCount()):
            include = self.external_table.item(row, 0)
            values = ["是" if include.checkState() == QtCore.Qt.Checked else "否"]
            values.extend(
                self._combo_value(row, col) if col in (4, 5, 6)
                else self.external_table.item(row, col).text()
                for col in range(1, 8)
            )
            values.append(str(self.external_table.item(row, 2).data(QtCore.Qt.UserRole) or ""))
            lines.append("\t".join(values))
        set_internal_clipboard_text("\n".join(lines))

    def set_folder_busy(self, busy):
        self.scan_button.setEnabled(not busy)
        self.scan_date_button.setEnabled(not busy)
        self.view_date_button.setEnabled(not busy)
        self.save_external_button.setEnabled(not busy)
        self.apply_bulk_button.setEnabled(not busy)
        self.drive_account_button.setEnabled(not busy)
        if busy:
            self.folder_status.setText("正在扫描 Google Drive 文件夹及子文件夹…")
            self.drive_scan_notice.setText(self.folder_status.text())
            self.drive_scan_notice.show()

    def show_drive_scan_failure(self, error):
        message = f"网盘扫描未完成：{error} 已存清单未改动。"
        self.drive_scan_notice.setText(message)
        self.drive_scan_notice.show()
        self.folder_status.setText(message)

    def set_busy(self, busy):
        self.auto_write.setEnabled(not busy)
        self.refresh_button.setEnabled(not busy)
        self.save_external_button.setEnabled(not busy)
        self.review_queue.setEnabled(not busy)
        self.external_table.setEnabled(not busy)
        self.apply_bulk_button.setEnabled(not busy)
        self.view_date_button.setEnabled(not busy)
        self._update_manual_review_button()
        if busy:
            self.status.setText("正在读取上传历史、本地任务表和 Google 表格…" if self.auto_write.isChecked()
                                else "正在读取本地上传记录并刷新数量，不连接 Google…")

    def status_message(self,message):self.status.setText(message)

    def _summary_selection_changed(self):
        count=len(self.summary_table.selected_quantities()['cells'])
        self.summary_copy_button.setEnabled(bool(self.summary_table.selectedIndexes()))
        self.summary_submit_button.setText(f'提交所选数值（{count}格）' if count else '提交所选数值')
        self.summary_submit_button.setEnabled(count>0 and not self.summary_table.submitting)

    def set_selection_busy(self,busy):
        self.summary_table.submitting=bool(busy)
        for widget in (self.folder_day,self.auto_write,self.refresh_button,self.view_date_button,self.scan_date_button,
                       self.save_external_button,self.scan_button,self.apply_bulk_button,self.inspect_button,self.edit_sheet_button,
                       self.external_table):widget.setEnabled(not busy)
        self._summary_selection_changed()

    def _build_all_overview(self):
        page = QtWidgets.QWidget(self.tabs)
        layout = QtWidgets.QVBoxLayout(page)
        self.all_overview_tab_index = self.tabs.addTab(page, "所有数据概览")
        self._all_overview_date = ""
        row = QtWidgets.QHBoxLayout()
        self.all_overview_heading = WrappedHint("打开此页，读取所选日期的本地统计。")
        self.all_overview_heading.setWordWrap(True)
        self.all_overview_heading.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        font = self.all_overview_heading.font()
        font.setBold(True)
        self.all_overview_heading.setFont(font)
        row.addWidget(self.all_overview_heading, 1)
        refresh = QtWidgets.QPushButton("刷新本地概览")
        refresh.clicked.connect(self.request_all_overview)
        row.addWidget(refresh)
        layout.addLayout(row)
        self.all_overview_table = QtWidgets.QTableWidget(0, 6, page)
        self.all_overview_table.setHorizontalHeaderLabels(["统计分页", "统计类别", "12点", "18点", "24点", "合计"])
        self.all_overview_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.all_overview_table.setAlternatingRowColors(True)
        self.all_overview_table.verticalHeader().hide()
        self.all_overview_table.horizontalHeader().setStretchLastSection(True)
        self.all_overview_table.setColumnWidth(0, 145)
        self.all_overview_table.setColumnWidth(1, 170)
        layout.addWidget(self.all_overview_table, 1)
        note = WrappedHint("在可填数据上加入已分类、尚待审核的新交付。覆盖更新、重复、已忽略或已判需修改不计入。"
                                "这里仅供查看，不用于提交表格；读取的是已保存的数据。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.tabs.currentChanged.connect(lambda _index: self.request_all_overview())
        self.folder_day.dateChanged.connect(self.request_all_overview)

    def request_all_overview(self, *_):
        if self.tabs.currentIndex() != self.all_overview_tab_index:
            return
        day = self.folder_day.date().toString("yyyy-MM-dd")
        if day != self._all_overview_date:
            self.all_overview_table.setRowCount(0)
        self.all_overview_heading.setText(f"{day}：正在读取本地数据…")
        self.all_overview_requested.emit(day)

    def show_all_overview(self, view):
        day = self.folder_day.date().toString("yyyy-MM-dd")
        if view.get("date") != day:
            return
        rows = view["daily_counts"]
        slots = [sum(row[slot] for row in rows) for slot in ("01", "02", "03")]
        self._all_overview_date = day
        self.all_overview_heading.setText(
            f"{day}：合计 {sum(slots)} 个  ·  12点 {slots[0]} / 18点 {slots[1]} / 24点 {slots[2]}")
        table = self.all_overview_table
        table.setRowCount(len(rows) + 1)
        table.clearContents()
        values = [(r["sheet"], r["category"], r["01"], r["02"], r["03"], r["total"]) for r in rows]
        for index, values_in_row in enumerate([*values, ("合计", "", *slots, sum(slots))]):
            for column, value in enumerate(values_in_row):
                cell = QtWidgets.QTableWidgetItem(str(value))
                if index == len(rows):
                    font = cell.font()
                    font.setBold(True)
                    cell.setFont(font)
                table.setItem(index, column, cell)

    def show_all_overview_error(self, day, error):
        if day == self.folder_day.date().toString("yyyy-MM-dd"):
            self.all_overview_heading.setText(f"{day}：无法读取所有数据概览。{error}")

    def clear_summary_scope(self):
        self._daily_counts=[];self._overall_count=0;self._has_summary=False
        self._inventory_preview=None;self._show_preview=False;self._preview_day='';self._show_daily_summary()
        self._all_overview_date = ""
        self.all_overview_table.setRowCount(0)
        self.all_overview_heading.setText("打开此页，读取所选日期的本地统计。")

    def show_result(self, result):
        if result.get("cache_stale"):
            self.copy_panel.results.pop(result["cache_date"], None)
        self.copy_panel.show_result(result)
        if result.get("write_mode") == "offline_review":
            days = result["preview_days"]
            self._daily_counts = [row for row in self._daily_counts if row.get("date") not in days]
            self._daily_counts.extend(result["daily_counts"])
            self._overall_count = sum(row["total"] for row in self._daily_counts)
            self._has_summary = True
            self._show_preview = False
            self._show_daily_summary()
            self.status.setText(f'已保存 {len(result["review_ids"])} 个视频的人工审核标记，'
                                f'已重算 {len(days)} 天的本地数量；未联网、未写入云端。')
            warnings = list(dict.fromkeys([*result["warnings"], *(w for p in days.values() for w in p["warnings"])]))
            self.details.setPlainText("人工审核只用于本地统计，未修改云端审核表或数量。\n\n" + "\n".join(warnings))
            return
        if result.get('write_mode')=='cache':
            if result.get('cache_date')==self.folder_day.date().toString('yyyy-MM-dd'):
                day = result["cache_date"]
                if result.get("cache_stale"):
                    message = "这天的旧缓存可能混入旧任务修订；请点「保存并刷新数量」重算后再复制。"
                    self.status.setText(message)
                    self.copy_panel.note.setText(message)
                    return
                preview = result.get("preview_days", {}).get(day, {})
                if preview.get("offline") and not self.changed_external_edits():
                    self._daily_counts = [row for row in self._daily_counts if row.get("date") != day]
                    self._daily_counts.extend(preview["daily_counts"])
                    self._overall_count = sum(row["total"] for row in self._daily_counts)
                    self._has_summary = True
                    self._show_preview = False
                    self._show_daily_summary()
                self.status.setText('该日期暂无缓存，请点击“保存并刷新数量”统计一次。' if result.get('cache_miss')
                                    else '已读取该日期缓存；未重新统计、未联网、未改写云端。')
            return
        # Online labels are used by the writer to locate cells, not as choices.
        # A partial response must never clear the user-owned local catalog.
        warnings = result.get("warnings", [])
        updated = result.get("updated", [])
        retired = result.get("retired_periods", [])
        self._daily_counts = list(result.get("daily_counts", []))
        self._overall_count = int(result.get("counted", 0))
        self._has_summary = True
        self._show_preview = False
        if "sync_progress" in result:
            self.show_sync_progress(result["sync_progress"])
        self._show_daily_summary()
        if result.get('write_mode')=='local':
            self.status.setText(f'本地统计已保存，已归类 {self._overall_count} 个视频；'
                                + ('未联网、未改写云端。' if result.get("offline") else '未改写云端。'))
            self.tabs.setTabText(self.settings_tab_index, "设置与记录 · 待处理" if warnings else "设置与记录")
            self.details.setPlainText('本次只生成本地统计，未改写云端数字。\n\n'+'\n'.join(warnings))
            if self.tabs.currentIndex() != self.all_overview_tab_index:
                self.tabs.setCurrentIndex(self.copy_tab_index)
            return
        self.status.setText(
            f"本次同步范围已归类视频 {self._overall_count} 个；本次更新数字格 {len(updated)} 个；"
            f"待处理提示 {len(warnings)} 条"
        )
        if retired:
            self.status.setText(self.status.text() + f"；旧时段正常略过 {len(retired)} 组（历史保留）")
        if warnings and not updated:
            self.status.setText("本次未写入，有待处理问题；不能据此判断线上数量已完整。 " + self.status.text())
        lines = [
            "以下是本次实际改写的谷歌表格单元格，不是今日视频总数。",
            "写入 0 表示该格原有的程序计数需要清零；今日数量请看上方统计概览。",
            "",
            "表格写入记录：",
        ]
        lines.extend(f"{item['range']} → {item['count']}" for item in updated)
        if not updated:
            lines.append("本次未改写数字格；仍有待处理问题，部分数量可能未写入。" if warnings
                         else "保留时段无需改写；已移除的旧时段正常略过，不重建或回写。" if retired
                         else "本次无需改写数字格，现有表格已是最新。")
        if retired:
            lines += ["", f"已移除的旧日期/时段（{len(retired)} 组，历史记录保留，不作为失败）："]
            lines.extend(f"• {item['sheet']} / {item['date']} / {item['slot']}" for item in retired[:8])
            if len(retired) > 8:
                lines.append(f"另有 {len(retired) - 8} 组旧时段同样正常略过。")
        duplicates = result.get("duplicate_exclusions", [])
        if duplicates:
            lines += ["", f"重复副本已排除（{len(duplicates)} 个，不增加数量）："]
            lines.extend(f"• {item['file_name']}（{item['date']} / {item['category']}）："
                         f"保留 {item['retained_date']} / {item['retained_category']}；"
                         f"{item['reason']}" for item in duplicates)
        adjustments = result.get("automatic_classifications", [])
        if adjustments:
            lines += ["", "按时长自动调整统计类别（本地表格未改动）："]
            lines.extend(f"• {item['file_name']}（{item['duration_millis'] / 1000:.3f} 秒）："
                         f"{item['from']} → {item['to']}" for item in adjustments)
        if warnings:
            lines += ["", "待处理："] + [f"• {text}" for text in warnings]
            self.details_toggle.setChecked(True)
        self.tabs.setTabText(
            self.settings_tab_index, "设置与记录 · 待处理" if warnings else "设置与记录"
        )
        self.details.setPlainText("\n".join(lines))

    def _show_daily_summary(self, _date=None):
        self._render_sync_progress()
        day = self.folder_day.date().toString("yyyy-MM-dd")
        preview = self._inventory_preview if self._show_preview and self._preview_day == day else None
        if preview:
            rows = preview["daily_counts"]
            self.status.setText(
                f"{day} 已存清单预览：{preview['counted']} 个计数，"
                f"{preview['not_counted']} 个未计数；尚未核对谷歌表格"
            )
            suffix = (f"｜已存清单 {preview['total_files']} 条，未计入 {preview['not_counted']} 条"
                      f"（缺时段 {preview['missing_slot']}、缺分类 {preview['missing_category']}"
                      + (f"、旧任务修订 {preview['excluded_revisions']}" if preview.get("excluded_revisions") else "")
                      + "）"
                      "；这是本地预览，尚未核对谷歌表格")
            self.summary_note.setText("本地清单预览会随勾选、时段和分类变化；点击“保存分类并刷新数量”后"
                                     + ("会核对并同步 Google 表格。" if self.auto_write.isChecked()
                                        else "只更新本地统计，不连接 Google。"))
        elif self._has_summary:
            rows = [item for item in self._daily_counts if item.get("date") == day]
            suffix = f"｜全部日期总合计 {self._overall_count} 个（上次刷新）"
            self.status.setText(
                f"上次刷新：全部日期已归类视频 {self._overall_count} 个；"
                "切换日期不会自动重读谷歌表格"
            )
            self.summary_note.setText(
                "这里显示上次刷新时已归类、参与计数的视频；有待处理提示时，部分数字可能尚未写入表格。"
            )
        else:
            self.status.setText("尚未刷新")
            self.summary_heading.setText(
                f"{day}：尚无统计结果；点击“查看已存清单”或“刷新并自动修正”。"
            )
            self.summary_table.setRowCount(0)
            for value in self.metric_values.values():
                value.setText("—")
            return
        slots = {slot: sum(int(item.get(slot, 0)) for item in rows)
                 for slot in ("01", "02", "03")}
        daily_total = sum(slots.values())
        for key, count in (("total", daily_total), ("01", slots["01"]),
                           ("02", slots["02"]), ("03", slots["03"])):
            self.metric_values[key].setText(str(count))
        self.summary_heading.setText(
            f"{day}：合计 {daily_total} 个  ·  12点 {slots['01']} / "
            f"18点 {slots['02']} / 24点 {slots['03']}"
            f"  {suffix}"
        )
        self.summary_table.setRowCount(len(rows) + 1)
        self.summary_table.clearContents()
        for row_number, item in enumerate(rows):
            values = [item.get("sheet", ""), item.get("category", ""),
                      item.get("01", 0), item.get("02", 0), item.get("03", 0),
                      item.get("total", 0)]
            for column, value in enumerate(values):
                cell=QtWidgets.QTableWidgetItem(str(value))
                if column in (2,3,4) and type(value) is int and value>=0:
                    cell.setData(QtCore.Qt.ItemDataRole.UserRole,{'date':day,'sheet':str(item.get('sheet','')),
                        'category':str(item.get('category','')),'slot':('01','02','03')[column-2],'count':value})
                    cell.setToolTip('可单独或多选提交此数量；按当前数值覆盖写入对应时段格，不累加。')
                self.summary_table.setItem(row_number,column,cell)
        total_values = ["合计", "", slots["01"], slots["02"], slots["03"], daily_total]
        for column, value in enumerate(total_values):
            cell = QtWidgets.QTableWidgetItem(str(value))
            font = cell.font()
            font.setBold(True)
            cell.setFont(font)
            self.summary_table.setItem(len(rows), column, cell)

    def show_error(self, error):
        self._progress_refresh_failed = True
        self._render_sync_progress()
        self.status.setText("刷新失败，原统计数据未改动")
        self.details.setPlainText(error)
        self.details_toggle.setChecked(True)
        self.tabs.setTabText(self.settings_tab_index, "设置与记录 · 错误")
        self.tabs.setCurrentIndex(self.settings_tab_index)

    def show_sync_progress(self, progress):
        self._sync_progress = dict(progress or {})
        self._progress_refresh_failed = False
        self._render_sync_progress()

    def _render_sync_progress(self):
        p = self._sync_progress
        manual = p.get("manual_refresh") or {}
        latest = str(manual.get("latest_date") or "")
        recorded = QtCore.QDate.fromString(latest, "yyyy-MM-dd")
        valid = recorded.isValid() and recorded <= self.folder_day.maximumDate()
        text = f"手动刷新至：{latest}" if valid else "手动刷新至：尚无手动刷新记录"
        requested = manual.get('requested_dates')
        if isinstance(requested, list) and requested:
            text = '手动刷新日期：' + '、'.join(requested)
            if not valid: text += '（未取得可确认的同步记录）'
        elif valid:
            text += '（全量刷新记录，非当前所选日期）'
        raw = str(manual.get("updated_at") or "")
        if raw and not valid and not requested:
            text = "手动刷新至：本次未取得可确认的统计日期"
        if raw:
            try:
                text += "  ｜  手动刷新时间：" + datetime.fromisoformat(raw).astimezone().strftime("%Y-%m-%d %H:%M")
            except ValueError:
                text += "  ｜  手动刷新时间未知"
        self.sync_progress_heading.setText(text)
        self.latest_date_button.setEnabled(valid)
        dates = list(p.get("dates") or [])
        selected = self.folder_day.date().toString("yyyy-MM-dd")
        count = next((item.get("cells", 0) for item in dates if item.get("date") == selected), 0)
        selected_note = f"当前所选 {selected}：已有 {count} 条同步记录" if count else f"当前所选 {selected}：尚无同步记录"
        warning_count = p.get("warning_count")
        if isinstance(warning_count, int) and warning_count > 0:
            detail = f"最近刷新仍有 {warning_count} 条待处理，不能视为全部完成。"
        elif warning_count == 0:
            detail = "最近刷新无待处理提示；这里只证明已有记录，不保证未扫描的视频都已统计。"
        else:
            detail = "历史记录未保存待处理数量，请刷新确认完整性。"
        if self._progress_refresh_failed:
            detail = "本次刷新失败；以上保留的是此前成功同步记录。"
        queue = getattr(self, "review_queue", None)
        if queue is not None and self._pending_review_count:
            detail += f" 另有 {self._pending_review_count} 条待审核未计数。"
        range_note = f"自动/手动同步记录范围 {p.get('first_date', '')} 至 {p.get('latest_date', '')}（{len(dates)} 个日期）；" if dates else ""
        newer = bool(p.get("updated_at") and p.get("updated_at") != manual.get("updated_at"))
        manual_note = "自动同步已有更新，仍需手动刷新核对；不会推进上方日期。" if newer else "自动同步不算手动核对；上方日期仅来自手动刷新。"
        self.sync_progress_note.setText(manual_note + "\n" + range_note + selected_note + "。\n" + detail)
        self.sync_progress_heading.setToolTip(
            "最近一次手动刷新涉及的最晚成功同步交付日期及操作时间；不代表之前每一天都完整。旧记录无法确定是否手动操作，不冒充手动记录。\n"
            + "\n".join(f"{item.get('date')}：{item.get('cells', 0)} 条同步记录" for item in reversed(dates[-31:]))
        )

    def _jump_to_latest_date(self):
        day = str((self._sync_progress.get("manual_refresh") or {}).get("latest_date") or "")
        value = QtCore.QDate.fromString(day, "yyyy-MM-dd")
        if value.isValid() and value <= self.folder_day.maximumDate():
            self.folder_day.setDate(value)
            self.tabs.setCurrentIndex(0)
            self.view_date_requested.emit(day)
