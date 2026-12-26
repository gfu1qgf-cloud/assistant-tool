"""GUI-owned local video search; heavyweight indexing uses host jobs."""
import logging
import os
from pathlib import Path
import time
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.BackgroundTasks import directory_resource
from model.MediaPlayback import QtMediaReviewSurface
from model.QtThreadLifecycle import connect_thread_finished
from model.image_retrieval.encoder import ChineseImageEncoder, MODEL_SPECS, combine_search_vectors
from PYUI.playback_controls import PlaybackControls
from model.AppDataStorage import application_storage
from model.video_retrieval.index import Canceled, DELETED_VIDEOS_FOLDER, VideoSearchIndex
from .settings import VideoSettingsPage, normalize_video_settings
from .video_jobs import run_video_delete_job, run_video_index_job

log = logging.getLogger(__name__)


def time_label(seconds):
    seconds = max(0, int(seconds))
    return f'{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}'


def fitted_icon(path):
    source = QtGui.QPixmap(str(path))
    canvas = QtGui.QPixmap(240, 160); canvas.fill(QtCore.Qt.GlobalColor.transparent)
    if not source.isNull():
        source = source.scaled(240, 160, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                               QtCore.Qt.TransformationMode.SmoothTransformation)
        painter = QtGui.QPainter(canvas)
        painter.drawPixmap((240 - source.width()) // 2, (160 - source.height()) // 2, source)
        painter.end()
    return QtGui.QIcon(canvas)


class Results(QtWidgets.QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewMode(QtWidgets.QListView.ViewMode.IconMode)
        self.setResizeMode(QtWidgets.QListView.ResizeMode.Adjust)
        self.setIconSize(QtCore.QSize(240, 160)); self.setGridSize(QtCore.QSize(266, 219))
        self.setSpacing(8); self.setWordWrap(True)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True); self.setAcceptDrops(False)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.DragOnly)
        self.setDefaultDropAction(QtCore.Qt.DropAction.CopyAction)

    def mimeData(self, items):
        mime = QtCore.QMimeData()
        paths = [item.data(QtCore.Qt.ItemDataRole.UserRole)['path'] for item in items]
        mime.setUrls([QtCore.QUrl.fromLocalFile(path) for path in dict.fromkeys(paths) if Path(path).is_file()])
        return mime

    def startDrag(self, _actions):
        mime = self.mimeData(self.selectedItems())
        if mime.hasUrls():
            drag = QtGui.QDrag(self); drag.setMimeData(mime)
            drag.exec(QtCore.Qt.DropAction.CopyAction, QtCore.Qt.DropAction.CopyAction)


class ReferenceEdit(QtWidgets.QLineEdit):
    def dragEnterEvent(self, event):
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dropEvent(self, event):
        for url in event.mimeData().urls():
            if url.isLocalFile() and Path(url.toLocalFile()).is_file():
                self.setText(url.toLocalFile()); event.acceptProposedAction(); return
        super().dropEvent(event)


class QueryWorker(QtCore.QThread):
    completed = QtCore.pyqtSignal(object)
    failed = QtCore.pyqtSignal(str)
    progress = QtCore.pyqtSignal(str)

    def __init__(self, task, parent):
        super().__init__(parent); self.task = task

    def run(self):
        try:
            result = self.task()
            if not self.isInterruptionRequested():
                self.completed.emit(result)
        except Exception as error:
            if isinstance(error, Canceled) or self.isInterruptionRequested():
                return
            log.exception('智能搜视频查询失败')
            self.failed.emit(f'{type(error).__name__}: {error}')


class VideoSearchPanel(QtWidgets.QWidget):
    settingsChanged = QtCore.pyqtSignal(object)

    def __init__(self, settings, context, parent=None, index=None, encoder=None, store=None):
        super().__init__(parent)
        self.context = context; self.settings = normalize_video_settings(settings)
        self.encoder = encoder or ChineseImageEncoder(self.settings['model'])
        self.index = index or VideoSearchIndex(model_key=self.settings['model'])
        # Accept the old constructor argument without creating or reading an
        # inventory store. Only manually configured video roots are scanned.
        self.worker = None; self._shutting_down = False; self._pending_settings = None
        self._delete_reported = False
        self._rows = []; self._shown = 0; self._errors = []
        self._ranking, self._rank_offset = None, 0
        self._preview_path = None
        self._preview_duration = 0
        self._preview_at_end = False
        layout = QtWidgets.QVBoxLayout(self)
        note = WrappedHint('中文描述或参考图片搜索视频画面，命中帧可直接预览。首次建立索引后，搜索不重新扫描视频。原文件只读。')
        note.setWordWrap(True); layout.addWidget(note)
        row = QtWidgets.QHBoxLayout(); self.model = QtWidgets.QComboBox()
        for key, spec in MODEL_SPECS.items(): self.model.addItem(spec['label'], key)
        self.model.setCurrentIndex(self.model.findData(self.settings['model']))
        self.model.currentIndexChanged.connect(self._model_changed); row.addWidget(self.model)
        self.count_label = QtWidgets.QLabel(); row.addWidget(self.count_label, 1)
        self.settings_button = QtWidgets.QPushButton('视频库 / 索引设置…')
        self.settings_button.clicked.connect(self.edit_settings); row.addWidget(self.settings_button)
        self.index_button = QtWidgets.QPushButton('建立 / 更新索引')
        self.index_button.clicked.connect(self.update_index); row.addWidget(self.index_button)
        self.cancel_button = QtWidgets.QPushButton('停止'); self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_work); row.addWidget(self.cancel_button); layout.addLayout(row)
        row = QtWidgets.QHBoxLayout(); self.query = QtWidgets.QLineEdit()
        self.query.setPlaceholderText('例如：洪水、祈祷的人、海上的小船…')
        self.query.returnPressed.connect(self.search); row.addWidget(self.query, 1)
        self.search_button = QtWidgets.QPushButton('搜索视频'); self.search_button.clicked.connect(self.search)
        row.addWidget(self.search_button); layout.addLayout(row)
        row = QtWidgets.QHBoxLayout(); row.addWidget(QtWidgets.QLabel('参考图片'))
        self.reference = ReferenceEdit(); self.reference.setAcceptDrops(True)
        self.reference.setPlaceholderText('可选：拖入图片；有文字时综合排序，清空则只按文字搜索')
        row.addWidget(self.reference, 1)
        choose = QtWidgets.QPushButton('选择…'); choose.clicked.connect(self.choose_reference)
        clear = QtWidgets.QPushButton('清空'); clear.clicked.connect(self.reference.clear)
        row.addWidget(choose); row.addWidget(clear); layout.addLayout(row)
        self.progress = QtWidgets.QProgressBar(); self.progress.hide(); layout.addWidget(self.progress)
        self.splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self.results = Results(); self.results.itemDoubleClicked.connect(lambda _item: self.preview_selected())
        self.results.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.results.customContextMenuRequested.connect(self.context_menu); self.splitter.addWidget(self.results)
        self.delete_shortcut = QtGui.QShortcut(QtGui.QKeySequence('Delete'), self.results)
        self.delete_shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetShortcut)
        self.delete_shortcut.activated.connect(self.delete_selected)
        preview = QtWidgets.QWidget(); preview_layout = QtWidgets.QVBoxLayout(preview)
        self.player = QtMediaReviewSurface(parent=preview, preload_enabled=False)
        preview_layout.addWidget(self.player, 1)
        self.player.backend.placeholder.setText('双击结果，从命中位置预览视频')
        self.playback_controls = PlaybackControls(preview)
        self.playback_controls.playRequested.connect(self._play_preview)
        self.playback_controls.pauseRequested.connect(self.player.pause)
        self.playback_controls.seekRequested.connect(self.seek_preview)
        self.playback_controls.volumeChanged.connect(self._apply_preview_audio)
        self.playback_controls.mutedChanged.connect(self._apply_preview_audio)
        self.player.positionChanged.connect(self._position_changed)
        self.player.playingChanged.connect(self.playback_controls.set_playing)
        preview_layout.addWidget(self.playback_controls)
        self.status = WrappedHint('请先设置视频库，再建立索引。可多选拖入达芬奇，不移动原视频。')
        self.player.errorOccurred.connect(lambda message: self.status.setText('预览：' + message))
        self.splitter.addWidget(preview)
        self.splitter.setSizes([740, 340]); layout.addWidget(self.splitter, 1)
        row = QtWidgets.QHBoxLayout()
        self.more = QtWidgets.QPushButton('加载更多'); self.more.clicked.connect(self.load_more); self.more.hide(); row.addWidget(self.more)
        self.details_button = QtWidgets.QPushButton('查看失败详情'); self.details_button.clicked.connect(self.show_errors)
        self.details_button.hide(); row.addWidget(self.details_button); row.addStretch()
        self.delete_button = QtWidgets.QPushButton('删除选中视频…')
        self.delete_button.clicked.connect(self.delete_selected)
        self.results.itemSelectionChanged.connect(self._update_delete_button)
        self._update_delete_button()
        row.addWidget(self.delete_button)
        self.deleted_folder_button = QtWidgets.QPushButton('打开已删除文件夹')
        self.deleted_folder_button.clicked.connect(self.open_deleted_folder)
        row.addWidget(self.deleted_folder_button)
        layout.addLayout(row)
        self.status.setWordWrap(True); layout.addWidget(self.status); self.refresh_count()

    def refresh_count(self):
        videos, frames = self.index.count()
        self.count_label.setText(f'{videos:,} 个视频 · {frames:,} 个代表帧')

    def update_settings(self, settings):
        settings = normalize_video_settings(settings)
        if self.is_busy(): self._pending_settings = settings; return
        roots_changed = settings['library_roots'] != self.settings['library_roots']
        model_changed = settings['model'] != self.settings['model']
        if model_changed:
            self.encoder.release(); self.index.release()
            self.encoder = ChineseImageEncoder(settings['model']); self.index = VideoSearchIndex(model_key=settings['model'])
        self.settings = settings; blocker = QtCore.QSignalBlocker(self.model)
        self.model.setCurrentIndex(self.model.findData(settings['model'])); del blocker
        if model_changed or roots_changed:
            self.show_results([])
        self.refresh_count()

    def _model_changed(self):
        self.update_settings({**self.settings, 'model': self.model.currentData()}); self.settingsChanged.emit(self.settings)

    def edit_settings(self):
        if self.is_busy(): return
        dialog = QtWidgets.QDialog(self); dialog.setWindowTitle('视频库与索引设置'); dialog.resize(610, 680)
        layout = QtWidgets.QVBoxLayout(dialog); page = VideoSettingsPage(dialog)
        page.load_config({'smart_video_search': self.settings}); layout.addWidget(page.widget)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept); buttons.rejected.connect(dialog.reject); layout.addWidget(buttons)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.update_settings(page.values()); self.settingsChanged.emit(self.settings)

    def choose_reference(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '选择参考图片', '', '图片 (*.jpg *.jpeg *.png *.webp *.bmp *.tif *.tiff *.jfif)')
        if path: self.reference.setText(path)

    def _confirm_model(self):
        if self.encoder.model_is_cached(): return True
        spec = MODEL_SPECS[self.settings['model']]
        return QtWidgets.QMessageBox.question(self, '首次下载视觉模型',
            f"需要下载 {spec['label']}（{spec['download']}）。与搜图共用缓存，不会上传素材。继续吗？") == QtWidgets.QMessageBox.StandardButton.Yes

    def _roots(self):
        return list(self.settings['library_roots'])

    def update_index(self):
        if self.is_busy() or self._shutting_down: return
        try:
            roots = self._roots()
            if not roots:
                self.status.setText('尚未添加视频目录。请点击“视频库 / 索引设置…”添加要扫描的文件夹。')
                return
            if not self._confirm_model(): return
            payload = {'roots': roots, 'settings': dict(self.settings), 'index_root': str(self.index.root)}
            self.worker = self.context.submit_background_task(title='智能搜索 · 更新视频索引', runner=run_video_index_job,
                payload=payload, kind='model', execution='parallel',
                resources=('model:chinese-clip-video-index', directory_resource(self.index.root)), dedup_key='video-index:' + str(self.index.path))
            self.worker.progressChanged.connect(self._progress); self.worker.completed.connect(self._indexed)
            self.worker.failed.connect(self.failed); self.worker.finished.connect(self._finished)
            self.worker.set_result_handler(lambda: self._show_index_result())
            self.set_busy(True); self.status.setText('已提交到主程序后台任务；关闭窗口仍继续。')
        except Exception as error:
            log.exception('视频索引提交失败'); self.failed(str(error))

    def _progress(self, message, percent):
        self.status.setText(message); self.progress.setRange(0, 0 if percent is None else 100)
        if percent is not None: self.progress.setValue(percent)

    def _indexed(self, result):
        self.index.release(); self.refresh_count(); self.show_results([])
        self._errors = result.get('errors', [])
        self.details_button.setVisible(bool(self._errors))
        self.status.setText(f"更新 {result['updated']}，未变 {result['unchanged']}，移除失效 {result['removed']}，失败 {len(self._errors)}。")

    def _show_index_result(self):
        window = self.window()
        window.showNormal(); window.raise_(); window.activateWindow()
        if hasattr(window, 'ensure_tab'):
            window.ensure_tab(2)
        return True

    def search(self):
        if self.is_busy() or self._shutting_down: return
        query, reference = self.query.text().strip(), self.reference.text().strip()
        roots = self._roots()
        if not roots:
            self.status.setText('请在“视频库 / 索引设置…”中添加要搜索的文件夹。')
            return
        try:
            if not query and not reference: raise ValueError('请输入描述，或拖入参考图片。')
            if not self.index.count()[0]:
                raise ValueError('当前模型尚无视频索引，请先建立 / 更新索引。')
            if not getattr(self.encoder, 'is_loaded', False) and not self._confirm_model():
                return
            encoder, index = self.encoder, self.index
            limit = self.settings['result_limit']
            def task():
                started = time.monotonic()
                thread = QtCore.QThread.currentThread()
                progress, canceled = thread.progress.emit, thread.isInterruptionRequested
                if not getattr(encoder, 'is_loaded', False) and hasattr(encoder, 'prepare'):
                    progress('正在加载中文 CLIP（首次搜索）…')
                    encoder.prepare()
                if canceled():
                    raise Canceled()
                if query:
                    progress('正在编码搜索描述…')
                text_vector = encoder.text(query) if query else None
                if canceled():
                    raise Canceled()
                if reference:
                    progress('正在编码参考图…')
                vector = combine_search_vectors(encoder.image(reference), text_vector, .35) if reference else text_vector
                ranking = index.rank(vector, encoder.model_id, allowed_roots=roots,
                                     progress=progress, canceled=canceled)
                progress('正在核对第一页命中视频…')
                rows, offset = ranking.page(0, limit, canceled=canceled)
                return ranking, rows, offset, time.monotonic() - started
            self._start_query(task, self._searched, '正在准备搜索…')
        except Exception as error:
            log.exception('视频查询启动失败'); self.failed(str(error))

    def _start_query(self, task, callback, message):
        self.worker = QueryWorker(task, self)
        self.worker.completed.connect(callback)
        self.worker.failed.connect(self.failed)
        self.worker.progress.connect(self._query_progress)
        connect_thread_finished(self.worker, self, 'worker', self._finished, pass_thread=True)
        self.set_busy(True)
        self.status.setText(message)
        self.worker.start()

    @QtCore.pyqtSlot(str)
    def _query_progress(self, message):
        if self.worker is not None and not self.worker.isInterruptionRequested():
            self.status.setText(message)

    def _searched(self, result):
        ranking, rows, offset, elapsed = result
        self.show_results(rows)
        self._ranking, self._rank_offset = ranking, offset
        self._update_more_button()
        self.status.setText(f'首屏显示 {len(rows):,} 个视频，用时 {elapsed:.2f} 秒。' if rows
                            else f'当前视频库没有可显示的命中，用时 {elapsed:.2f} 秒。')

    def show_results(self, rows):
        self._ranking, self._rank_offset = None, 0
        self._rows = list(rows); self._shown = 0; self.results.clear(); self.append_page()

    def load_more(self):
        if self.is_busy() or self._shutting_down:
            return
        if self._shown < len(self._rows) or self._ranking is None:
            self.append_page()
            return
        ranking, offset, limit = self._ranking, self._rank_offset, self.settings['result_limit']
        def task():
            return ranking.page(offset, limit, canceled=QtCore.QThread.currentThread().isInterruptionRequested)
        self._start_query(task, self._loaded_more, '正在核对下一页命中视频…')

    def _loaded_more(self, result):
        rows, self._rank_offset = result
        self._rows.extend(rows)
        self.append_page()
        self.status.setText(f'已显示 {self._shown:,} 个视频。')

    def append_page(self):
        end = min(len(self._rows), self._shown + self.settings['result_limit'])
        for row in self._rows[self._shown:end]:
            item = QtWidgets.QListWidgetItem(f"{Path(row['path']).name}\n命中 {time_label(row['seconds'])} · {row['score']:.3f}")
            item.setData(QtCore.Qt.ItemDataRole.UserRole, row); item.setIcon(fitted_icon(row['thumbnail']))
            item.setToolTip(row['path'] + '\n命中位置：' + ', '.join(time_label(hit['seconds']) for hit in row['hits']))
            self.results.addItem(item)
        self._shown = end
        self._update_more_button()

    def _update_more_button(self):
        has_more = self._shown < len(self._rows) or (
            self._ranking is not None and self._rank_offset < len(self._ranking))
        self.more.setVisible(has_more)
        self.more.setText(f'加载更多 · 已显示 {self._shown:,}')

    def selected(self):
        item = self.results.currentItem()
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item is not None else None

    def preview_selected(self, seconds=None):
        if self.is_busy():
            return
        # QAction.triggered supplies a bool, not a timestamp.
        if isinstance(seconds, bool): seconds = None
        row = self.selected()
        if not row: return
        try:
            if not Path(row['path']).is_file(): raise FileNotFoundError('原视频已移走，请更新索引。')
            self._preview_duration = row['duration']
            self._preview_path = row['path']
            self._preview_at_end = False
            position = row['seconds'] if seconds is None else seconds
            self.playback_controls.set_media(round(self._preview_duration * 1000), round(position * 1000))
            self._apply_preview_audio()
            self.player.prepare(self._preview_path, 0, self._preview_duration, position)
            self.player.play()
        except Exception as error:
            log.exception('视频结果预览失败'); self.failed(str(error))

    def _position_changed(self, seconds):
        position = self._preview_duration if self._preview_at_end else seconds
        self.playback_controls.set_position(round(position * 1000))

    def _apply_preview_audio(self, *_):
        controls = self.playback_controls
        self.player.set_monitor_audio(controls.volume_percent / 100, controls.muted)

    def _play_preview(self):
        if self._preview_at_end:
            self.seek_preview(0)
        self.player.play()

    def seek_preview(self, position_ms):
        if not self._preview_path:
            return
        was_playing = self.player.is_playing()
        self._preview_at_end = position_ms >= round(self._preview_duration * 1000)
        position = position_ms / 1000
        if self._preview_at_end:
            # Decode just inside the clip while displaying its logical end.
            self.player.pause()
            position = max(0, self._preview_duration - .04)
        self.player.prepare(self._preview_path, 0, self._preview_duration, position)
        if was_playing and not self._preview_at_end:
            self.player.play()

    def stop_preview(self):
        self._preview_path = None
        self._preview_duration = 0
        self._preview_at_end = False
        self.player.reset_source()
        self.player.backend.placeholder.setText('双击结果，从命中位置预览视频')
        self.playback_controls.reset()

    def _update_delete_button(self):
        self.delete_button.setEnabled(not self.is_busy() and bool(self.results.selectedItems()))

    def delete_selected(self):
        if self.is_busy() or self._shutting_down:
            return
        files = {}
        for item in self.results.selectedItems():
            result = item.data(QtCore.Qt.ItemDataRole.UserRole)
            files[result['path']] = (result['size'], result['mtime_ns'])
        if not files:
            return
        roots = self._roots()
        if not roots:
            self.status.setText('请在“视频库 / 索引设置…”中添加视频文件夹。')
            return
        buttons = QtWidgets.QMessageBox.StandardButton
        confirm = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, '确认删除原视频',
            f'删除选中的 {len(files)} 个原视频？', buttons.Yes | buttons.Cancel, self)
        confirm.setInformativeText(
            f'可恢复删除会移入原视频库下的“{DELETED_VIDEOS_FOLDER}”。\n'
            '永久删除会删除原文件，无法撤销。')
        confirm.setDetailedText('\n'.join(files))
        confirm.button(buttons.Yes).setText('移入保留文件夹（可恢复）')
        confirm.button(buttons.Cancel).setText('取消')
        permanent_button = confirm.addButton('永久删除（不可恢复）', QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        confirm.setDefaultButton(buttons.Cancel)
        confirm.setEscapeButton(buttons.Cancel)
        confirm.exec()
        clicked = confirm.clickedButton()
        permanent = clicked is permanent_button
        if not permanent and clicked is not confirm.button(buttons.Yes):
            return
        if self.is_busy() or self._shutting_down or roots != self._roots():
            return
        if self._preview_path in files:
            self.stop_preview()
        try:
            self._delete_reported = False
            self.worker = self.context.submit_background_task(title='智能搜索 · 删除选中视频',
                runner=run_video_delete_job, kind='io', execution='parallel',
                resources=(directory_resource(self.index.root),), retryable=False,
                payload={'files': files, 'roots': roots, 'index_root': str(self.index.root),
                         'permanent': permanent})
            self.worker.progressChanged.connect(self._progress)
            self.worker.completed.connect(self._deleted)
            self.worker.failed.connect(self._delete_failed)
            self.worker.finished.connect(self._finished)
            self.set_busy(True)
            self.status.setText('正在处理选中的视频…')
        except Exception as error:
            log.exception('视频删除任务提交失败')
            self.failed(str(error))

    def _deleted(self, result):
        self._delete_reported = True
        deleted = {os.path.normcase(path) for path in result['deleted']}
        if deleted:
            self.index.release()
            for position in reversed(range(self.results.count())):
                item = self.results.item(position)
                row = item.data(QtCore.Qt.ItemDataRole.UserRole)
                if os.path.normcase(row['path']) in deleted:
                    self.results.takeItem(position)
            self._rows = [row for row in self._rows if os.path.normcase(row['path']) not in deleted]
            self._shown = self.results.count()
            self._update_more_button()
            self.refresh_count()
        if result['permanent']:
            message = f'已永久删除 {len(deleted)} 个视频。'
        else:
            message = f'已将 {len(deleted)} 个视频移入保留文件夹。'
        if result['cancelled']:
            message += ' 已停止处理。'
        if result['failure_reasons']:
            message += f" {len(result['failure_reasons'])} 个失败：{result['failure_reasons'][0]}"
        if result.get('index_error'):
            message += ' 部分索引更新失败，请手动更新索引。'
        self._errors = result['failures']
        self.details_button.setVisible(bool(self._errors))
        self.status.setText(message)

    def _delete_failed(self, message):
        # A canceled host job can still deliver a result for processed files.
        if not self._delete_reported:
            self.failed(message)

    def open_deleted_folder(self):
        storage = application_storage()
        folders = {}
        for raw in self._roots():
            try:
                root = storage.check(Path(raw).expanduser()).resolve()
                folder = storage.check(root / DELETED_VIDEOS_FOLDER)
                if folder.is_dir() and folder.resolve() == folder:
                    folders[folder] = str(root)
            except (OSError, RuntimeError, ValueError):
                continue
        if not folders:
            self.status.setText('当前视频库尚无可打开的已删除视频文件夹。')
            return
        if len(folders) == 1:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(next(iter(folders)))))
            return
        menu = QtWidgets.QMenu(self)
        for folder, root in folders.items():
            menu.addAction(root, lambda _checked=False, path=folder:
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(path))))
        button = self.deleted_folder_button
        menu.exec(button.mapToGlobal(QtCore.QPoint(0, button.height())))

    def context_menu(self, position):
        item = self.results.itemAt(position)
        if item is None: return
        self.results.setCurrentItem(item, QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
        if not item.isSelected():
            self.results.clearSelection()
            item.setSelected(True)
        row = item.data(QtCore.Qt.ItemDataRole.UserRole); menu = QtWidgets.QMenu(self)
        menu.addAction('从命中处预览', self.preview_selected); hits = menu.addMenu('其他命中位置')
        for hit in row['hits']:
            hits.addAction(f"{time_label(hit['seconds'])} · {hit['score']:.3f}", lambda _checked=False, t=hit['seconds']: self.preview_selected(t))
        menu.addAction('打开原视频', lambda: QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(row['path'])))
        menu.addAction('打开所在目录', lambda: QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(Path(row['path']).parent))))
        menu.addAction('复制文件名', lambda: QtWidgets.QApplication.clipboard().setText(Path(row['path']).name))
        menu.addAction('复制文件路径', lambda: QtWidgets.QApplication.clipboard().setText(row['path']))
        menu.addSeparator(); menu.addAction('全选', self.results.selectAll); menu.addAction('取消选择', self.results.clearSelection)
        menu.addSeparator()
        menu.addAction('删除选中视频…', self.delete_selected).setEnabled(not self.is_busy())
        menu.exec(self.results.viewport().mapToGlobal(position))

    def show_errors(self):
        dialog = QtWidgets.QDialog(self); dialog.setWindowTitle('视频搜索操作失败详情'); dialog.resize(740, 420)
        layout = QtWidgets.QVBoxLayout(dialog); text = QtWidgets.QPlainTextEdit(); text.setReadOnly(True)
        text.setPlainText('\n\n'.join(self._errors)); layout.addWidget(text); dialog.exec()

    def failed(self, message):
        self.status.setText('操作失败：' + message); self._errors.append(message); self.details_button.show()

    def is_busy(self): return self.worker is not None

    def cancel_work(self):
        if self.worker is not None:
            self.status.setText('正在停止，已完成的操作会保留。')
            self.worker.requestInterruption()

    def set_busy(self, busy):
        for widget in (self.model, self.settings_button, self.index_button, self.search_button, self.more): widget.setEnabled(not busy)
        self.cancel_button.setEnabled(busy); self.progress.setVisible(busy)
        self._update_delete_button()
        if busy: self.progress.setRange(0, 0)

    def _finished(self, worker=None):
        worker = worker or self.worker; self.worker = None
        if isinstance(worker, QueryWorker):
            worker.task = None
            if self.status.text().startswith('正在停止'):
                self.status.setText('已停止搜索。')
        self.set_busy(False)
        if self._pending_settings is not None:
            value, self._pending_settings = self._pending_settings, None; self.update_settings(value)

    def shutdown(self):
        if self.is_busy(): self.cancel_work(); return False
        self._shutting_down = True; self.player.release(); self.encoder.release(); self.index.release()
        self._ranking = None
        self._pending_settings = None
        return True
