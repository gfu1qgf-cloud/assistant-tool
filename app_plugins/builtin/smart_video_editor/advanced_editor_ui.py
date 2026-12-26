"""Optional speech and track workstation inside the existing review dialog."""
from pathlib import Path
import weakref

from qt_compat import QtCore, QtGui, QtWidgets, is_qobject_deleted
from PYUI.playback_controls import PlaybackControls
from PYUI.wrapped_hint import WrappedHint
from model.AppDataStorage import data_io
from model.BackgroundTasks import directory_resource
from model.MediaPlayback import FfplayReviewSurface
from .advanced_canvas import TrackCanvas
from .advanced_media import load_track_media, preview_path, render_preview
from .advanced_timeline import EditSession, Item, MEDIA_TYPES, TRACK_TYPES, MIN_ITEM_MS, new_id, spoken_words
from .review_style import style_dialog
from .timeline_widget import format_time


def _button(caption, parent, callback):
    button = QtWidgets.QPushButton(caption, parent)
    button.setAutoDefault(False)
    button.clicked.connect(callback)
    return button


class WordTable(QtCore.QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = ()
        self.shown = ()
        self.names = {}

    def set_rows(self, words, names):
        self.rows, self.names = words, names

    def filter(self, query, suspect_only):
        self.beginResetModel()
        key = query.casefold().strip()
        self.shown = tuple(word for word in self.rows if (word.issue or not suspect_only)
                           and (not key or key in word.text.casefold()
                                or key in self.names.get(word.clip_index, "").casefold()))
        self.endResetModel()

    def rowCount(self, index=QtCore.QModelIndex()):
        return 0 if index.isValid() else len(self.shown)

    def columnCount(self, index=QtCore.QModelIndex()):
        return 0 if index.isValid() else 4

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if orientation == QtCore.Qt.Orientation.Horizontal and role == QtCore.Qt.ItemDataRole.DisplayRole:
            return ("成片位置", "实际识别词", "原视频", "核对")[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        w = self.shown[index.row()]
        name = self.names.get(w.clip_index, "")
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return (format_time(w.at / 1000), w.text, name, "需核对" if w.issue else "")[index.column()]
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return f"{name} · 原片 {w.first/1000:.3f}–{w.last/1000:.3f} 秒\n{w.text}"
        if role == QtCore.Qt.ItemDataRole.ForegroundRole and index.column() == 3 and w.issue:
            return QtGui.QBrush(QtGui.QColor("#B04A12"))
        return None


class ItemDialog(QtWidgets.QDialog):
    def __init__(self, track, item, total, parent):
        super().__init__(parent)
        self.setWindowTitle("片段设置 · " + track.name)
        self.track, self.item, self.values = track, item, None
        form = QtWidgets.QFormLayout(self)
        self.at = self._time(form, "成片开始", item.at, total - MIN_ITEM_MS)
        self.length = self._time(form, "时长", item.length, total, MIN_ITEM_MS)
        self.source_in = None
        if track.kind in {"audio", "video"}:
            self.source_in = self._time(form, "素材入点", item.source_in, item.source_length - MIN_ITEM_MS)
        self.gain = None
        if track.kind == "audio":
            self.gain = QtWidgets.QSpinBox(self)
            self.gain.setRange(0, 200)
            self.gain.setSuffix(" %")
            self.gain.setValue(item.gain)
            form.addRow("混音音量", self.gain)
        self.place, self.text = None, None
        if track.kind in {"video", "image", "text", "subtitle"}:
            self.place = QtWidgets.QComboBox(self)
            for caption, value in (("画面中央", "center"), ("右上角", "corner"), ("底部居中", "bottom")):
                self.place.addItem(caption, value)
            self.place.setCurrentIndex(max(0, self.place.findData(item.placement)))
            form.addRow("显示位置", self.place)
            if not item.source:
                self.text = QtWidgets.QPlainTextEdit(item.text, self)
                self.text.setMaximumHeight(130)
                form.addRow("显示文字", self.text)
        self.status = WrappedHint(parent=self)
        form.addRow(self.status)
        actions = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel, self)
        actions.accepted.connect(self.accept)
        actions.rejected.connect(self.reject)
        form.addRow(actions)

    def _time(self, form, title, ms, upper, low=0):
        box = QtWidgets.QDoubleSpinBox(self)
        box.setDecimals(3)
        box.setRange(low / 1000, max(low, upper) / 1000)
        box.setSuffix(" 秒")
        box.setSingleStep(.1)
        box.setValue(ms / 1000)
        form.addRow(title, box)
        return box

    def accept(self):
        changes = {"at": round(self.at.value() * 1000), "length": round(self.length.value() * 1000)}
        if self.source_in is not None:
            changes["source_in"] = round(self.source_in.value() * 1000)
        if self.gain is not None:
            changes["gain"] = self.gain.value()
        if self.place is not None:
            changes["placement"] = self.place.currentData()
        if self.text is not None:
            changes["text"] = self.text.toPlainText().strip()
        try:
            self.parentWidget().session.edit_item(self.item.uid, **changes)
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.values = changes
        super().accept()


class AdvancedEditorDialog(QtWidgets.QDialog):
    def __init__(self, task, settings, services=None, parent=None):
        super().__init__(parent)
        from .engine import normalize_smart_video_editor_settings
        self.session = EditSession(task)
        if not self.session.duration:
            raise ValueError("当前任务没有可编辑的主轨；请先核对并保留至少一个视频片段。")
        self.settings = normalize_smart_video_editor_settings(settings)
        self.services = services
        self._submit = getattr(services, "submit_background_task", None)
        self.playhead = 0
        self._cut_start = None
        self.selected_track = self.selected_item = ""
        self._closed = False
        self._asset_handle = self._preview_handle = None
        self._preview_path = None
        self._preview_revision = None
        self._preview_pending_revision = None
        self._preview_start = 0
        self._native_range = None
        self._native_stop = 0
        self._shown_clips = None
        self._cues = []
        self.result_task = None
        self.setWindowTitle("口播精剪／多轨  ·  " + str(task.get("label") or task.get("task_id") or "当前任务"))
        self.setWindowFlag(QtCore.Qt.WindowType.WindowMaximizeButtonHint, True)
        self.resize(1270, 830)
        root = QtWidgets.QVBoxLayout(self)
        style_dialog(self, root)
        root.addWidget(WrappedHint("单击词定位，双击试听。Shift 连选同一片段内的词后按 Delete 剪除。"
                                  "空格播放或暂停，Ctrl+Z 撤销。", self))

        stack = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical, self)
        top = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, stack)
        speech = QtWidgets.QWidget(top)
        speech_box = QtWidgets.QVBoxLayout(speech)
        speech_box.setContentsMargins(0, 0, 4, 0)
        find = QtWidgets.QHBoxLayout()
        self.search = QtWidgets.QLineEdit(speech)
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索识别词或原文件名")
        self.issues_only = QtWidgets.QCheckBox("只看需核对", speech)
        find.addWidget(self.search, 1)
        find.addWidget(self.issues_only)
        speech_box.addLayout(find)
        self.words = QtWidgets.QTableView(speech)
        self.word_model = WordTable(self.words)
        self.words.setModel(self.word_model)
        self.words.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.words.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.words.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.words.setWordWrap(False)
        self.words.setAlternatingRowColors(True)
        self.words.verticalHeader().hide()
        self.words.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.words.setColumnWidth(0, 91); self.words.setColumnWidth(1, 150); self.words.setColumnWidth(3, 78)
        speech_box.addWidget(self.words, 1)
        self.search.textChanged.connect(self._filter_words)
        self.issues_only.toggled.connect(self._filter_words)
        self.words.selectionModel().selectionChanged.connect(self._word_selection)
        self.words.doubleClicked.connect(self._listen_words)
        self.word_hint = WrappedHint(parent=speech)
        speech_box.addWidget(self.word_hint)
        speech_buttons = QtWidgets.QHBoxLayout()
        self.cut_button = _button("剪除所选词 · 音画联动", speech, self._cut_words)
        self.listen_button = _button("试听所选口播", speech, self._listen_words)
        speech_buttons.addWidget(self.cut_button)
        speech_buttons.addWidget(self.listen_button)
        speech_buttons.addStretch()
        speech_box.addLayout(speech_buttons)

        viewer = QtWidgets.QWidget(top)
        viewer_box = QtWidgets.QVBoxLayout(viewer)
        viewer_box.setContentsMargins(4, 0, 0, 0)
        self.player = FfplayReviewSurface(parent=viewer, preload_enabled=False)
        self.player.setMinimumHeight(130)
        self.player.errorOccurred.connect(self._status)
        viewer_box.addWidget(self.player, 1)
        self.transport = PlaybackControls(viewer)
        self.transport.playRequested.connect(self._play_from_cursor)
        self.transport.pauseRequested.connect(self.player.pause)
        self.transport.seekRequested.connect(self._seek)
        self.transport.volumeChanged.connect(self._set_monitor_audio)
        self.transport.mutedChanged.connect(self._set_monitor_audio)
        self.player.positionChanged.connect(self._sync_playhead)
        self.player.playingChanged.connect(self.transport.set_playing)
        self.player.rangeFinished.connect(self._preview_range_finished)
        viewer_box.addWidget(self.transport)
        preview_buttons = QtWidgets.QHBoxLayout()
        self.preview_button = _button("合成预览 8 秒", viewer, self._preview_at_cursor)
        self.preview_button.setToolTip("生成包含附加画面、字幕和混音的预览。日常口播试听可直接使用播放条。")
        self.cancel_preview = _button("取消合成", viewer, self._cancel_current_preview)
        self.cancel_preview.setEnabled(False)
        preview_buttons.addWidget(self.preview_button)
        preview_buttons.addWidget(self.cancel_preview)
        preview_buttons.addStretch()
        viewer_box.addLayout(preview_buttons)
        top.addWidget(speech); top.addWidget(viewer)
        top.setSizes([680, 550])

        timeline_panel = QtWidgets.QWidget(stack)
        timeline_box = QtWidgets.QVBoxLayout(timeline_panel)
        timeline_box.setContentsMargins(0, 0, 0, 0)
        controls = QtWidgets.QHBoxLayout()
        self.add_button = self._drop_button("＋ 添加素材", timeline_panel)
        self.track_button = self._drop_button("＋ 新建轨道", timeline_panel)
        cut_menu = self._drop_button("主轨剪除 ▾", timeline_panel)
        cut_menu.menu().addAction("记删除起点（Alt+I）", self._mark_cut_start)
        cut_menu.menu().addAction("剪到播放头（Alt+O）", self._cut_to_cursor)
        for kind, label in TRACK_TYPES.items():
            self.add_button.menu().addAction("导入 SRT" if kind == "subtitle" else label,
                lambda _check=False, choice=kind: self._add_item(choice))
            self.track_button.menu().addAction(label, lambda _check=False, choice=kind: self._add_track(choice))
        self.track_menu_button = _button("轨道操作 ▾", timeline_panel, self._track_menu)
        self.edit_button = _button("属性", timeline_panel, self._edit_selected)
        self.split_button = _button("分割", timeline_panel, self._split_selected)
        self.remove_button = _button("删除片段", timeline_panel, self._remove_selected)
        self.undo_button = _button("撤销", timeline_panel, self._undo)
        self.redo_button = _button("重做", timeline_panel, self._redo)
        for button in (cut_menu, self.add_button, self.track_button, self.track_menu_button, self.edit_button,
                       self.split_button, self.remove_button, self.undo_button, self.redo_button):
            controls.addWidget(button)
        controls.addStretch()
        self.clock = QtWidgets.QLabel(timeline_panel)
        controls.addWidget(self.clock)
        self.scale = QtWidgets.QComboBox(timeline_panel)
        for label, value in (("适应宽度", 0), ("80 px／秒", 80), ("160 px／秒", 160), ("320 px／秒", 320)):
            self.scale.addItem(label, value)
        controls.addWidget(self.scale)
        timeline_box.addLayout(controls)
        self.scroll = QtWidgets.QScrollArea(timeline_panel)
        self.scroll.setWidgetResizable(False)
        self.canvas = TrackCanvas(self.scroll)
        self.scroll.setWidget(self.canvas)
        self.canvas.selection.connect(self._canvas_selection)
        self.canvas.seek.connect(self._seek)
        self.canvas.moved.connect(self._move_item)
        self.canvas.edit.connect(self._edit_item)
        self.canvas.filesDropped.connect(self._drop)
        self.scale.currentIndexChanged.connect(self._resize_timeline)
        self.scroll.viewport().installEventFilter(self)
        timeline_box.addWidget(self.scroll, 1)

        stack.addWidget(top)
        stack.addWidget(timeline_panel)
        stack.setSizes([410, 300])
        root.addWidget(stack, 1)
        self.message = WrappedHint(parent=self)
        root.addWidget(self.message)
        actions = QtWidgets.QHBoxLayout()
        actions.addStretch()
        self.apply_button = _button("应用到当前任务", self, self.accept)
        self.apply_button.setObjectName("editorPrimary")
        actions.addWidget(_button("取消", self, self.reject))
        actions.addWidget(self.apply_button)
        root.addLayout(actions)
        for key, widget, slot in (("Ctrl+Z", self, self._undo), ("Ctrl+Shift+Z", self, self._redo),
                                  ("Delete", self.words, self._cut_words), ("Delete", self.canvas, self._remove_selected),
                                  ("Space", self.words, self._toggle_playback), ("Space", self.canvas, self._toggle_playback)):
            short = QtGui.QShortcut(QtGui.QKeySequence(key), widget)
            short.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
            if key == "Space":
                short.setAutoRepeat(False)
            short.activated.connect(slot)
        for key, slot in (("Alt+I", self._mark_cut_start), ("Alt+O", self._cut_to_cursor)):
            short = QtGui.QShortcut(QtGui.QKeySequence(key), self)
            short.activated.connect(slot)
        self._redraw()
        if self.session.rebased:
            reminder = f" 有 {self.session.rebase_lost} 个片段已没有可用锚点，应用前会再次确认。" if self.session.rebase_lost else ""
            self._status("主轨已在其他界面修改。附加轨按仍保留的源区间重排，请核对后应用。" + reminder)
        else:
            self._status("附加轨用于合并视频；未添加轨道也可做口播精剪并继续送达芬奇。")

    @staticmethod
    def _drop_button(text, parent):
        button = QtWidgets.QToolButton(parent)
        button.setText(text)
        button.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setMenu(QtWidgets.QMenu(button))
        return button

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QtCore.QEvent.Type.Resize:
            self._resize_timeline()
        return super().eventFilter(watched, event)

    def _status(self, text):
        self.message.setText(str(text))

    def _redraw(self):
        from .engine import build_srt_cues
        sources_changed = self.session.clips is not self._shown_clips
        if sources_changed:
            self._shown_clips = self.session.clips
            task = self.session.snapshot()
            self._cues = build_srt_cues(task, self.settings, retained_only=True)
            words = spoken_words(task, self.session.spans)
            names = {index: str(clip.get("file_name") or "") for index, clip in enumerate(self.session.clips)}
            self.word_model.set_rows(words, names)
            self._filter_words()
        self.canvas.set_content(self.session.spans, self._cues, self.session.tracks, self.session.duration)
        self._resize_timeline()
        self.transport.set_media(self.session.duration, self.playhead)
        if self._preview_revision is not None and self.session.revision != self._preview_revision:
            self._discard_preview()
        if self._preview_handle is not None and self._preview_pending_revision != self.session.revision:
            self._cancel_current_preview()
        if sources_changed and self._native_range is not None:
            self._open_native_preview(self.playhead)
        else:
            self._set_playhead(self.playhead)
        self._update_buttons()

    def _resize_timeline(self, *_args):
        width = self.scroll.viewport().width()
        fitted = max(5, width - 165) * 1000 / max(1, self.session.duration)
        self.canvas.set_scale(self.scale.currentData() or fitted, width)

    def _set_playhead(self, ms):
        self.playhead = max(0, min(self.session.duration, ms))
        self.canvas.set_playhead(self.playhead)
        self.transport.set_position(self.playhead)
        self.clock.setText(format_time(self.playhead / 1000) + " / " + format_time(self.session.duration / 1000))

    def _seek(self, ms, *, autoplay=None):
        if autoplay is None:
            autoplay = self.player.is_playing()
        self._open_native_preview(ms, autoplay=autoplay)

    def _set_monitor_audio(self, _value=None):
        self.player.set_monitor_audio(self.transport.volume_percent, self.transport.muted)

    def _open_native_preview(self, position, *, stop=None, autoplay=False):
        if self._closed:
            return
        if self._preview_pending_revision is not None:
            self._cancel_current_preview()
        self._discard_preview()
        total = self.session.duration
        position = max(0, min(total - 1, position))
        stop = total if stop is None else max(position + 1, min(total, stop))
        span = next(span for span in self.session.spans if span.end > position)
        end = min(stop, span.end)
        self._native_stop = stop
        self._native_range = (position, end)
        start_source = (span.first + position - span.at) / 1000
        end_source = (span.first + end - span.at) / 1000
        self._set_playhead(position)
        self.player.prepare(span.source, start_source, end_source)
        if autoplay:
            self.player.play()

    def _sync_playhead(self, seconds):
        if self._closed:
            return
        if self._preview_path is not None:
            self._set_playhead(self._preview_start + round(seconds * 1000))
        elif self._native_range is not None:
            start, end = self._native_range
            self._set_playhead(min(end, start + round(seconds * 1000)))

    def _preview_range_finished(self):
        if self._closed:
            return
        if self._native_range is not None:
            _start, end = self._native_range
            if end < self._native_stop:
                self._open_native_preview(end, stop=self._native_stop, autoplay=True)
                return
            self._set_playhead(end)
        self.transport.set_playing(False)

    def _play_from_cursor(self):
        if self._preview_path is not None:
            self.player.play()
            return
        position = self.playhead if self.playhead < self.session.duration else 0
        stop = self._native_stop if self._native_range is not None and position < self._native_stop else None
        self._open_native_preview(position, stop=stop, autoplay=True)

    def _toggle_playback(self):
        if self.player.is_playing():
            self.player.pause()
        else:
            self._play_from_cursor()

    def _filter_words(self, *_args):
        self.word_model.filter(self.search.text(), self.issues_only.isChecked())
        missing = len(self.session.task.get("missing_blocks", ()))
        normal = f"可定位 {len(self.word_model.shown)} 词。" if self.word_model.rows else "没有可安全定位的词级时间；不能从句子字幕猜测剪点。"
        self.word_hint.setText(normal + (f" 另有 {missing} 处缺读，请在原核对界面补查。" if missing else ""))
        self._update_buttons()

    def _selected_words(self):
        return tuple(self.word_model.shown[i.row()] for i in self.words.selectionModel().selectedRows()
                     if i.row() < len(self.word_model.shown))

    def _word_selection(self, *_args):
        if words := self._selected_words():
            self._seek(min(word.at for word in words), autoplay=False)
            self.scroll.ensureVisible(round(self.canvas.pixel_at(self.playhead)), self.canvas.RULER, 70, 5)
        self._update_buttons()

    def _update_buttons(self):
        # Selection signals can arrive during model reset or canvas setup.
        if not hasattr(self, "canvas"):
            return
        words = self._selected_words()
        known_track = any(track.uid == self.selected_track for track in self.session.tracks)
        if not known_track:
            self.selected_track = ""
        if self.selected_item and self.selected_item not in self.canvas._by_key:
            self.selected_item = ""
        self.canvas.selected = self.selected_item
        self.canvas.update()
        self.cut_button.setEnabled(bool(words))
        self.listen_button.setEnabled(bool(words))
        self.preview_button.setEnabled(callable(self._submit) and self._preview_handle is None)
        self.cancel_preview.setEnabled(self._preview_handle is not None)
        self.track_menu_button.setEnabled(known_track)
        for button in (self.edit_button, self.split_button, self.remove_button):
            button.setEnabled(bool(self.selected_item))
        self.undo_button.setEnabled(bool(self.session.undo_stack))
        self.redo_button.setEnabled(bool(self.session.redo_stack))
        self.apply_button.setEnabled(self._asset_handle is None)

    def _apply_operation(self, command, message):
        try:
            result = command()
        except (OSError, TypeError, ValueError) as error:
            self._status(error)
            return
        self._redraw()
        self._status(message)
        return result

    def _cut_words(self):
        before = self.session.duration
        start = self._apply_operation(lambda: self.session.cut_words(self._selected_words()),
            "已剪除所选词；音画和附加轨已合拢，Ctrl+Z 可撤销。")
        if start is not None:
            self._cut_start = None
            changed = before - self.session.duration
            if self.playhead != start or self._native_range is None:
                self._seek(start, autoplay=False)
            self._status(f"已剪除 {changed / 1000:.3f} 秒；画面、音频、字幕和叠加轨已重排。Ctrl+Z 可撤销。")

    def _mark_cut_start(self):
        self._cut_start = self.playhead
        self._status(f"已记删除起点 {format_time(self.playhead/1000)}。移动播放头后按 Alt+O 剪除。")

    def _cut_to_cursor(self):
        if self._cut_start is None:
            self._status("请先用 Alt+I 记删除起点。")
            return
        at = self._apply_operation(lambda: self.session.cut_interval(self._cut_start, self.playhead),
                                  "已剪除主轨范围，并同步合拢附加轨。")
        if at is not None:
            self._cut_start = None
            self._seek(at, autoplay=False)

    def _undo(self):
        self._cut_start = None
        self._apply_operation(self.session.undo, "已撤销上一次高级编辑。")

    def _redo(self):
        self._cut_start = None
        self._apply_operation(self.session.redo, "已重做高级编辑。")

    def _canvas_selection(self, track, uid):
        self.selected_track, self.selected_item = track, uid
        self._update_buttons()

    def _move_item(self, uid, key, at):
        self._apply_operation(lambda: self.session.edit_item(uid, target=key, at=at), "已移动附加片段。")
        self._canvas_selection(key, uid)

    def _edit_item(self, uid):
        track, item = self.session.item(uid)
        dialog = ItemDialog(track, item, self.session.duration, self)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self._redraw()
            self._status("片段参数已更新。")
        dialog.deleteLater()

    def _edit_selected(self):
        if self.selected_item:
            self._edit_item(self.selected_item)

    def _split_selected(self):
        if self.selected_item:
            self._apply_operation(lambda: self.session.split_item(self.selected_item, self.playhead), "已在播放头分割附加片段。")

    def _remove_selected(self):
        if self.selected_item:
            self._apply_operation(lambda: self.session.remove_item(self.selected_item), "已移除片段引用，未删除素材文件。")

    def _add_track(self, kind):
        key = self._apply_operation(lambda: self.session.add_track(kind), "轨道已新建，可添加或拖入素材。")
        if key is not None:
            self._canvas_selection(key, "")

    def _track_menu(self):
        try:
            track = self.session.track(self.selected_track)
        except ValueError:
            return
        menu = QtWidgets.QMenu(self)
        menu.addAction("关闭轨道" if track.enabled else "启用轨道",
                       lambda: self._apply_operation(lambda: self.session.change_track(track.uid, enabled=not track.enabled),
                                                     "轨道可见／混音状态已修改。"))
        for title, step in (("上移", -1), ("下移", 1)):
            menu.addAction(title, lambda _checked=False, offset=step: self._apply_operation(
                lambda: self.session.move_track(track.uid, offset), "轨道顺序已调整。"))
        menu.addAction("重命名", lambda: self._rename_track(track))
        menu.addAction("删除轨道", lambda: self._apply_operation(
            lambda: self.session.remove_track(track.uid), "已删除轨道和其中的片段引用，可撤销。"))
        menu.exec(self.track_menu_button.mapToGlobal(self.track_menu_button.rect().bottomLeft()))
        menu.deleteLater()

    def _rename_track(self, track):
        name, ok = QtWidgets.QInputDialog.getText(self, "重命名轨道", "名称", text=track.name)
        if ok and name.strip():
            self._apply_operation(lambda: self.session.change_track(track.uid, name=name.strip()[:60]), "轨道已重命名。")

    def _target_kind(self, choice, target):
        return next((track.uid for track in self.session.tracks if track.uid == target and track.kind == choice), None)

    def _add_item(self, kind):
        target = self._target_kind(kind, self.selected_track)
        if kind == "text":
            text, ok = QtWidgets.QInputDialog.getMultiLineText(self, "添加文字", "显示内容")
            if ok and text.strip():
                item = Item(new_id(), self.playhead, min(3000, self.session.duration-self.playhead), text=text)
                key = self._apply_operation(lambda: self.session.add_track(kind, (item,), target), "已添加文字片段。")
                if key:
                    self._canvas_selection(key, item.uid)
            return
        exts = {".srt"} if kind == "subtitle" else MEDIA_TYPES[kind]
        pattern = " ".join("*" + ext for ext in sorted(exts))
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(self, "选择附加素材", str(self.session.task.get("task_dir") or ""),
                                                        f"可用素材 ({pattern})")
        if files:
            self._read_assets(kind, files, target, self.playhead)

    def _drop(self, files, key, at):
        kinds = {("subtitle" if Path(path).suffix.lower() == ".srt" else
                  next((kind for kind, exts in MEDIA_TYPES.items() if Path(path).suffix.lower() in exts), ""))
                 for path in files}
        if len(kinds) != 1 or "" in kinds:
            self._status("一次请拖入一种可用类型的素材（音频、视频、图片，或 SRT）。")
            return
        kind = next(iter(kinds))
        self._read_assets(kind, files, self._target_kind(kind, key), at)

    def _read_assets(self, kind, files, key, at):
        if not callable(self._submit):
            self._status("当前窗口没有后台任务服务；请从主程序的智能剪辑入口打开。")
            return
        if self._asset_handle is not None:
            self._status("上一批素材还在读取；不会重复提交。")
            return
        if at > self.session.duration - MIN_ITEM_MS:
            self._status("请先把播放头移到主轨结束之前。")
            return
        revision = self.session.revision
        try:
            handle = self._submit(title="智能剪辑 · 读取附加素材", runner=load_track_media,
                payload={"kind": kind, "paths": list(files), "start": at, "duration": self.session.duration,
                         "ffmpeg_path": self.settings["ffmpeg_path"]}, kind="media", retryable=False)
        except (RuntimeError, ValueError, OSError) as error:
            self._status(error)
            return
        self._asset_handle = handle
        owner = weakref.ref(self)
        def receive(result):
            view = owner()
            if view is not None and not is_qobject_deleted(view):
                view._added_assets(kind, key, revision, result)
        handle.completed.connect(receive)
        handle.failed.connect(self._status)
        handle.finished.connect(self._asset_finished)
        self._status("正在后台识别素材时长；可以继续核对口播。")
        self._update_buttons()

    def _added_assets(self, kind, key, revision, result):
        if self._closed:
            return
        if revision != self.session.revision:
            self._status("读取期间剪辑有变化；未在过时位置插入，请重新拖入。")
            return
        items = tuple(Item(**item) for item in result["items"])
        destination = self._apply_operation(lambda: self.session.add_track(kind, items, key),
                                            f"已加入 {len(items)} 个附加片段。")
        if destination:
            self._canvas_selection(destination, items[0].uid)

    def _asset_finished(self):
        self._asset_handle = None
        if not self._closed:
            self._update_buttons()

    def _listen_words(self, *_args):
        words = self._selected_words()
        if words:
            first = min(word.at for word in words)
            last = max(word.at + word.last - word.first for word in words)
            self._open_native_preview(max(first - 350, 0), stop=min(first + 8000, last + 350), autoplay=True)

    def _preview_at_cursor(self):
        self._preview(min(self.playhead, max(0, self.session.duration - 120)),
                      self.playhead + 8000)

    def _preview(self, start, stop):
        from .background import render_inputs
        if not callable(self._submit) or self._preview_handle is not None:
            return
        self.player.pause()
        self._discard_preview()
        task = self.session.snapshot()
        token, revision = new_id(), self.session.revision
        try:
            destination = preview_path(task, token)
            join_settings = dict(self.settings, export_mode="video_only")
            handle = self._submit(title="智能剪辑 · 多轨短预览", runner=render_preview,
                payload={"task": task, "settings": join_settings, "token": token,
                         "start": start, "stop": min(stop, self.session.duration, start + 8000),
                         "versions": render_inputs({"tasks": [task]}, join_settings)},
                kind="media", resources=(directory_resource(destination.parent),), retryable=False)
        except (RuntimeError, ValueError, OSError) as error:
            self._status(error)
            return
        self._preview_handle = handle
        self._preview_pending_revision = revision
        owner = weakref.ref(self)

        def complete(result):
            view = owner()
            if (view is None or is_qobject_deleted(view) or view._closed
                    or view.session.revision != revision or view._preview_pending_revision != revision):
                data_io.rmtree(destination.parent, ignore_errors=True)
                return
            if Path(result["preview"]) != destination:
                view._status("预览结果位置不符，未打开。")
                data_io.rmtree(destination.parent, ignore_errors=True)
                return
            view._preview_path, view._preview_revision = destination, revision
            view._preview_start = int(result["timeline_start_ms"])
            view._native_range = None
            view.player.prepare(str(destination), 0.0, float(result["duration"]), 0.0)
            view.player.play()
            view._status("正在播放合成预览。点时间线可回到口播原素材。")

        handle.completed.connect(complete)
        handle.progressChanged.connect(self._preview_progress)
        handle.failed.connect(self._status)
        handle.finished.connect(self._preview_finished)
        self._status("正在后台生成当前剪辑的短预览。")
        self._update_buttons()

    def _preview_progress(self, message, _percent):
        if not self._closed and self._preview_pending_revision is not None:
            self._status(message)

    def _preview_finished(self):
        self._preview_handle = self._preview_pending_revision = None
        if not self._closed:
            self._update_buttons()

    def _cancel_current_preview(self):
        self._preview_pending_revision = None
        if self._preview_handle is not None:
            self._preview_handle.requestInterruption()
            if not self._closed:
                self._status("已请求停止预览。")
                self.cancel_preview.setEnabled(False)

    def _discard_preview(self):
        path = self._preview_path
        self._preview_revision = self._preview_path = None
        if path is not None:
            self.player.reset_source()
            data_io.rmtree(path.parent, ignore_errors=True)
            self.transport.set_playing(False)

    def accept(self):
        if self._asset_handle is not None:
            self._status("正在读取素材；可以等待后应用，也可以取消关闭这个草稿。")
            return
        if self.session.rebase_lost and QtWidgets.QMessageBox.question(
                self, "确认应用重排",
                f"主轨在本窗口之外改动后，{self.session.rebase_lost} 个附加片段没有可用的源区间。"
                "继续应用会移除这些引用，素材文件不受影响。是否继续？",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self.result_task = self.session.snapshot()
        super().accept()

    def done(self, code):
        if not self._closed:
            self._closed = True
            self._cancel_current_preview()
            if self._asset_handle is not None:
                self._asset_handle.requestInterruption()
            self._discard_preview()
            self.player.release()
        super().done(code)
