"""Host-owned plugin startup preferences, independent of plugin business data."""

from copy import deepcopy

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from app_plugins.host import developer_reload_available, plugin_enabled_states


class PluginManagerDialog(QtWidgets.QDialog):
    def __init__(self, host, parent=None):
        super().__init__(parent)
        self.host = host
        self.setWindowTitle("插件管理")
        self.resize(780, 580)
        self.setMinimumSize(590, 400)
        self._loading = False
        self._snapshot = {}
        self._baseline = {}
        self._reload_feedback = ""
        layout = QtWidgets.QVBoxLayout(self)
        title = QtWidgets.QLabel("选择这台电脑需要的插件", self)
        title.setStyleSheet("font-weight:600;font-size:16px;")
        layout.addWidget(title)
        note = WrappedHint(
            "勾选启用，取消勾选禁用；保存后重启生效。禁用不会删除配置或业务数据。\n"
            "发给组员前，可关闭垃圾分类提醒、做饭小助手等个人用途插件。", self)
        if developer_reload_available():
            note.setText(note.text() + "\n源码开发：选中插件后可重载已支持的项目。正在渲染或收尾时只提示等待，不会取消任务。")
        note.setWordWrap(True)
        layout.addWidget(note)
        search_row = QtWidgets.QHBoxLayout()
        self.search = QtWidgets.QLineEdit(self)
        self.search.setPlaceholderText("搜索插件名称或 ID…")
        self.search.setClearButtonEnabled(True)
        search_row.addWidget(self.search, 1)
        bulk = QtWidgets.QToolButton(self)
        bulk.setText("批量设置")
        bulk.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QtWidgets.QMenu(bulk)
        self.add_selection_actions(menu)
        bulk.setMenu(menu)
        search_row.addWidget(bulk)
        layout.addLayout(search_row)
        self.table = QtWidgets.QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(("下次启用", "插件", "版本", "本次运行"))
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.context_menu)
        self.table.itemChanged.connect(self.refresh_status)
        self.search.textChanged.connect(self.filter_rows)
        layout.addWidget(self.table, 1)
        self.status = WrappedHint(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QtWidgets.QDialogButtonBox(self)
        self.reload_button = None
        if developer_reload_available():
            self.reload_button = buttons.addButton("重载所选插件", QtWidgets.QDialogButtonBox.ButtonRole.ActionRole)
            self.reload_button.clicked.connect(self.reload_selected)
            self.table.itemSelectionChanged.connect(self._update_reload_button)
            self.reload_button.setEnabled(False)
            self.reload_button.setToolTip("源码开发功能：先选一个支持重载的插件。")
        self.save_button = buttons.addButton("保存启停设置", QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("关闭", QtWidgets.QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def reload(self, *, preserve_choices=False):
        unsaved = {key: value for key, value in self.choices().items() if value != self._baseline.get(key)} \
            if preserve_choices else {}
        selected = set(self._selected_ids()) if preserve_choices else set()
        if not preserve_choices:
            self._reload_feedback = ""
        self._loading = True
        try:
            self._snapshot = deepcopy(self.host.main_window.load_config())
            states = plugin_enabled_states(self._snapshot)
            entries = self.host.plugin_entries()
            self._baseline = {entry["plugin_id"]: states.get(entry["plugin_id"], True)
                              for entry in entries}
            self.table.clearSelection()
            self.table.setRowCount(len(entries))
            for row, entry in enumerate(entries):
                check = QtWidgets.QTableWidgetItem()
                check.setData(QtCore.Qt.ItemDataRole.UserRole, entry["plugin_id"])
                check.setFlags(QtCore.Qt.ItemFlag.ItemIsEnabled |
                               QtCore.Qt.ItemFlag.ItemIsSelectable |
                               QtCore.Qt.ItemFlag.ItemIsUserCheckable)
                check.setCheckState(QtCore.Qt.CheckState.Checked if unsaved.get(entry["plugin_id"], self._baseline[entry["plugin_id"]])
                                    else QtCore.Qt.CheckState.Unchecked)
                self.table.setItem(row, 0, check)
                name = QtWidgets.QTableWidgetItem(entry["name"])
                name.setToolTip("插件 ID：" + entry["plugin_id"])
                self.table.setItem(row, 1, name)
                self.table.setItem(row, 2, QtWidgets.QTableWidgetItem(entry["version"]))
                status = "启动异常" if entry["error"] else "已启用" if entry["enabled"] else "已禁用"
                tip = entry["error"] or "这是本次运行状态，不随勾选即时改变。"
                if developer_reload_available() and entry["enabled"] and not entry["error"]:
                    reload_reason = self.host.developer_reload_reason(entry["plugin_id"])
                    if not reload_reason:
                        status = "已启用 · 可重载"
                        tip = "支持源码热重载：关闭插件窗口后点击下方「重载所选插件」即可生效，无需重启主程序。"
                    else:
                        tip = reload_reason
                item = QtWidgets.QTableWidgetItem(status)
                item.setToolTip(tip)
                self.table.setItem(row, 3, item)
            self.filter_rows()
            for row, entry in enumerate(entries):
                if entry["plugin_id"] in selected and not self.table.isRowHidden(row):
                    self.table.setRangeSelected(QtWidgets.QTableWidgetSelectionRange(row, 0, row, 3), True)
        finally:
            self._loading = False
        self.refresh_status()

    def choices(self):
        return {self.table.item(row, 0).data(QtCore.Qt.ItemDataRole.UserRole):
                self.table.item(row, 0).checkState() == QtCore.Qt.CheckState.Checked
                for row in range(self.table.rowCount())}

    def refresh_status(self, *_args):
        if self._loading:
            return
        choices = self.choices()
        unsaved = sum(value != self._baseline[key] for key, value in choices.items())
        pending = sum(value != self.host.is_enabled(key) for key, value in choices.items())
        self.status.setText(f"共 {len(choices)} 个插件 · 下次启用 {sum(choices.values())} 个 · "
                            f"未保存 {unsaved} 项 · 重启后改变 {pending} 项"
                            + ("\n" + self._reload_feedback if self._reload_feedback else ""))
        self.save_button.setEnabled(bool(unsaved))
        self._update_reload_button()

    def filter_rows(self, *_args):
        text = self.search.text().strip().casefold()
        for row in range(self.table.rowCount()):
            name = self.table.item(row, 1)
            identifier = self.table.item(row, 0).data(QtCore.Qt.ItemDataRole.UserRole)
            self.table.setRowHidden(row, text not in (name.text() + " " + identifier).casefold())
        self._update_reload_button()

    def _selected_ids(self):
        return [self.table.item(index.row(), 0).data(QtCore.Qt.ItemDataRole.UserRole)
                for index in self.table.selectionModel().selectedRows()
                if not self.table.isRowHidden(index.row()) and self.table.item(index.row(), 0) is not None]

    def _reload_selection(self):
        ids = self._selected_ids()
        if not ids:
            return [], "请先选中一个或多个支持重载的插件。"
        if len(ids) == 1:
            reason = self.host.developer_reload_reason(ids[0])
            return ([], reason) if reason else (ids, "")
        reloadable = [pid for pid in ids if not self.host.developer_reload_reason(pid)]
        if not reloadable:
            return [], "所选插件均不支持热重载，请重启主程序生效。"
        return reloadable, ""

    def _update_reload_button(self):
        if self._loading or self.reload_button is None:
            return
        plugin_ids, reason = self._reload_selection()
        self.reload_button.setEnabled(bool(plugin_ids))
        self.reload_button.setToolTip(reason or f"重新加载所选 {len(plugin_ids)} 个插件的 Python 源码，不保存启停勾选。")

    def reload_selected(self):
        if self.reload_button is None or not developer_reload_available():
            return
        plugin_ids, reason = self._reload_selection()
        if not plugin_ids:
            self._reload_feedback = reason
            self.refresh_status()
            return
        reloaded = []
        failed = []
        for plugin_id in plugin_ids:
            try:
                plugin = self.host.reload_plugin_for_development(plugin_id)
                name = getattr(plugin, "display_name", plugin_id)
                ver = getattr(plugin, "version", "")
                reloaded.append(f"{name} v{ver}" if ver else name)
                self.host.main_window.appendLog(f"[插件管理] {plugin_id} 源码已重载。")
            except Exception as error:
                failed.append(f"{plugin_id}：{error}")
                self.host.main_window.appendLog(f"[插件管理] {plugin_id} 重载未完成：{type(error).__name__}: {error}")
        parts = []
        if reloaded:
            parts.append("已重载：" + "、".join(reloaded) + "。")
        if failed:
            parts.append("未切换：" + "；".join(failed))
        self._reload_feedback = " ".join(parts)
        if reloaded:
            self.reload(preserve_choices=True)
        else:
            self.refresh_status()

    def add_selection_actions(self, menu):
        for title, value in (("启用选中的插件", True), ("禁用选中的插件", False)):
            menu.addAction(title).triggered.connect(lambda _checked=False, state=value: self.set_selected(state))
        menu.addSeparator()
        menu.addAction("选择当前显示的全部插件").triggered.connect(self.select_visible)
        menu.addAction("取消选择").triggered.connect(lambda: self.table.clearSelection())

    def set_selected(self, enabled):
        rows = {index.row() for index in self.table.selectionModel().selectedRows()
                if not self.table.isRowHidden(index.row())}
        for row in rows:
            self.table.item(row, 0).setCheckState(QtCore.Qt.CheckState.Checked if enabled
                                                else QtCore.Qt.CheckState.Unchecked)

    def select_visible(self):
        self.table.clearSelection()
        for row in range(self.table.rowCount()):
            if not self.table.isRowHidden(row):
                self.table.setRangeSelected(QtWidgets.QTableWidgetSelectionRange(row, 0, row, 3), True)

    def context_menu(self, position):
        index = self.table.indexAt(position)
        if index.isValid() and not self.table.selectionModel().isRowSelected(index.row()):
            self.table.clearSelection()
            self.table.selectRow(index.row())
        menu = self._create_context_menu()
        menu.exec(self.table.viewport().mapToGlobal(position))

    def _create_context_menu(self):
        menu = QtWidgets.QMenu(self)
        if self.reload_button is not None and developer_reload_available():
            menu.setToolTipsVisible(True)
            plugin_ids, reason = self._reload_selection()
            action = menu.addAction("重载所选插件", self.reload_selected)
            action.setEnabled(bool(plugin_ids))
            action.setToolTip(reason or "重新读取所选插件的 Python 源码")
            menu.addSeparator()
        self.add_selection_actions(menu)
        return menu

    def save(self):
        choices = self.choices()
        updates = {key: value for key, value in choices.items() if self._baseline[key] != value}
        if not updates:
            return
        try:
            if not self.host.save_plugin_states(updates, expected=self._snapshot):
                return
        except Exception as error:
            self.host.main_window.appendLog(f"[插件管理] 保存失败：{error}")
            QtWidgets.QMessageBox.warning(self, "插件管理", "保存失败，未改变运行状态。\n" + str(error))
            return
        self.host.main_window.appendLog("[插件管理] 启停设置已保存，请重启程序后生效；当前任务未中断。")
        self.reload()
        QtWidgets.QMessageBox.information(self, "启停设置已保存",
                                         "请重启程序后生效。当前运行中的任务没有被中断，插件数据未删除。")
