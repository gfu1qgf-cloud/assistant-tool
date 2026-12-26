"""Find existing application actions by title, plugin, or menu location."""
from dataclasses import dataclass
import re
import unicodedata

from qt_compat import QtCore, QtGui, QtWidgets, is_qobject_deleted
from PYUI.wrapped_hint import WrappedHint


def _normalize(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _task_selection(window):
    rows = window.selectedTaskRows()
    selected = tuple((row, window.task_list[row]) for row in rows if 0 <= row < len(window.task_list))
    return window.loaded_project_dir, selected


@dataclass(frozen=True)
class _Entry:
    action: QtGui.QAction
    title: str
    location: str
    description: str = ""
    keywords: str = ""
    score: float = 0.0
    task_scoped: bool = False

    @classmethod
    def from_action(cls, action, location, *, keywords="", score=0.0, task_scoped=False):
        title = re.sub(r"&(.)", r"\1", action.text().split("\t", 1)[0])
        return cls(action, title, location, action.toolTip(), keywords, score, task_scoped)

    def can_trigger(self):
        return (
            not is_qobject_deleted(self.action) and self.action.isVisible() and self.action.isEnabled()
        )


class FeatureSearchDialog(QtWidgets.QDialog):
    def __init__(self, window, navigation_actions):
        super().__init__(window)
        self.setWindowTitle("查找功能")
        self.resize(670, 470)
        self.chosen = None
        self._project, self._selection = _task_selection(window)
        self._entries = [
            _Entry.from_action(action, "主窗口", keywords=keywords)
            for action, keywords in navigation_actions
        ]
        host = window.plugin_host
        self._entries.extend(
            _Entry.from_action(action, location, keywords=command_id.replace("_", " "), score=score)
            for command_id, action, location, score in host.feature_search_actions()
        )
        if self._selection:
            context_menu = QtWidgets.QMenu(self)
            rows = [row for row, _task in self._selection]
            for action in host.populate_task_context_menu(context_menu, rows):
                command_id = action.property("plugin_command_id")
                self._entries.append(_Entry.from_action(
                    action, f"所选任务 › {action.parent().title()}",
                    keywords=command_id.replace("_", " "), task_scoped=True,
                ))

        layout = QtWidgets.QVBoxLayout(self)
        self.search = QtWidgets.QLineEdit(self)
        self.search.setPlaceholderText("输入功能名称或关键词，例如 智能剪辑、SRT、后台任务")
        self.search.setAccessibleName("搜索功能")
        self.search.setClearButtonEnabled(True)
        self.search.installEventFilter(self)
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)

        self.hint = WrappedHint(self)
        self.hint.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        self.matches = QtWidgets.QTreeWidget(self)
        self.matches.setColumnCount(2)
        self.matches.setHeaderLabels(["功能", "位置"])
        self.matches.setRootIsDecorated(False)
        self.matches.setAlternatingRowColors(True)
        self.matches.setUniformRowHeights(True)
        self.matches.setTextElideMode(QtCore.Qt.TextElideMode.ElideRight)
        self.matches.header().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.matches.header().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Interactive)
        self.matches.setColumnWidth(1, 214)
        self.matches.currentItemChanged.connect(self._update_action)
        self.matches.itemActivated.connect(lambda _item, _column: self._accept_current())
        layout.addWidget(self.matches, 1)

        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Cancel, self)
        self.run_button = buttons.addButton("执行所选", QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        self.run_button.setDefault(True)
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._accept_current)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._filter("")
        self.search.setFocus()

    def _filter(self, text):
        query = _normalize(text)
        tokens = query.split()
        results = []
        for index, entry in enumerate(self._entries):
            if is_qobject_deleted(entry.action) or not entry.action.isVisible():
                continue
            title = _normalize(entry.title).rstrip(".…")
            if all(token in title for token in tokens):
                quality = 0 if query == title else 1 if title.startswith(query) else 2
            else:
                details = _normalize(f"{entry.title} {entry.location} {entry.keywords} {entry.description}")
                if not all(token in details for token in tokens):
                    continue
                quality = 3
            results.append((quality, not entry.can_trigger(), -entry.score, index))

        self.matches.clear()
        for _quality, unavailable, _score, index in sorted(results):
            entry = self._entries[index]
            title = entry.title
            if entry.action.isCheckable():
                title += "（已启用）" if entry.action.isChecked() else "（未启用）"
            item = QtWidgets.QTreeWidgetItem([title, entry.location + (" · 暂不可用" if unavailable else "")])
            item.setToolTip(0, entry.description or entry.title)
            item.setToolTip(1, entry.location)
            item.setData(0, QtCore.Qt.ItemDataRole.UserRole, index)
            self.matches.addTopLevelItem(item)
        if results:
            self.matches.setCurrentItem(self.matches.topLevelItem(0))
        selection_hint = f"已选 {len(self._selection)} 个任务" if self._selection else "选中任务后可查找对应的右键功能"
        self.hint.setText((f"{len(results)} 项功能" if results else "没有找到匹配的功能") + "  ·  " + selection_hint)
        self._update_action()

    def _current_entry(self):
        item = self.matches.currentItem()
        return self._entries[item.data(0, QtCore.Qt.ItemDataRole.UserRole)] if item else None

    def _update_action(self, *_args):
        entry = self._current_entry()
        self.run_button.setEnabled(entry is not None and entry.can_trigger())

    def _accept_current(self):
        entry = self._current_entry()
        if entry is not None and entry.can_trigger():
            self.chosen = entry
            self.accept()

    def eventFilter(self, watched, event):
        if watched is self.search and event.type() == QtCore.QEvent.Type.KeyPress:
            key = event.key()
            if key in (QtCore.Qt.Key.Key_Up, QtCore.Qt.Key.Key_Down) and self.matches.topLevelItemCount():
                index = self.matches.indexOfTopLevelItem(self.matches.currentItem())
                step = 1 if key == QtCore.Qt.Key.Key_Down else -1
                index = max(0, min(index + step, self.matches.topLevelItemCount() - 1))
                self.matches.setCurrentItem(self.matches.topLevelItem(index))
                return True
        return super().eventFilter(watched, event)

    def trigger_chosen(self):
        entry = self.chosen
        self.chosen = None
        if entry is None or not entry.can_trigger():
            return False
        window = self.parentWidget()
        if entry.task_scoped:
            project, selection = _task_selection(window)
            if (project != self._project or len(selection) != len(self._selection)
                    or any(row != old_row or task is not old_task
                           for (row, task), (old_row, old_task) in zip(selection, self._selection))):
                QtWidgets.QMessageBox.information(window, "所选任务已变化", "请重新打开查找功能，确认要操作的任务。")
                return False
        entry.action.trigger()
        return True
