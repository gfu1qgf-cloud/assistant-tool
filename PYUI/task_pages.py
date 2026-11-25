"""Two views of the same task table, keeping stable source row indices."""
import re
import unicodedata

from qt_compat import QtCore, QtWidgets


_REELS = re.compile(r"(?<![a-z])reels?(?![a-z])")
_ORAL = re.compile(r"口播|(?<![a-z])(?:oral|talking[\s_-]*head)(?![a-z])")


def task_page_kind(task):
    for field in ("task_type", "submission_task_type"):
        value = unicodedata.normalize("NFKC", str(getattr(task, field, "") or "")).casefold()
        if _REELS.search(value):
            return "reels"
        if _ORAL.search(value):
            return "oral"
    return "other"


class TaskPages(QtCore.QObject):
    page_changed = QtCore.pyqtSignal()

    def __init__(self, table, parent):
        super().__init__(parent)
        self.table = table
        self.tabs = QtWidgets.QTabBar(parent)
        self.tabs.setObjectName("task_page_tabs")
        self.tabs.setAccessibleName("任务类型分页")
        self.tabs.setDocumentMode(True)
        self.tabs.setExpanding(False)
        self.tabs.setDrawBase(False)
        self.tabs.addTab("口播 (0)")
        self.tabs.addTab("REELS (0)")
        self._page = 0
        self._scroll = [0, 0]
        self._kinds = ()
        self._unread_rows = None
        self.tabs.currentChanged.connect(self._switch_page)

    def set_tasks(self, tasks):
        self._kinds = tuple(task_page_kind(task) for task in tasks)
        oral = self._kinds.count("oral")
        reels = self._kinds.count("reels")
        others = len(self._kinds) - oral - reels
        self.tabs.setTabText(0, f"口播 ({oral})")
        self.tabs.setTabText(1, f"REELS ({reels})" + (f" · 其他 {others}" if others else ""))
        self.tabs.setTabToolTip(0, "显示口播任务")
        self.tabs.setTabToolTip(1, "显示 REELS 和未归入这两类的其他任务" if others else "显示 REELS 任务")
        counts = (oral, reels + others)
        # A table with only one kind opens on the populated page automatically.
        if not counts[self._page] and counts[1 - self._page]:
            new_page = 1 - self._page
            with QtCore.QSignalBlocker(self.tabs):
                self.tabs.setCurrentIndex(new_page)
            self._switch_page(new_page, focus=False)
        else:
            self._apply()

    def reset_scroll(self):
        self._scroll = [0, 0]
        self.table.verticalScrollBar().setValue(0)

    def set_unread_rows(self, rows):
        unread = None if rows is None else frozenset(rows)
        if unread != self._unread_rows:
            self._unread_rows = unread
            self._apply()

    def _switch_page(self, index, *, focus=True):
        if index not in (0, 1) or index == self._page:
            return
        self._scroll[self._page] = self.table.verticalScrollBar().value()
        self.table.clearSelection()
        self._page = index
        self.page_changed.emit()
        self._apply()
        self.table.verticalScrollBar().setValue(self._scroll[index])
        # Ctrl+A after switching applies to the table, not the tab bar.
        if focus:
            self.table.setFocus(QtCore.Qt.FocusReason.OtherFocusReason)

    def _apply(self):
        table = self.table
        updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            self._deselect_hidden()
            unread = self._unread_rows
            for row, kind in enumerate(self._kinds):
                visible = (kind == "oral") == (self._page == 0) and (unread is None or row in unread)
                if table.isRowHidden(row) == visible:
                    table.setRowHidden(row, not visible)
            self._deselect_hidden()
        finally:
            table.setUpdatesEnabled(updates)

    def _deselect_hidden(self):
        selection = self.table.selectionModel()
        flags = QtCore.QItemSelectionModel.SelectionFlag
        for index in selection.selectedRows():
            if self.table.isRowHidden(index.row()):
                selection.select(index, flags.Deselect | flags.Rows)
