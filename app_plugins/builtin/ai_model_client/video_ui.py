"""Price-first OpenRouter text/image-to-video workbench."""
import base64
import copy
import functools
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from qt_compat import QtCore,QtGui,QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.AIImages import MAX_SOURCE_BYTES, normalize_image
from model.AIProviderKeys import read_provider_key, request_provider_config, selected_credential
from model.OfflineMode import is_offline
from model.SensitiveData import redact_sensitive_text
from model.QtThreadLifecycle import connect_thread_finished
from .ui import ClientWorker,safe_ui
from .chat_style import apply_chat_style
from .video_pricing import (RESOLUTION_HEIGHTS, build_body, comparable_price, estimate,
                            money, price_summary, token_model, unit_entry, usd)
from .video_service import VideoAPI,fingerprint,prepare_and_submit,poll_video,download_video,copy_video,purge_video
from .version import APP_VERSION
from .preferences import PanelPreferences

STATES={'prepared':'尚未提交','submitting':'提交中','unknown':'提交结果未知，勿重复生成','pending':'排队中','in_progress':'生成中',
        'completed':'云端已完成','failed':'失败','cancelled':'云端已取消','expired':'已过期'}
PENDING_STATES = frozenset({'pending', 'in_progress'})
AUTO_POLL_SECONDS = 30 * 60
POLL_INTERVAL_MS = 5000


def load_frame(payload,job):
    job.check_canceled()
    raw, _, mime, width, height = normalize_image(payload['source'])
    job.check_canceled()
    return dict(kind=payload['kind'], raw=raw, mime=mime, name=payload['name'], width=width, height=height)


class FrameDropButton(QtWidgets.QPushButton):
    image_dropped = QtCore.pyqtSignal(object, str)
    drop_failed = QtCore.pyqtSignal(str)

    def __init__(self, title, parent):
        super().__init__(parent)
        self.title = title
        self.setAcceptDrops(True)
        self.setMinimumHeight(64)
        self.setMinimumWidth(110)
        self.setIconSize(QtCore.QSize(56, 48))
        self.setStyleSheet('QPushButton { border-style: dashed; }'
                           'QPushButton[dragActive="true"] { border: 2px solid palette(highlight); }')
        self.set_image(None)

    def set_image(self, frame):
        if frame is None:
            self.setText(self.title + '\n拖图或点击')
            self.setToolTip(self.title + '：拖入一张图片，或点击选择。')
            self.setIcon(QtGui.QIcon())
            return
        name = frame['name']
        shown_name = name if len(name) <= 15 else name[:12] + '…'
        self.setText(self.title + '\n' + shown_name)
        self.setToolTip(f"{name} · {frame['width']} × {frame['height']}\n拖新图或点击替换。")
        pixmap = QtGui.QPixmap()
        self.setIcon(QtGui.QIcon(pixmap) if pixmap.loadFromData(frame['raw']) else QtGui.QIcon())

    @staticmethod
    def local_file(mime):
        urls = mime.urls()
        return urls[0].toLocalFile() if len(urls) == 1 and urls[0].isLocalFile() else ''

    def set_drag_active(self, active):
        self.setProperty('dragActive', active)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def accept_copy(self, event):
        mime = event.mimeData()
        allowed = (self.isEnabled() and event.possibleActions() & QtCore.Qt.DropAction.CopyAction
                   and (self.local_file(mime) or (len(mime.urls()) <= 1 and mime.hasImage())))
        if allowed:
            event.setDropAction(QtCore.Qt.DropAction.CopyAction)
            event.accept()
        else:
            event.ignore()
        return bool(allowed)

    def dragEnterEvent(self, event):
        self.set_drag_active(self.accept_copy(event))

    def dragMoveEvent(self, event):
        self.accept_copy(event)

    def dragLeaveEvent(self, event):
        self.set_drag_active(False)
        event.accept()

    def dropEvent(self, event):
        self.set_drag_active(False)
        if not self.accept_copy(event):
            return
        mime = event.mimeData()
        path = self.local_file(mime)
        if path:
            self.image_dropped.emit(path, Path(path).name)
            return
        image = mime.imageData()
        if isinstance(image, QtGui.QPixmap):
            image = image.toImage()
        if not isinstance(image, QtGui.QImage) or image.isNull() or image.width() * image.height() > 40_000_000:
            event.ignore()
            self.drop_failed.emit('图片无法读取或尺寸过大，请拖入本地图片文件。')
            return
        # Resize raw dragged pixels before encoding to keep this UI step bounded.
        if max(image.width(), image.height()) > 2048:
            image = image.scaled(2048, 2048, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                                 QtCore.Qt.TransformationMode.SmoothTransformation)
        buffer = QtCore.QBuffer()
        buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        if image.save(buffer, 'PNG') and buffer.size() <= MAX_SOURCE_BYTES:
            self.image_dropped.emit(bytes(buffer.data()), '拖入的图片.png')
        else:
            event.ignore()
            self.drop_failed.emit('图片无法读取或尺寸过大，请拖入本地图片文件。')


class VideoDialog(QtWidgets.QDialog):
    def __init__(self,context,jobs):
        super().__init__()
        self.context,self.jobs=context,jobs;self.is_private=jobs.is_private
        self.preferences = PanelPreferences(jobs.store)
        saved_profiles = self.preferences.values.get('model_params')
        self.model_profiles = dict(saved_profiles) if isinstance(saved_profiles, dict) else {}
        saved_audio = self.preferences.values.get('audio_choices')
        # Legacy profiles could inherit a silent value from another model.
        self.audio_choices = dict(saved_audio) if isinstance(saved_audio, dict) else {}
        saved_model = self.preferences.values.get('model')
        saved_params = self.preferences.values.get('params')
        if isinstance(saved_model, str) and isinstance(saved_params, dict):
            self.model_profiles.setdefault(saved_model, saved_params)
        self.configured_model = None
        self._price_view_key = None
        self.handle=self.operation=None;self._closed=False;self._closing=False
        self.models=[];self.frames={};self._review_spec=None
        self._last_poll_order = None
        self._poll_errors = {}
        self._download_errors = {}
        self.setObjectName('aiChatWindow');self.setWindowTitle(f'OpenRouter 视频生成 {APP_VERSION}'+(' · 无痕' if self.is_private else ''))
        self.resize(1180,930);self.setMinimumSize(800,620)
        layout=QtWidgets.QVBoxLayout(self);layout.setContentsMargins(16,14,16,14)
        header=QtWidgets.QHBoxLayout();layout.addLayout(header)
        heading=self.label('OpenRouter 视频生成');heading.setObjectName('conversationTitle');header.addWidget(heading,1)
        self.refresh_button=QtWidgets.QPushButton('刷新实时模型 / 价格',self);header.addWidget(self.refresh_button)
        self.refresh_button.clicked.connect(self.refresh_catalog)
        self.site_button=QtWidgets.QPushButton('官方模型页',self);header.addWidget(self.site_button)
        self.site_button.clicked.connect(self.model_site)
        note='费用从OpenRouter账户结算，价格均为美元。每次生成1条；提交前核对价格，完成后显示实际费用。'
        if self.is_private:note+=' 无痕记录只在内存，关闭后无法从本机恢复云端任务；主动保存视频会留下所选文件。'
        layout.addWidget(self.label(note))
        split=QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal,self);layout.addWidget(split,3)
        left=QtWidgets.QWidget(split);leftlayout=QtWidgets.QVBoxLayout(left);leftlayout.setContentsMargins(0,0,8,0)
        model_controls = QtWidgets.QHBoxLayout()
        leftlayout.addLayout(model_controls)
        self.search = QtWidgets.QLineEdit(self)
        self.search.setPlaceholderText('搜索模型名称或 ID…')
        model_controls.addWidget(self.search, 1)
        self.model_sort = QtWidgets.QComboBox(self)
        self.model_sort.setAccessibleName('模型排序')
        for name, value in (('目录顺序', 'catalog'), ('价格从低到高', 'low'), ('价格从高到低', 'high')):
            self.model_sort.addItem(name, value)
        self.model_sort.setCurrentIndex(max(0, self.model_sort.findData(self.preferences.values.get('model_sort'))))
        model_controls.addWidget(self.model_sort)
        self.comparison_note = self.label('')
        self.comparison_note.setObjectName('muted')
        leftlayout.addWidget(self.comparison_note)
        self.model_table=QtWidgets.QTableWidget(0,2,self)
        self.model_table.setHorizontalHeaderLabels(['模型', '同参数估价 / 条'])
        self.model_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.model_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.model_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.model_table.verticalHeader().hide();self.model_table.setWordWrap(True)
        self.model_table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        leftlayout.addWidget(self.model_table,1)
        self.catalog_time=self.label('尚未加载。点击“刷新实时模型 / 价格”读取官方目录。');leftlayout.addWidget(self.catalog_time)
        self.model_table.currentCellChanged.connect(self.model_changed);self.search.textChanged.connect(self.filter_models)
        right_column=QtWidgets.QWidget(split);column=QtWidgets.QVBoxLayout(right_column);column.setContentsMargins(0,0,0,0)
        scroll=QtWidgets.QScrollArea(right_column);scroll.setWidgetResizable(True);scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        column.addWidget(scroll,1)
        right=QtWidgets.QWidget(scroll);scroll.setWidget(right);rightlayout=QtWidgets.QVBoxLayout(right)
        self.model_name=self.label('先选择一个视频模型');rightlayout.addWidget(self.model_name)
        framebar = QtWidgets.QHBoxLayout()
        rightlayout.addLayout(framebar)
        self.frame_buttons = {}
        for kind, title in (('first_frame', '首帧'), ('last_frame', '尾帧')):
            button = FrameDropButton(title, self)
            clear = QtWidgets.QPushButton('移除', self)
            button.setEnabled(False)
            button.clicked.connect(lambda _checked=False, k=kind: self.choose_frame(k))
            button.image_dropped.connect(lambda source, name, k=kind: self.attach_frame(k, source, name))
            button.drop_failed.connect(self.frame_error)
            clear.clicked.connect(lambda _checked=False, k=kind: self.remove_frame(k))
            framebar.addWidget(button, 1)
            framebar.addWidget(clear)
            self.frame_buttons[kind] = button, clear
        self.price_details=QtWidgets.QPlainTextEdit(self);self.price_details.setReadOnly(True);self.price_details.setMaximumHeight(115)
        self.price_details.setPlaceholderText('这里显示该模型公布的全部价格条件。');rightlayout.addWidget(self.price_details)
        form=QtWidgets.QFormLayout();rightlayout.addLayout(form)
        self.duration=QtWidgets.QComboBox(self);self.resolution=QtWidgets.QComboBox(self);self.aspect=QtWidgets.QComboBox(self)
        form.addRow('视频时长',self.duration);form.addRow('分辨率 / 像素尺寸',self.resolution);form.addRow('画幅',self.aspect)
        self.audio=QtWidgets.QCheckBox('生成声音',self);form.addRow('',self.audio)
        self.audio.setChecked(True)
        self.audio.setEnabled(False)
        self.budget=QtWidgets.QDoubleSpinBox(self);self.budget.setRange(0,10000);self.budget.setDecimals(4);self.budget.setValue(5);self.budget.setPrefix('US$ ')
        self.budget.setSingleStep(.25);form.addRow('单次估算预算',self.budget)
        saved_budget = self.preferences.values.get('budget')
        if type(saved_budget) in (int, float) and 0 <= saved_budget <= self.budget.maximum():
            self.budget.setValue(saved_budget)
        self.budget.setToolTip('只检查当前估算，不是服务商的最终扣费封顶。可用OpenRouter Key消费上限进一步管理支出。')
        self.parameter_hint = self.label('')
        self.parameter_hint.setObjectName('muted')
        column.addWidget(self.parameter_hint)
        self.parameter_hint.hide()
        self.prompt=QtWidgets.QPlainTextEdit(self);self.prompt.setPlaceholderText('描述画面、镜头运动、时长中的变化，以及需要的声音…')
        self.prompt.setMinimumHeight(80);self.prompt.setMaximumHeight(150);rightlayout.addWidget(self.prompt,1)
        self.estimate_label=self.label('本次预计：等待选择模型与参数');self.estimate_label.setObjectName('conversationTitle');column.addWidget(self.estimate_label)
        self.formula=self.label('');column.addWidget(self.formula)
        self.generate_button=QtWidgets.QPushButton('查看费用并生成…',self);self.generate_button.setObjectName('sendChat')
        self.generate_button.clicked.connect(self.preflight);column.addWidget(self.generate_button)
        split.setSizes([470,650])
        for widget in (self.duration,self.resolution,self.aspect):widget.currentIndexChanged.connect(self.update_estimate)
        self.audio.toggled.connect(self.update_estimate);self.budget.valueChanged.connect(self.update_estimate)
        self.prompt.textChanged.connect(self.update_estimate)
        self.job_table=QtWidgets.QTableWidget(0,5,self)
        self.job_table.setHorizontalHeaderLabels(['任务 / 模型','参数','提交时估算','实际费用','状态'])
        self.job_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.job_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.job_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.job_table.verticalHeader().hide();self.job_table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.job_table.setMinimumHeight(110);self.job_table.setMaximumHeight(210);layout.addWidget(self.job_table,1)
        self.job_table.currentCellChanged.connect(self.show_job)
        self.job_table.itemDoubleClicked.connect(self.open_video_file)
        self.job_detail=self.label('');layout.addWidget(self.job_detail)
        actions=QtWidgets.QHBoxLayout();layout.addLayout(actions)
        self.check_button=QtWidgets.QPushButton('查询选中任务',self);self.check_button.clicked.connect(self.check_selected);actions.addWidget(self.check_button)
        self.bind_button=QtWidgets.QPushButton('填回云端任务ID…',self);self.bind_button.clicked.connect(self.bind_job);actions.addWidget(self.bind_button)
        self.delete_button=QtWidgets.QPushButton('彻底删除本机记录…',self);self.delete_button.clicked.connect(self.delete_job);actions.addWidget(self.delete_button)
        self.auto=QtWidgets.QCheckBox('自动追踪任务',self);actions.addWidget(self.auto)
        self.auto.setToolTip('使用当前 OpenRouter Key 查询最近30分钟内的未完成任务。普通模式重开视频页后也会补下载已完成的待保存视频。')
        self.auto.setChecked(self.preferences.values.get('auto_poll', True) is not False)
        self.auto.toggled.connect(self.auto_changed)
        self.stop_button=QtWidgets.QPushButton('暂停本机查询',self);self.stop_button.clicked.connect(self.stop);actions.addWidget(self.stop_button)
        outputs = QtWidgets.QHBoxLayout()
        layout.addLayout(outputs)
        self.output_detail = self.label('')
        outputs.addWidget(self.output_detail, 1)
        self.download_button = QtWidgets.QPushButton('下载视频', self)
        self.download_button.clicked.connect(self.download_selected)
        self.download_button.setVisible(not self.is_private)
        outputs.addWidget(self.download_button)
        self.save_button = QtWidgets.QPushButton('保存视频…' if self.is_private else '另存为…', self)
        self.save_button.clicked.connect(self.save_video)
        outputs.addWidget(self.save_button)
        self.open_button = QtWidgets.QPushButton('打开视频', self)
        self.open_button.setToolTip('也可以双击任务打开已保存的视频')
        self.open_button.clicked.connect(self.open_video_file)
        outputs.addWidget(self.open_button)
        self.folder_button = QtWidgets.QPushButton('打开文件夹', self)
        self.folder_button.clicked.connect(self.open_video_folder)
        outputs.addWidget(self.folder_button)
        self.total=self.label('');layout.addWidget(self.total)
        self.status=self.label('复用连接设置中的OpenRouter Key。刷新价格不生成视频；生成需另行确认本次预计费用。');layout.addWidget(self.status)
        self.timer=QtCore.QTimer(self);self.timer.setSingleShot(True);self.timer.timeout.connect(self.poll_next)
        self._pending_preferences = {}
        self.preferences_timer = QtCore.QTimer(self)
        self.preferences_timer.setSingleShot(True)
        self.preferences_timer.setInterval(400)
        self.preferences_timer.timeout.connect(self.save_preferences)
        self.model_price_timer = QtCore.QTimer(self)
        self.model_price_timer.setSingleShot(True)
        self.model_price_timer.timeout.connect(self.update_model_prices)
        self.model_sort.currentIndexChanged.connect(self.model_sort_changed)
        self.model_table.currentCellChanged.connect(self.schedule_model_preferences)
        for widget in (self.duration, self.resolution, self.aspect):
            widget.currentIndexChanged.connect(self.schedule_model_preferences)
        self.audio.toggled.connect(self.save_audio_choice)
        self.budget.valueChanged.connect(lambda value: self.schedule_preferences(budget=value))
        self.auto.toggled.connect(lambda checked: self.schedule_preferences(auto_poll=checked))
        apply_chat_style(self);self.reload_jobs();self.update_estimate()

    def label(self,text):
        widget=WrappedHint(text,self);widget.setWordWrap(True);widget.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        widget.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse);return widget

    def child_chat_windows(self):return []

    def selected_model(self):
        row=self.model_table.currentRow()
        item=self.model_table.item(row,0) if row>=0 else None
        return next((model for model in self.models if item and model['id']==item.data(QtCore.Qt.ItemDataRole.UserRole)),None)

    def params(self):
        model = self.configured_model
        result=dict(duration=self.duration.currentData(),
                    generate_audio=bool(model and model['audio'] is True and self.audio.isChecked()))
        if model and token_model(model):result['size']=self.resolution.currentText()
        else:result.update(resolution=self.resolution.currentText(),aspect_ratio=self.aspect.currentText())
        return result

    def frame_urls(self):return {kind:'data:'+row['mime']+';base64,'+base64.b64encode(row['raw']).decode('ascii') for kind,row in self.frames.items()}

    def fill_models(self,models):
        current = self.selected_model()
        selected = current['id'] if current else self.preferences.values.get('model')
        self.models = models
        self._price_view_key = None
        self.render_model_rows(models, selected, {})
        if models:
            self.model_changed()
        else:
            self.configured_model = None
            self.update_estimate()
        self.update_model_prices()
        self.catalog_time.setText('官方目录：'+str(len(models))+'个模型 · '+datetime.now().strftime('%H:%M:%S')+'更新；参考价不代表所有参数同价。')

    def select_catalog_model(self, identifier):
        for row in range(self.model_table.rowCount()):
            item = self.model_table.item(row, 0)
            if item.data(QtCore.Qt.ItemDataRole.UserRole) == identifier:
                self.model_table.selectRow(row)
                return True
        return False

    def render_model_rows(self, models, selected, quotes):
        with QtCore.QSignalBlocker(self.model_table):
            self.model_table.clearContents()
            self.model_table.setRowCount(len(models))
            for row, model in enumerate(models):
                identifier = model['id']
                item = QtWidgets.QTableWidgetItem(model['name'] + '\n' + identifier)
                item.setData(QtCore.Qt.ItemDataRole.UserRole, identifier)
                item.setToolTip(item.text())
                cost, reason = quotes.get(identifier, (None, ''))
                reference = price_summary(model)
                result = usd(cost) if cost is not None else ('无法估算' if reason else '—')
                price = QtWidgets.QTableWidgetItem(f'{result}\n参考 {reference}')
                price.setToolTip('\n'.join(value for value in (result, reason, '目录参考单价：' + reference) if value))
                self.model_table.setItem(row, 0, item)
                self.model_table.setItem(row, 1, price)
            self.filter_models()
            if models and not self.select_catalog_model(selected):
                self.model_table.selectRow(0)
            self.model_table.resizeRowsToContents()

    def model_sort_changed(self):
        self.schedule_preferences(model_sort=self.model_sort.currentData())
        self.update_model_prices()

    @safe_ui
    def update_model_prices(self):
        if not self.configured_model or not self.models:
            self.comparison_note.clear()
            return
        params, frame_types = self.params(), tuple(self.frames)
        sort = self.model_sort.currentData()
        view_key = (params, frame_types, sort)
        if view_key == self._price_view_key:
            return
        prices = {model['id']: comparable_price(model, params, frame_types) for model in self.models}
        ordered = self.models
        if sort in ('low', 'high'):
            def sort_key(model):
                cost = prices[model['id']][0]
                return cost is None, (1 if sort == 'low' else -1) * (cost or 0), model['name'].casefold()
            ordered = sorted(self.models, key=sort_key)
        selected = self.selected_model()
        self.render_model_rows(ordered, selected['id'] if selected else None, prices)
        size = params.get('size') or ' / '.join(filter(None, (params.get('resolution'), params.get('aspect_ratio'))))
        audio = '有声' if params['generate_audio'] else '无声'
        self.comparison_note.setText(f"按当前参数：{params['duration'] or '—'} 秒 / {size or '—'} / {audio} / {len(frame_types)} 张参考图")
        self._price_view_key = view_key

    def restore_params(self, params):
        adjusted = []
        seconds = params.get('duration')
        if type(seconds) is int and self.duration.count():
            index = self.duration.findData(seconds)
            if index < 0:
                valid = [i for i in range(self.duration.count()) if self.duration.itemData(i) <= seconds]
                index = valid[-1] if valid else 0
                adjusted.append('时长改为 ' + self.duration.itemText(index))
            self.duration.setCurrentIndex(index)
        resolution = params.get('size') or params.get('resolution')
        aspect = params.get('aspect_ratio')
        if token_model(self.configured_model) and isinstance(resolution, str) and resolution in RESOLUTION_HEIGHTS:
            height = RESOLUTION_HEIGHTS[resolution]
            valid = [size for size in self.configured_model['sizes'] if min(self.pixel_size(size)) == height]
            if valid and isinstance(aspect, str):
                ratio = self.aspect_number(aspect)
                matches = [size for size in valid if abs(self.aspect_number(size) / ratio - 1) < .05]
                if matches:
                    resolution = matches[0]
        elif not token_model(self.configured_model) and isinstance(resolution, str) and 'x' in resolution:
            width, height = self.pixel_size(resolution)
            equivalent = next((label for label, pixels in RESOLUTION_HEIGHTS.items() if min(width, height) == pixels), None)
            if equivalent:
                resolution = equivalent
            ratio = width / height if height else 0
            aspect = next((value for value in self.configured_model['aspects']
                           if abs(ratio / self.aspect_number(value) - 1) < .05), f'{width}:{height}')
        for widget, value in ((self.resolution, resolution), (self.aspect, aspect)):
            if not isinstance(value, str) or not value or not widget.count() or widget is self.aspect and not widget.isEnabled():
                continue
            index = widget.findText(value)
            if index >= 0:
                widget.setCurrentIndex(index)
            else:
                adjusted.append(('画幅' if widget is self.aspect else '分辨率') + '改为 ' + widget.currentText())
        return adjusted

    @staticmethod
    def pixel_size(size):
        try:
            width, height = map(int, size.split('x'))
            return width, height
        except (AttributeError, ValueError):
            return 0, 0

    @classmethod
    def aspect_number(cls, value):
        width, height = cls.pixel_size(value.replace(':', 'x'))
        return width / height if width > 0 and height > 0 else 1

    def schedule_model_preferences(self, *_args):
        model = self.selected_model()
        if model:
            params = self.params()
            params.pop('generate_audio')
            self.model_profiles[model['id']] = params
            self.schedule_preferences(model=model['id'], params=params, model_params=dict(self.model_profiles))

    def save_audio_choice(self, checked):
        model = self.configured_model
        if model and model['audio'] is True:
            if checked:
                self.audio_choices.pop(model['id'], None)
            else:
                self.audio_choices[model['id']] = False
            self.schedule_preferences(audio_choices=dict(self.audio_choices))
            self.schedule_model_preferences()

    def schedule_preferences(self, **changes):
        if not self.is_private:
            self._pending_preferences.update(changes)
            self.preferences_timer.start()

    @safe_ui
    def save_preferences(self):
        self.preferences_timer.stop()
        self.preferences.save(**self._pending_preferences)
        self._pending_preferences.clear()

    def model_changed(self,*_args):
        model=self.selected_model()
        if not model:
            return
        previous = self.params() if self.configured_model else {}
        if self.configured_model and self.configured_model['id'] == model['id']:
            wanted = previous
        else:
            if self.configured_model:
                self.model_profiles[self.configured_model['id']] = previous
            wanted = self.model_profiles.get(model['id'], previous)
        self.model_name.setText(model['name']+' · '+model['id'])
        self.model_name.setToolTip(model['description'])
        self.price_details.setPlainText('\n'.join(unit_entry(key,value) for key,value in model['skus'].items()) or '官方目录未公布价格。')
        blockers = [QtCore.QSignalBlocker(widget) for widget in (self.duration, self.resolution, self.aspect, self.audio)]
        self.duration.clear()
        for seconds in model['durations']:self.duration.addItem(str(seconds)+' 秒',seconds)
        self.resolution.clear();self.resolution.addItems(model['sizes'] if token_model(model) else model['resolutions'])
        self.aspect.clear();self.aspect.addItems(model['aspects']);self.aspect.setEnabled(not token_model(model))
        self.audio.setChecked(model['audio'] is True and self.audio_choices.get(model['id']) is not False)
        self.audio.setEnabled(model['audio'] is True)
        audio_label = {True: '生成声音', False: '当前模型不支持生成声音',
                       None: '目录未确认当前模型支持生成声音'}
        self.audio.setText(audio_label[model['audio']])
        self.audio.setToolTip('支持声音的模型默认开启。手动关闭仅应用于当前模型。' if model['audio'] is True
                              else '需要声音时，请选择支持生成声音的模型。')
        self.configured_model = model
        adjusted = self.restore_params(wanted) if isinstance(wanted, dict) else []
        for blocker in blockers:
            blocker.unblock()
        self.parameter_hint.setText('当前模型的参数调整：' + '，'.join(adjusted) if adjusted else '')
        self.parameter_hint.setVisible(bool(adjusted))
        for kind,(button,_clear) in self.frame_buttons.items():button.setEnabled(kind in model['frames'] and self.handle is None)
        self.update_estimate()

    def filter_models(self,*_args):
        text=self.search.text().casefold()
        for row in range(self.model_table.rowCount()):self.model_table.setRowHidden(row,text not in self.model_table.item(row,0).text().casefold())

    def update_estimate(self,*_args):
        model=self.selected_model();valid=False
        params = self.params()
        audio_mode = '有声' if params['generate_audio'] else '无声'
        self.generate_button.setText(f'查看{audio_mode}价格并生成…' if model else '查看费用并生成…')
        try:
            if model is None:raise ValueError('请先刷新价格并选择模型。')
            value=estimate(model,params,self.frames)
            total=money(value['total']);valid=True
            self.estimate_label.setText(f'本次预计：{usd(total)} / 1条{audio_mode}视频')
            self.formula.setText(value['formula']+'\n'+value['note']+(' 当前估算超过所设预算。' if total>Decimal(str(self.budget.value())) else ''))
        except ValueError as error:
            self.estimate_label.setText('本次预计：无法可靠估算');self.formula.setText(str(error))
        self.generate_button.setEnabled(valid and bool(self.prompt.toPlainText().strip()) and self.handle is None and not is_offline())
        if self.models:
            self.model_price_timer.start(0)
        for kind,(_button,clear) in self.frame_buttons.items():clear.setEnabled(kind in self.frames and self.handle is None)

    @safe_ui
    def refresh_catalog(self,_checked=False):
        if self.handle:return
        self.start('catalog',lambda _payload,job:VideoAPI().catalog(job),{})

    def model_site(self,_checked=False):
        model=self.selected_model()
        if model:QtGui.QDesktopServices.openUrl(QtCore.QUrl('https://openrouter.ai/'+quote(model['id'],safe='/')))

    @safe_ui
    def choose_frame(self,kind):
        if self.handle:return
        path,_=QtWidgets.QFileDialog.getOpenFileName(self,'选择'+('首帧' if kind=='first_frame' else '尾帧')+'图片','','图片 (*.png *.jpg *.jpeg *.webp)')
        if path:
            self.attach_frame(kind, path, Path(path).name)

    @safe_ui
    def attach_frame(self, kind, source, name):
        model = self.selected_model()
        if self.handle or not model or kind not in model['frames']:
            return
        self.start('frame', load_frame, dict(source=source, name=name, kind=kind))

    def frame_error(self, message):
        self.status.setText(message)

    def remove_frame(self,kind):
        if self.handle:return
        self.frames.pop(kind,None);self.render_frames()

    def render_frames(self):
        for kind, (button, _clear) in self.frame_buttons.items():
            button.set_image(self.frames.get(kind))
        self.update_estimate()

    @safe_ui
    def preflight(self,_checked=False):
        if self.handle:return
        model=self.selected_model()
        if model is None:raise ValueError('请先选择视频模型。')
        params=self.params();build_body(model,params,self.prompt.toPlainText(),self.frame_urls())
        config=request_provider_config(self.context, 'openrouter')
        key=read_provider_key(config,'openrouter');selected=selected_credential(config,'openrouter')
        self._review_spec=dict(model=model['id'],params=copy.deepcopy(params),prompt=self.prompt.toPlainText(),frames=copy.deepcopy(self.frames),key=key,
            key_name=(selected['name']+' · '+selected['hint']) if selected else 'OpenRouter环境变量Key')
        self.start('preflight',lambda _payload,job:VideoAPI().catalog(job),{})

    @safe_ui
    def review_submission(self):
        spec=self._review_spec;self._review_spec=None
        if not spec or self._closed:return
        model=next((m for m in self.models if m['id']==spec['model']),None)
        if model is None:raise ValueError('该模型已不在最新目录，未提交。')
        frames={kind:'data:'+row['mime']+';base64,'+base64.b64encode(row['raw']).decode('ascii') for kind,row in spec['frames'].items()}
        body=build_body(model,spec['params'],spec['prompt'],frames);value=estimate(model,spec['params'],spec['frames'])
        if money(value['total'])>Decimal(str(self.budget.value())):raise ValueError('最新预计费用'+usd(value['total'])+'超过单次估算预算；未提交。请调整参数或明确提高预算。')
        box=QtWidgets.QMessageBox(self);box.setWindowTitle('确认视频生成费用');box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        params=spec['params']
        audio_mode = '有声' if params['generate_audio'] else '无声'
        summary=str(params['duration'])+'秒 · '+str(params.get('size') or params.get('resolution'))+(' · '+params['aspect_ratio'] if params.get('aspect_ratio') else '')+' · 请求生成'+audio_mode+'视频 · '+str(len(spec['frames']))+'张输入图片'
        if not params['generate_audio']:
            box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
            box.setInformativeText('本次将提交无声视频。需要声音时，请返回开启「生成声音」或选择支持的模型。')
        box.setText(model['name']+'\n'+spec['key_name']+'\n'+summary+'\n描述：'+spec['prompt'][:200]+('…' if len(spec['prompt'])>200 else '')+'\n\n'+value['formula']+'\n本次预计：'+usd(value['total'])+'（1条）\n\n'+value['note']+
            '\n这是估算，不是服务商最终扣费封顶。确认后会提交一次付费生成；关闭窗口或暂停查询不会取消已提交的云端任务。')
        box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes|QtWidgets.QMessageBox.StandardButton.No)
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        box.button(QtWidgets.QMessageBox.StandardButton.Yes).setText(f'确认生成{audio_mode}视频 · {usd(value["total"])}')
        box.button(QtWidgets.QMessageBox.StandardButton.No).setText('返回调整')
        if box.exec()!=QtWidgets.QMessageBox.StandardButton.Yes:return
        if self._closed:return
        if time.time()-value['fetched_at']>300:raise ValueError('费用确认已超过5分钟，请重新核对实时价格；未提交。')
        if fingerprint(self.openrouter_key())!=fingerprint(spec['key']):raise ValueError('当前Key已经改变，未提交；请重新确认费用。')
        payload=dict(body=body,quote=value,frames={kind:row['raw'] for kind,row in spec['frames'].items()},key_name=spec['key_name'],key=spec['key'])
        self.start('submit',functools.partial(prepare_and_submit,jobs=self.jobs),payload)

    def start(self,kind,runner,payload):
        if self.handle:raise ValueError('请等待当前操作结束。')
        if is_offline() and kind not in {'frame', 'copy', 'purge'}:raise ValueError('离线模式不能调用OpenRouter。')
        self.timer.stop()
        self.operation={'type':'purge' if kind=='purge' else 'video_'+kind,'kind':kind};worker=ClientWorker(runner,payload,self);self.handle=worker
        queued=QtCore.Qt.ConnectionType.QueuedConnection
        worker.completed.connect(lambda result,w=worker:self.completed(w,result),queued)
        worker.failed.connect(lambda message,w=worker:self.failed(w,message),queued)
        if kind == 'download':
            worker.progressChanged.connect(lambda text, percent, w=worker: self.download_progress(w, text, percent), queued)
        connect_thread_finished(worker,self,'handle',self.finished,pass_thread=True)
        self.refresh_button.setEnabled(False);self.generate_button.setEnabled(False)
        if kind in {'preflight','submit'}:
            for widget in (self.model_table,self.duration,self.resolution,self.aspect,self.audio,self.budget,self.search):widget.setEnabled(False)
            self.prompt.setReadOnly(True)
        for button,_clear in self.frame_buttons.values():button.setEnabled(False)
        self.show_job()
        self.stop_button.setEnabled(kind!='purge')
        self.status.setText({'preflight':'正在重新核对实时价格；尚未提交生成。','submit':'正在提交一次视频生成，请勿重复操作。','poll':'正在查询视频状态…','download':'正在下载视频，不会再次生成。','copy':'正在另存本机视频…','catalog':'正在读取官方视频模型与价格…','frame':'正在处理图片…','purge':'正在彻底清理本机视频记录与未共享图片…'}[kind])
        worker.start()

    def download_progress(self, worker, text, percent):
        if worker is self.handle and not self._closed and not self.operation.get('stopped'):
            self.status.setText(text if percent is None else f'{text} · {percent}%')
            identifier = worker.payload['identifier']
            for index in range(self.job_table.rowCount()):
                item = self.job_table.item(index, 0)
                if item.data(QtCore.Qt.ItemDataRole.UserRole) == identifier:
                    label = '下载中' if percent is None else f'下载中 · {percent}%'
                    self.job_table.item(index, 4).setText(label)
                    break

    @safe_ui
    def completed(self,worker,result):
        if worker is not self.handle or self._closing:return
        kind=self.operation['kind']
        if kind in {'catalog','preflight'}:self.fill_models(result)
        elif kind=='frame':
            self.frames[result['kind']] = result
            self.render_frames()
            self.status.setText(('已设置首帧：' if result['kind'] == 'first_frame' else '已设置尾帧：') + result['name'])
        elif kind in {'submit','poll'}:
            identifier = result['identifier']
            self._poll_errors.pop(identifier, None)
            self.reload_jobs(None if worker.payload.get('automatic') else identifier)
            self.status.setText('任务记录已更新；实际费用以接口返回和OpenRouter账单为准。')
            row = self.jobs.get(identifier)
            if (not self.is_private and not self._closed and not self.operation.get('stopped')
                    and row['options']['state'] == 'completed' and not self.jobs.saved_output(row)):
                self.operation['output'] = dict(identifier=identifier, target=self.jobs.default_output(row),
                                                key=worker.payload['key'], automatic=True)
        elif kind in {'download', 'copy'}:
            if kind == 'download':
                self._download_errors.pop(result['identifier'], None)
                self.reload_jobs()
            self.status.setText('视频已保存：'+result['path'])
        elif kind=='purge':
            self._poll_errors.pop(result['identifier'], None)
            self._download_errors.pop(result['identifier'], None)
            self.reload_jobs();self.status.setText('本机视频记录已清理；云端任务和主动保存的视频文件需分别管理。')

    def failed(self,worker,message):
        if worker is not self.handle:return
        self._review_spec = None
        if not self._closing:
            detail = redact_sensitive_text(message)
            if not self._closed and not self.operation.get('stopped'):
                identifier = worker.payload.get('identifier')
                if self.operation['kind'] == 'download':
                    self._download_errors[identifier] = detail
                elif worker.payload.get('automatic'):
                    self._poll_errors[identifier] = detail
            self.reload_jobs();self.status.setText('未完成：'+detail)

    @safe_ui
    def finished(self,worker):
        if worker is not self.handle:return
        kind=self.operation['kind'];output=self.operation.pop('output', None)
        worker.payload.clear();worker.runner=None
        self.handle=self.operation=None
        if self._closing:
            if self.is_private:self.jobs.store.close_private()
            self.deleteLater();return
        self.refresh_button.setEnabled(True)
        self.stop_button.setEnabled(True)
        model=self.selected_model()
        for widget in (self.model_table,self.duration,self.resolution,self.budget,self.search):widget.setEnabled(True)
        self.aspect.setEnabled(bool(model and not token_model(model)));self.audio.setEnabled(bool(model and model['audio'] is True))
        self.prompt.setReadOnly(False)
        for frame_kind,(button,_clear) in self.frame_buttons.items():button.setEnabled(bool(model and frame_kind in model['frames']))
        self.update_estimate();self.show_job()
        if output and not self._closed:
            self.start('download', functools.partial(download_video, jobs=self.jobs), output)
        elif kind=='preflight' and self._review_spec and not self._closed:self.review_submission()
        if not self.handle:self.schedule_poll()

    def selected_job(self):
        item=self.job_table.item(self.job_table.currentRow(),0)
        return item.data(QtCore.Qt.ItemDataRole.UserRole) if item else None

    def reload_jobs(self,selected=None):
        selected=selected or self.selected_job()
        rows=sorted(self.jobs.rows(), key=self.poll_order, reverse=True)
        self.job_table.blockSignals(True);self.job_table.setRowCount(len(rows))
        actual=Decimal(0);unknown=0;counted=set()
        for index,row in enumerate(rows):
            options=row['options'];params=options.get('params',{});cost=options.get('actual')
            if cost is not None:
                identity=options.get('server_id') or row['id']
                if identity not in counted:actual+=money(cost);counted.add(identity)
            else:unknown+=1
            first=QtWidgets.QTableWidgetItem(row['model']+'\n'+datetime.fromtimestamp(row['created']).strftime('%m-%d %H:%M'))
            first.setData(QtCore.Qt.ItemDataRole.UserRole,row['id']);self.job_table.setItem(index,0,first)
            summary=str(params.get('duration','?'))+'秒 / '+str(params.get('size') or params.get('resolution','?'))+' / '+('有声' if params.get('generate_audio') else '无声')
            actual_text=usd(cost)+('（高于估算）' if money(cost)>money(options.get('quote',{}).get('total',0)) else '') if cost is not None else '待接口返回'
            status = STATES.get(options.get('state'), '未知')
            if self.jobs.saved_output(row):
                status = '本地已保存'
            elif row['id'] in self._download_errors or options.get('download_error'):
                status = '原片下载失败'
            elif options.get('saved_path'):
                status = '本地文件已找不到'
            elif options.get('download_pending') and options.get('state') == 'completed':
                status = '等待下载'
            elif row['id'] in self._poll_errors:
                status += ' · 查询失败'
            for col,text in enumerate((summary,usd(options.get('quote',{}).get('total')),actual_text,status),1):
                self.job_table.setItem(index,col,QtWidgets.QTableWidgetItem(text))
        self.job_table.resizeRowsToContents();self.job_table.blockSignals(False)
        target=next((i for i,row in enumerate(rows) if row['id']==selected),0)
        if rows:self.job_table.selectRow(target)
        self.total.setText('本机记录中接口已返回费用合计：'+usd(actual)+'；另有'+str(unknown)+'条费用未返回。此合计不是账户余额。')
        self.show_job()

    def show_job(self,*_args):
        identifier=self.selected_job();busy=self.handle is not None
        row=self.jobs.get(identifier) if identifier else None;options=row['options'] if row else {}
        path = self.jobs.saved_output(row) if row else None
        ready = options.get('state') == 'completed' and bool(options.get('server_id'))
        download_error = self._download_errors.get(identifier) or options.get('download_error')
        self.check_button.setEnabled(bool(options.get('server_id')) and not busy)
        self.download_button.setEnabled(ready and not path and not busy)
        self.download_button.setText('重试下载' if download_error and not path else '下载视频')
        self.save_button.setEnabled(bool(path or ready) and not busy)
        self.open_button.setEnabled(bool(path))
        self.folder_button.setEnabled(bool(path))
        if path:
            self.output_detail.setText(str(path))
        elif download_error:
            self.output_detail.setText('云端已完成 · 下载失败')
        elif options.get('saved_path'):
            self.output_detail.setText('原位置找不到视频文件。'+('可重新下载。' if ready else ''))
        elif ready and options.get('download_pending') and self.auto.isChecked():
            self.output_detail.setText('云端已完成 · 等待自动下载')
        elif ready:
            self.output_detail.setText('云端已完成 · 尚未保存到本机')
        else:
            self.output_detail.clear()
        self.delete_button.setEnabled(row is not None and not busy)
        self.bind_button.setEnabled(row is not None and not options.get('server_id') and options.get('state') in {'unknown','prepared'} and not busy)
        if row:
            details = ['云端ID：'+str(options.get('server_id') or '尚未取得'), options.get('key_name'), options.get('error')]
            if download_error and not path:
                details.append(download_error)
            if identifier in self._poll_errors:
                details.append('自动查询已暂停，可手动查询。'+self._poll_errors[identifier])
            elif (options.get('state') in PENDING_STATES and options.get('server_id')
                  and time.time() - row['created'] >= AUTO_POLL_SECONDS):
                details.append('已超过30分钟自动查询范围，可手动查询原任务。')
            self.job_detail.setText(' · '.join(detail for detail in details if detail))
            messages=self.jobs.store.messages(identifier)
            self.job_detail.setToolTip(messages[0]['text'] if messages else '')
        else:self.job_detail.clear()

    @staticmethod
    def poll_order(row):
        return row['created'], row['id']

    def pending_auto_jobs(self):
        cutoff = time.time() - AUTO_POLL_SECONDS
        eligible = []
        for row in self.jobs.rows():
            identifier, options = row['id'], row['options']
            if not options.get('server_id'):
                continue
            needs_poll = (options.get('state') in PENDING_STATES and row['created'] > cutoff
                          and identifier not in self._poll_errors)
            if needs_poll or (identifier not in self._download_errors and self.jobs.pending_download(row)):
                eligible.append(row)
        return sorted(eligible, key=self.poll_order)

    def can_auto_poll(self):
        return not (self.handle or self._closed or is_offline()) and self.auto.isChecked()

    @safe_ui
    def schedule_poll(self):
        if self.can_auto_poll() and not self.timer.isActive() and self.pending_auto_jobs():
            self.timer.start(POLL_INTERVAL_MS)

    @safe_ui
    def poll_next(self):
        if not self.can_auto_poll():
            return
        rows = self.pending_auto_jobs()
        if not rows:
            self.show_job()
            return
        try:
            key = self.openrouter_key()
        except ValueError:
            self.timer.start(3 * POLL_INTERVAL_MS)
            return
        key_id = fingerprint(key)
        eligible = [row for row in rows if row['options'].get('key_fingerprint') == key_id]
        if not eligible:
            self.timer.start(3 * POLL_INTERVAL_MS)
            return
        # Rotate using creation order, which status updates cannot change.
        row = next((row for row in eligible if self._last_poll_order is None
                    or self.poll_order(row) > self._last_poll_order), eligible[0])
        self._last_poll_order = self.poll_order(row)
        if row['options']['state'] == 'completed':
            self.start_download(row['id'], self.jobs.default_output(row), key=key, automatic=True)
        else:
            self.start_poll(row['id'], key=key, automatic=True)

    def openrouter_key(self):
        return read_provider_key(request_provider_config(self.context, 'openrouter'), 'openrouter')

    def start_poll(self, identifier, *, key=None, automatic=False):
        key = key or self.openrouter_key()
        self.start('poll', functools.partial(poll_video, jobs=self.jobs),
                   dict(identifier=identifier, key=key, automatic=automatic))

    @safe_ui
    def check_selected(self,_checked=False):
        if self.handle:return
        identifier=self.selected_job()
        if identifier:
            self.start_poll(identifier)

    def auto_changed(self,checked):
        if not checked:
            self.timer.stop()
            self.show_job()
        else:
            self._poll_errors.clear()
            self._download_errors.clear()
            self.reload_jobs()
            self.schedule_poll()

    def stop(self,_checked=False):
        if self.operation and self.operation['kind']=='purge':return
        self.auto.setChecked(False)
        self.timer.stop();self._review_spec=None
        if self.handle:
            self.operation['stopped'] = True
            self.operation.pop('output', None)
            self.handle.requestInterruption()
        self.status.setText('已暂停本机操作。已提交的云端视频仍可能生成并计费；之后查询原任务即可，不要重复生成。')

    @safe_ui
    def bind_job(self,_checked=False):
        if self.handle:return
        identifier=self.selected_job()
        if not identifier:return
        value,ok=QtWidgets.QInputDialog.getText(self,'恢复原任务（不重新生成）','先在OpenRouter官方用量核对此条提交，填回对应视频任务ID；请勿填其他任务ID。')
        if ok and value.strip():self.jobs.bind(identifier,value.strip());self.reload_jobs(identifier)

    @safe_ui
    def download_selected(self, _checked=False):
        identifier = self.selected_job()
        if not identifier or self.handle or self.is_private:
            return
        row = self.jobs.get(identifier)
        if not self.jobs.saved_output(row):
            self.start_download(identifier, self.jobs.default_output(row))

    def start_download(self, identifier, target, *, key=None, automatic=False):
        key = key or self.openrouter_key()
        self.start('download', functools.partial(download_video, jobs=self.jobs),
                   dict(identifier=identifier, target=target, key=key, automatic=automatic))

    @safe_ui
    def save_video(self,_checked=False):
        if self.handle:return
        identifier=self.selected_job()
        if not identifier:return
        row = self.jobs.get(identifier)
        source = self.jobs.saved_output(row)
        name = source.name if source else 'OpenRouter-'+str(row['options'].get('server_id'))[-16:]+'.mp4'
        downloads = QtCore.QStandardPaths.writableLocation(QtCore.QStandardPaths.StandardLocation.DownloadLocation)
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, '保存视频'+('（会留下本机文件）' if self.is_private else ''),
            str(Path(downloads) / name), 'MP4 视频 (*.mp4)')
        if not path:
            return
        if source:
            self.start('copy', copy_video, dict(source=source, target=path))
        else:
            self.start_download(identifier, path)

    @safe_ui
    def open_video_file(self, *_args):
        self.open_video_output()

    @safe_ui
    def open_video_folder(self, *_args):
        self.open_video_output(folder=True)

    def open_video_output(self, *, folder=False):
        identifier = self.selected_job()
        if not identifier:
            return
        path = self.jobs.saved_output(self.jobs.get(identifier))
        if not path:
            self.reload_jobs()
            self.status.setText('当前任务没有可打开的本机视频。')
            return
        destination = path.parent if folder else path
        if not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(destination))):
            message = '系统未能打开文件夹。' if folder else '系统未能启动播放器，可从文件夹用其他播放器打开。'
            self.status.setText(message+' '+str(destination))

    @safe_ui
    def delete_job(self,_checked=False):
        if self.handle:return
        identifier=self.selected_job()
        if not identifier:return
        box=QtWidgets.QMessageBox(self);box.setWindowTitle('彻底删除本机视频记录');box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        box.setText('删除本条本机提示词、参数、费用记录及未共享图片。已保存的视频文件（包括自动下载）仍保留。云端任务与费用请在 OpenRouter 管理。是否继续？')
        box.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes|QtWidgets.QMessageBox.StandardButton.No)
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        if box.exec()!=QtWidgets.QMessageBox.StandardButton.Yes:return
        self.start('purge',functools.partial(purge_video,jobs=self.jobs),dict(identifier=identifier))

    def reject(self):self.close()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if hasattr(self,'model_table'):self.model_table.resizeRowsToContents()
        if hasattr(self,'job_table'):self.job_table.resizeRowsToContents()

    def showEvent(self,event):
        self._closed=False;super().showEvent(event)
        self.schedule_poll()

    def closeEvent(self,event):
        self.save_preferences()
        self.model_price_timer.stop()
        self._closed=True;self.timer.stop();self._last_poll_order=None;self._poll_errors.clear();self._download_errors.clear();self._review_spec=None
        if self.handle and self.operation['kind']!='purge':self.handle.requestInterruption()
        if self.is_private:
            self._closing=True;self.frames.clear();self.prompt.clear();self.job_table.setRowCount(0);self.job_detail.clear();self.output_detail.clear()
            if not self.handle:self.jobs.store.close_private();self.deleteLater()
        event.accept()
