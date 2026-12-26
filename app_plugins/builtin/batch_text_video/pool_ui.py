"""Small reusable pool tables and an explicit pairing preview."""
from pathlib import Path
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .component_ui import Combo
from .pools import pairing_plan
from .custom_pools import pool_choices, get_pool, assign_voices
from .audio_sources import pool_voice, voice_library, voice_choices
from .audio_ui import AudioSourceCard


class ResourceTable(QtWidgets.QTableWidget):
    removeRequested = QtCore.pyqtSignal()
    moveRequested = QtCore.pyqtSignal(int)
    filesDropped = QtCore.pyqtSignal(object)
    copyRequested = QtCore.pyqtSignal()
    pasteRequested = QtCore.pyqtSignal()

    def dragEnterEvent(self, event):
        if not self.read_only and self.acceptDrops() and event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        if not self.read_only and self.acceptDrops() and event.mimeData().hasUrls():
            self.filesDropped.emit([url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()])
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()

    def __init__(self, headers, parent=None):
        super().__init__(0, len(headers), parent)
        self.read_only = False
        self.setHorizontalHeaderLabels(headers)
        self.setSelectionBehavior(self.SelectionBehavior.SelectRows)
        self.setSelectionMode(self.SelectionMode.ExtendedSelection)
        self.setEditTriggers(self.EditTrigger.NoEditTriggers)
        self.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.setTextElideMode(QtCore.Qt.TextElideMode.ElideRight)
        from .thumbnails import attach
        attach(self)

    def identifiers(self):
        return [self.item(row, 0).data(QtCore.Qt.ItemDataRole.UserRole)
                for row in sorted({index.row() for index in self.selectedIndexes()})]

    def keyPressEvent(self, event):
        if event.matches(QtGui.QKeySequence.StandardKey.Copy):
            self.copyRequested.emit()
            event.accept()
            return
        if event.matches(QtGui.QKeySequence.StandardKey.Paste):
            self.pasteRequested.emit()
            event.accept()
            return
        if self.read_only and (event.key() in (QtCore.Qt.Key.Key_Delete, QtCore.Qt.Key.Key_Space) or
                event.modifiers() == QtCore.Qt.KeyboardModifier.AltModifier and
                event.key() in (QtCore.Qt.Key.Key_Up, QtCore.Qt.Key.Key_Down)):
            event.accept()
            return
        if event.key() == QtCore.Qt.Key.Key_Delete:
            self.removeRequested.emit()
            event.accept()
        elif event.modifiers() == QtCore.Qt.KeyboardModifier.AltModifier and event.key() in {
                QtCore.Qt.Key.Key_Up, QtCore.Qt.Key.Key_Down}:
            self.moveRequested.emit(-1 if event.key() == QtCore.Qt.Key.Key_Up else 1)
            event.accept()
        else:
            super().keyPressEvent(event)

    def set_read_only(self, value):
        self.read_only = bool(value)
        with QtCore.QSignalBlocker(self):
            for row in range(self.rowCount()):
                item = self.item(row, 0)
                if item and item.data(QtCore.Qt.ItemDataRole.CheckStateRole) is not None:
                    flag = QtCore.Qt.ItemFlag.ItemIsUserCheckable
                    item.setFlags(item.flags() & ~flag if value else item.flags() | flag)

    def contextMenuEvent(self, event):
        if self.read_only:
            event.ignore()
        else:
            super().contextMenuEvent(event)

    def populate(self, rows):
        # Parameter edits do not change pool contents. Keep existing items,
        # selection, scroll position and decoded icons instead of rebuilding.
        snapshot = [(identifier, tuple(map(str, values)), tooltip, icon)
                    for identifier, values, tooltip, icon in rows]
        if getattr(self, '_display_rows', None) == snapshot and self.rowCount() == len(snapshot):
            return
        selected = set(self.identifiers())
        current = self.item(self.currentRow(), 0)
        current = current.data(QtCore.Qt.ItemDataRole.UserRole) if current else None
        blocker = QtCore.QSignalBlocker(self)
        self.setRowCount(len(rows))
        self.clearSelection()
        selection = self.selectionModel()
        current_found = False
        for row, (identifier, values, tooltip, icon) in enumerate(rows):
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(str(value))
                item.setToolTip(tooltip if column == 0 else str(value))
                if column == 0:
                    item.setData(QtCore.Qt.ItemDataRole.UserRole, identifier)
                    if icon:
                        from .thumbnails import ROLE, descriptor
                        item.setData(ROLE, icon if isinstance(icon, tuple) else descriptor(icon))
                self.setItem(row, column, item)
            if identifier == current:
                current_found = True
                selection.setCurrentIndex(self.model().index(row, 0), QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
            if identifier in selected:
                selection.select(self.model().index(row, 0), QtCore.QItemSelectionModel.SelectionFlag.Select |
                                 QtCore.QItemSelectionModel.SelectionFlag.Rows)
        if not current_found:
            selection.setCurrentIndex(QtCore.QModelIndex(),QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
        del blocker
        self._display_rows = snapshot


class LazyFileCombo(Combo):
    """A large pairing must not duplicate full media lists into every row."""
    def __init__(self, choices, parent=None):
        super().__init__(parent)
        self.choices, self.loaded = choices, False

    def load_choices(self):
        if self.loaded: return
        self.loaded = True
        blocker = QtCore.QSignalBlocker(self)
        known = {self.itemData(i) for i in range(self.count())}
        for path, title in self.choices.items():
            if path not in known:
                self.addItem(title, path)
                self.setItemData(self.count()-1, path, QtCore.Qt.ItemDataRole.ToolTipRole)
        del blocker

    def showPopup(self):
        self.load_choices(); super().showPopup()

    def findData(self, data, role=QtCore.Qt.ItemDataRole.UserRole, flags=QtCore.Qt.MatchFlag.MatchExactly | QtCore.Qt.MatchFlag.MatchCaseSensitive):
        index = super().findData(data, role, flags)
        if index < 0 and isinstance(data, str) and data in self.choices:
            self.load_choices(); index = super().findData(data, role, flags)
        return index


class PairingTable(QtWidgets.QTableWidget):
    """Create media pickers as the pairing rows enter the viewport."""
    def __init__(self, dialog):
        super().__init__(0, 5, dialog)
        self.dialog = dialog
        self.options = None
        self.editors = {}

    def reset_pairs(self, count):
        self.options = None
        for editor in self.editors.values():
            editor.hide()
        self.editors.clear()
        self.clearContents()
        self.setRowCount(count)

    def cellWidget(self, row, column):
        editor = super().cellWidget(row, column)
        if editor is None and self.options is not None and 0 <= row < self.rowCount() and column in (1, 4):
            editor = self.dialog.create_pair_picker(row, column, *self.options)
            self.editors[row, column] = editor
            self.setCellWidget(row, column, editor)
        return editor

    def show_visible_pickers(self):
        if self.options is None or not self.isVisible():
            return
        first = self.rowAt(0)
        if first < 0:
            return
        last = self.rowAt(max(0, self.viewport().height() - 1))
        if last < 0:
            last = self.rowCount() - 1
        for row in range(first, min(last + 2, self.rowCount())):
            self.cellWidget(row, 1)
            self.cellWidget(row, 4)

    def showEvent(self, event):
        super().showEvent(event)
        self.show_visible_pickers()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.show_visible_pickers()

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        self.show_visible_pickers()


class PairingDialog(QtWidgets.QDialog):
    def __init__(self, copies, videos, selected_copies=(), selected_videos=(), parent=None, *, state=None, selected_pool="", selected_voice_pool=""):
        super().__init__(parent)
        self.setWindowTitle("批量搭配 · 先核对，再加入生成队列")
        self.resize(1050, 720)
        self.copies, self.videos = copies, videos
        if state is None:
            from .store import fresh_state
            state = fresh_state()
        self.pool_state = state
        self.selected_copies, self.selected_videos = set(selected_copies), set(selected_videos)
        self.pairs = []
        layout = QtWidgets.QVBoxLayout(self)
        self.mode = Combo()
        for name, key in (("每条文案配一个背景，背景用完循环", "copies"),
                          ("每个背景配一条文案，文案用完循环", "videos"),
                          ("一对一（文案与背景数量须相同）", "one_to_one"),
                          ("所有文案共用第一个背景", "single")):
            self.mode.addItem(name, key)
        if not copies:
            self.mode.setCurrentIndex(1)
        layout.addWidget(self.mode)
        sources = QtWidgets.QFormLayout()
        from .quantity_basis import choices
        self.quantity_basis = Combo()
        for identifier, name in choices(state): self.quantity_basis.addItem(name, identifier)
        saved_basis = state['settings'].get('pairing_quantity_pool', '')
        if saved_basis and self.quantity_basis.findData(saved_basis) < 0:
            self.quantity_basis.addItem('失效的数量基准池（请重新选择）', saved_basis)
        self.quantity_basis.setCurrentIndex(max(0, self.quantity_basis.findData(saved_basis)))
        self.quantity_basis.setToolTip('选择任意默认池或自建池：池中每项生成一个成品。其他文案、背景和人声按各自规则循环；不要求底层背景。')
        sources.addRow('成品数量基准', self.quantity_basis)
        self.video_source = Combo()
        for identifier, name in [("", "默认背景池（视频／图片）"), ("none", "无底层背景（使用控件合成）")] + [
                (pool["id"], pool["name"]) for pool in self.pool_state.get("resource_pools", [])
                if pool["kind"] in {"video", "image", "visual"}]:
            self.video_source.addItem(name, identifier)
        self.video_source.setCurrentIndex(max(0, self.video_source.findData(selected_pool or ("none" if state["settings"].get("background_pool_id") == "none" else ""))))
        sources.addRow("背景素材池", self.video_source)
        layout.addLayout(sources)
        cards = QtWidgets.QHBoxLayout()
        self.voice_card = AudioSourceCard("voice", self.pool_state)
        self.voice_source, self.voice_mode = self.voice_card.pool, self.voice_card.mode
        if selected_voice_pool:
            self.voice_source.setCurrentIndex(max(0, self.voice_source.findData(selected_voice_pool)))
            self.voice_mode.setCurrentIndex(self.voice_mode.findData("rotate"))
        self.music_enabled = QtWidgets.QCheckBox("启用")
        self.music_enabled.setChecked(self.pool_state["settings"].get("music_enabled", True))
        self.music_card = AudioSourceCard("music", self.pool_state, enabled=self.music_enabled)
        cards.addWidget(self.voice_card, 1)
        cards.addWidget(self.music_card, 1)
        layout.addLayout(cards)
        scopes = QtWidgets.QHBoxLayout()
        self.only_copies = QtWidgets.QCheckBox("仅使用选中的文案")
        self.only_videos = QtWidgets.QCheckBox("仅使用选中的背景")
        self.only_copies.setEnabled(bool(selected_copies))
        self.only_videos.setEnabled(bool(selected_videos))
        scopes.addWidget(self.only_copies)
        scopes.addWidget(self.only_videos)
        scopes.addStretch()
        layout.addLayout(scopes)
        self.table = PairingTable(self)
        self.table.setHorizontalHeaderLabels(["文案 / 任务", "背景素材（可更换）", "标题", "成品目录", "人声（可更换）"])
        self.table.setEditTriggers(self.table.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(self.table.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(self.table.SelectionMode.ExtendedSelection)
        self.table.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.voice_menu)
        self.table.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 110)
        self.table.setColumnWidth(2, 185)
        self.table.setColumnWidth(3, 155)
        self.table.setColumnWidth(4, 255)
        self.table.verticalHeader().setDefaultSectionSize(32)
        layout.addWidget(self.table, 1)
        self.status = WrappedHint()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table.setToolTip('每行可指定人声；多选后右键可批量换人声。成品位置使用主窗口的导出设置。')
        self.buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok |
                                                 QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText("应用搭配，加入队列")
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.mode.currentIndexChanged.connect(self.rebuild)
        self.quantity_basis.currentIndexChanged.connect(self.rebuild)
        self.only_copies.toggled.connect(self.rebuild)
        self.only_videos.toggled.connect(self.rebuild)
        self.video_source.currentIndexChanged.connect(self.video_pool_changed)
        self.voice_source.currentIndexChanged.connect(self.rebuild)
        self.voice_mode.currentIndexChanged.connect(self.rebuild)
        self.rebuild()

    def video_pool_changed(self, *_args):
        with QtCore.QSignalBlocker(self.only_videos):
            self.only_videos.setChecked(False)
        self.rebuild()

    def rebuild(self, *_args):
        copies = [item for item in self.copies if not self.only_copies.isChecked() or item["id"] in self.selected_copies]
        identifier = self.video_source.currentData()
        pool_videos = [item["path"] for item in get_pool(self.pool_state, identifier)["items"]] if identifier and identifier != "none" else self.videos
        videos = [] if identifier == "none" else [path for path in pool_videos if not self.only_videos.isChecked() or path in self.selected_videos]
        voice_id = self.voice_source.currentData()
        voice_pool, voices = {}, []
        try:
            voice_pool, voices = voice_library(self.pool_state, voice_id) if voice_id else ({}, [])
            from .quantity_basis import entries
            count_videos = [p for p in self.videos if not self.only_videos.isChecked() or p in self.selected_videos]
            quantity = entries(self.pool_state, self.quantity_basis.currentData(), copies, count_videos)
            self.mode.setVisible(quantity is None)
            self.pairs = assign_voices(pairing_plan(copies, videos, self.mode.currentData(), quantity=quantity), voices, self.voice_mode.currentData())
            basis_note = ('数量依据：'+self.quantity_basis.currentText()+'；其他素材按各自规则轮换。') if quantity is not None else ''
            self.status.setText(f"将搭配{len(self.pairs)}个成品；" + basis_note + ("无底层背景，由控件合成画面。" if not videos else "背景和人声下拉框可逐行调整。"))
        except ValueError as error:
            self.pairs = []
            self.status.setText(str(error))
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setEnabled(bool(self.pairs))
        self.table.setUpdatesEnabled(False)
        try:
            self.populate_pairs(voice_pool, voices, videos)
        finally:
            self.table.setUpdatesEnabled(True)

    def populate_pairs(self, voice_pool, voices, videos):
        self.table.reset_pairs(len(self.pairs))
        voice_titles = {item['path']: (voice_pool['name']+' / '+Path(item['path']).name) for item in voices}
        background_titles = {path: Path(path).name for path in videos}
        voice_options = voice_choices(self.pool_state)
        from .export_destination import settings_for as routing_settings, folder as export_folder
        future_jobs = list(self.pool_state.get('jobs', [])) + [dict(p['copy'] or {}, path=p['path']) for p in self.pairs]
        try: output_settings = routing_settings({**self.pool_state, 'jobs': future_jobs})
        except ValueError: output_settings = self.pool_state['settings']
        for row, pair in enumerate(self.pairs):
            source = pair["copy"] or {}
            try: directory = str(export_folder(dict(source, path=pair['path']), output_settings))
            except ValueError as error: directory = str(error)
            short_directory = str(Path(*Path(directory).parts[-3:])) if directory else "请选择导出文件夹"
            for column, value in ((0, source.get("label") or source.get("name") or "固定 / 轮换组件"),
                                  (2, source.get("title", "")), (3, directory)):
                item = QtWidgets.QTableWidgetItem(short_directory if column == 3 else value)
                item.setToolTip(value)
                self.table.setItem(row, column, item)
        self.table.options = (background_titles, voice_titles, voice_options)
        self.table.show_visible_pickers()

    def create_pair_picker(self, row, column, background_titles, voice_titles, voice_options):
        pair = self.pairs[row]
        if column == 1:
            combo = LazyFileCombo(background_titles)
            combo.addItem("无底层背景（使用控件合成）", "")
            if pair['path']:
                path = pair['path']
                combo.addItem(Path(path).name, path)
                combo.setItemData(combo.count()-1, path, QtCore.Qt.ItemDataRole.ToolTipRole)
            combo.setCurrentIndex(combo.findData(pair["path"]))
            combo.currentIndexChanged.connect(lambda _index: pair.update(path=combo.currentData()))
            return combo

        voice_combo = LazyFileCombo(voice_titles)
        task_path = (pair['copy'] or {}).get("voice_path", "")
        voice_combo.addItem("沿用任务人声" + ("：" + Path(task_path).name if task_path else ""), None)
        voice_combo.addItem("不使用人声", "")
        for identifier, name in voice_options:
            voice_combo.addItem("池：" + name + " · 轮换", "pool:" + identifier)
            voice_combo.setItemData(voice_combo.count()-1, "按当前行顺序轮换音轨。", QtCore.Qt.ItemDataRole.ToolTipRole)
        selected_voice = pair.get('voice_path', '')
        if selected_voice:
            voice_combo.addItem(voice_titles.get(selected_voice, Path(selected_voice).name), selected_voice)
            voice_combo.setItemData(voice_combo.count()-1, selected_voice, QtCore.Qt.ItemDataRole.ToolTipRole)
        voice_combo.setCurrentIndex(voice_combo.findData(pair["voice_path"]) if "voice_path" in pair else 0)
        voice_combo._accepted_voice = voice_combo.currentData()
        voice_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        voice_combo.setMinimumContentsLength(6)
        voice_combo.currentIndexChanged.connect(lambda _index: self.change_row_voice(pair, voice_combo, row))
        return voice_combo

    def set_pair_voice(self, pair, path, row=0):
        if isinstance(path, str) and path.startswith("pool:"):
            path = pool_voice(self.pool_state, path[5:], row)
        if path is None:
            pair.pop("voice_path", None)
            pair.pop("voice_override", None)
        else:
            pair.update(voice_path=path, voice_override=True)

    def change_row_voice(self, pair, combo, row):
        before = combo._accepted_voice
        try:
            self.set_pair_voice(pair, combo.currentData(), row)
            combo._accepted_voice = combo.currentData()
            combo.setToolTip((pair["voice_path"] or "不使用人声") if "voice_path" in pair else "沿用任务人声")
            self.status.setText(f"第 {row+1} 行人声已更新；共 {len(self.pairs)} 个搭配。")
        except (ValueError, OSError) as error:
            self.status.setText(str(error))
            blocker = QtCore.QSignalBlocker(combo)
            combo.setCurrentIndex(combo.findData(before))
            del blocker

    def apply_row_voices(self, value, rows=None):
        rows = sorted(set(rows if rows is not None else [index.row() for index in self.table.selectedIndexes()]))
        if not rows:
            return
        # Resolve the entire selection first; an empty/missing pool must not
        # partially change a batch and leave an accepted table lying about it.
        paths = [pool_voice(self.pool_state, value[5:], row) if isinstance(value, str) and value.startswith("pool:") else value for row in rows]
        for row, path in zip(rows, paths):
            self.set_pair_voice(self.pairs[row], path, row)
            combo = self.table.editors.get((row, 4))
            if combo is None:
                continue
            blocker = QtCore.QSignalBlocker(combo)
            if path is not None and combo.findData(path) < 0:
                combo.addItem(Path(path).name, path)
            combo.setCurrentIndex(combo.findData(path) if path is not None else 0)
            combo._accepted_voice = combo.currentData()
            combo.setToolTip((path or "不使用人声") if path is not None else "沿用任务人声")
            del blocker
        self.status.setText(f"已更新 {len(rows)} 行的人声；任务目录不变。")

    def voice_menu(self, position):
        row = self.table.rowAt(position.y())
        selected = {index.row() for index in self.table.selectedIndexes()}
        if row >= 0 and row not in selected:
            self.table.selectRow(row)
        menu = QtWidgets.QMenu(self)
        pool_menu = menu.addMenu("从人声池轮换")
        for identifier, name in voice_choices(self.pool_state):
            action = pool_menu.addAction(name)
            action.setData("pool:" + identifier)
        task = menu.addAction("沿用任务人声")
        none = menu.addAction("不使用人声")
        menu.addSeparator()
        all_rows = menu.addAction("选择全部")
        clear = menu.addAction("取消选择")
        chosen = menu.exec(self.table.viewport().mapToGlobal(position))
        try:
            if chosen is all_rows:
                self.table.selectAll()
            elif chosen is clear:
                self.table.clearSelection()
            elif chosen is task:
                self.apply_row_voices(None)
            elif chosen is none:
                self.apply_row_voices("")
            elif chosen is not None and chosen.data():
                self.apply_row_voices(chosen.data())
        except (ValueError, OSError) as error:
            self.status.setText(str(error))
