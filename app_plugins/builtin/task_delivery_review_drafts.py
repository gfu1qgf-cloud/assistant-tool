"""Local, copy-ready review sheet; opening and copying never contact Google."""
from datetime import date, timedelta
from html import escape

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.ClipboardHelper import set_internal_clipboard_text
from model.ReviewSheetDrafts import (
    HEADERS, RECENT_DAYS, mark_review_drafts_pasted, recover_recent_review_drafts,
    review_drafts, review_drafts_tsv, review_submitter,
)


class ReviewDraftTable(QtWidgets.QTableWidget):
    copy_requested = QtCore.pyqtSignal()

    def keyPressEvent(self, event):
        if event.matches(QtGui.QKeySequence.StandardKey.Copy):
            self.copy_requested.emit()
            event.accept()
        else:
            super().keyPressEvent(event)


class ReviewDraftDialog(QtWidgets.QDialog):
    def __init__(self, load_config, parent=None):
        super().__init__(parent)
        self.load_config = load_config
        self.setWindowTitle("今日审核表")
        self.resize(850, 450)
        self.records, self.visible_rows = [], []
        layout = QtWidgets.QVBoxLayout(self)
        note = WrappedHint("只保存本地，今天最新入表的记录排在最上面。复制后，在 Google 审核表选中第一行空白的「提交日期」格，再粘贴。"
                                "成品栏显示可点击的文件名；只复制三列数据，不带表头。")
        note.setWordWrap(True)
        layout.addWidget(note)

        bar = QtWidgets.QHBoxLayout()
        bar.addWidget(QtWidgets.QLabel("提交日期"))
        self.day = QtWidgets.QComboBox()
        self.day.currentIndexChanged.connect(self.render)
        bar.addWidget(self.day)
        self.today_button = QtWidgets.QPushButton("回到今天")
        self.today_button.clicked.connect(lambda: self.refresh(reset_day=True))
        bar.addWidget(self.today_button)
        self.show_pasted = QtWidgets.QCheckBox("显示已粘贴／已替换")
        self.show_pasted.toggled.connect(self.render)
        bar.addWidget(self.show_pasted)
        bar.addStretch()
        self.recover_button = QtWidgets.QPushButton("从本机上传记录补找")
        self.recover_button.clicked.connect(lambda: self.refresh(recover=True))
        bar.addWidget(self.recover_button)
        layout.addLayout(bar)
        self.table = ReviewDraftTable(0, len(HEADERS), self)
        self.table.setHorizontalHeaderLabels(HEADERS)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setColumnWidth(0, 155)
        self.table.setColumnWidth(1, 140)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.copy_requested.connect(self.copy_selected)
        self.table.cellDoubleClicked.connect(self._open_product)
        self.table.itemSelectionChanged.connect(self._update_actions)
        layout.addWidget(self.table, 1)

        buttons = QtWidgets.QHBoxLayout()
        self.status = WrappedHint()
        self.status.setWordWrap(True)
        buttons.addWidget(self.status, 1)
        self.copy_selected_button = QtWidgets.QPushButton("复制所选行")
        self.copy_selected_button.clicked.connect(self.copy_selected)
        buttons.addWidget(self.copy_selected_button)
        self.pasted_button = QtWidgets.QPushButton("标记所选已粘贴")
        self.pasted_button.setToolTip("确实填完 Google 审核表后再标记。标记不会自动填写，也不会删除本地记录。")
        self.pasted_button.clicked.connect(self.mark_selected_pasted)
        buttons.addWidget(self.pasted_button)
        self.copy_all_button = QtWidgets.QPushButton("复制该日未填")
        self.copy_all_button.clicked.connect(self.copy_all)
        buttons.addWidget(self.copy_all_button)
        layout.addLayout(buttons)
        self.refresh()

    def refresh(self, *, recover=False, reset_day=False):
        today = date.today().isoformat()
        shown_before = {row["id"] for row in self.records if row["date"] == today and self._pending(row)}
        try:
            recovered = recover_recent_review_drafts(self.load_config()) if recover else 0
            self.records = review_drafts()
        except (OSError, ValueError) as error:
            self.status.setText(str(error))
            return
        selected = today if reset_day else self.day.currentData() or today
        threshold = (date.today() - timedelta(days=RECENT_DAYS - 1)).isoformat()
        dates = {row["date"] for row in self.records} | {today}
        with QtCore.QSignalBlocker(self.day):
            self.day.clear()
            for day in sorted(dates, reverse=True):
                label = f"今天 · {day}" if day == today else day + ("（较早）" if day < threshold else "")
                self.day.addItem(label, day)
            self.day.setCurrentIndex(max(0, self.day.findData(selected)))
        self.render()
        if selected == today and (reset_day or any(row["id"] not in shown_before and self._pending(row)
                                                   for row in self.visible_rows)):
            self.table.scrollToTop()
        if recover:
            self.status.setText(f"从最近 {RECENT_DAYS} 天本机记录补找 {recovered} 条；未联网、未写云端。")

    def render(self, *_):
        day = self.day.currentData()
        today = date.today().isoformat()
        rows, seen, updates = [], set(), set()
        today_pending = 0
        for row in self.records:
            if row["date"] == day:
                rows.append(row)
                if row.get("review_resubmitted") or row["key"] in seen:
                    updates.add(row["id"])
            seen.add(row["key"])
            if row["date"] == today and self._pending(row):
                today_pending += 1
        if day == today:
            rows.reverse()
        pending = sum(self._pending(row) for row in rows)
        pasted = sum(bool(row.get("pasted")) for row in rows)
        replaced = sum(bool(row.get("superseded")) for row in rows)
        self.visible_rows = [row for row in rows if self.show_pasted.isChecked() or self._pending(row)]
        self.today_button.setVisible(day != today)
        self.today_button.setText(f"回到今天（{today_pending} 条待填）")
        fallback = review_submitter(self.load_config())
        with QtCore.QSignalBlocker(self.table):
            self.table.clearContents()
            self.table.clearSelection()
            self.table.setRowCount(len(self.visible_rows))
            for index, row in enumerate(self.visible_rows):
                updated = row["id"] in updates
                title = ("【更新版】" if updated else "") + row["name"]
                for col, value in enumerate((row["date"], row["submitter"] or fallback, title)):
                    item = QtWidgets.QTableWidgetItem(value)
                    state = "已被同链接新版替换，不再作为待填行" if row.get("superseded") else (
                        "已粘贴" if row.get("pasted") else "未标记粘贴")
                    tip = row["name"] + "\n" + state
                    if updated:
                        tip += "\n同一成品链接的更新版本。"
                    if col == 2 and not row.get("superseded"):
                        tip += "\n双击打开：" + row["link"]
                        item.setForeground(self.table.palette().color(QtGui.QPalette.ColorRole.Link))
                        font = item.font()
                        font.setUnderline(True)
                        if updated:
                            font.setBold(True)
                        item.setFont(font)
                    elif not self._pending(row):
                        item.setForeground(self.table.palette().color(QtGui.QPalette.ColorRole.PlaceholderText))
                    item.setToolTip("<qt>" + escape(tip).replace("\n", "<br>") + "</qt>")
                    self.table.setItem(index, col, item)
        self.status.setText(f"未填 {pending} 条 · 已粘贴 {pasted} 条 · 已替换 {replaced} 条｜记录不自动删除")
        self.copy_all_button.setEnabled(bool(pending))
        self._update_actions()

    def _selected(self):
        return [self.visible_rows[index] for index in sorted(
            item.row() for item in self.table.selectionModel().selectedRows())]

    def _open_product(self, row, column):
        if column == 2 and 0 <= row < len(self.visible_rows):
            record = self.visible_rows[row]
            if not record.get("superseded"):
                QtGui.QDesktopServices.openUrl(QtCore.QUrl(record["link"]))

    @staticmethod
    def _pending(row):
        return not (row.get("pasted") or row.get("superseded"))

    def _update_actions(self):
        rows = self._selected()
        self.copy_selected_button.setEnabled(any(not row.get("superseded") for row in rows))
        self.pasted_button.setEnabled(any(self._pending(row) for row in rows))

    def _copy(self, rows):
        if not rows:
            return
        fallback = review_submitter(self.load_config())
        if any(not (row["submitter"] or fallback) for row in rows):
            self.status.setText("缺少提交人员。请先在「程序设置 → 整理任务结果」填写审核提交人。")
            return
        set_internal_clipboard_text(review_drafts_tsv(rows, fallback))
        self.status.setText(f"已复制 {len(rows)} 行，不含表头。粘贴成功后可手动标记；原记录未删除。")

    def copy_selected(self):
        self._copy([row for row in self._selected() if not row.get("superseded")])

    def copy_all(self):
        # Keep copy-all in the original receipt order even when today is newest-first onscreen.
        day = self.day.currentData()
        self._copy([row for row in self.records if row["date"] == day and self._pending(row)])

    def mark_selected_pasted(self):
        ids = {row["id"] for row in self._selected() if self._pending(row)}
        if not ids:
            return
        try:
            count = mark_review_drafts_pasted(ids)
        except (OSError, ValueError) as error:
            self.status.setText("未能标记为已粘贴：" + str(error))
            return
        self.refresh()
        self.status.setText(f"已标记 {count} 条；原记录已保留，勾选「显示已粘贴／已替换」可查看。")
