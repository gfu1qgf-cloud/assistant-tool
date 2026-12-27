import csv
from io import StringIO
from pathlib import Path
import time

from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .prompts import DEFAULT_REWRITE_MODEL, MODELS, RETIRED_REWRITE_MODELS, SIZES, innovation_note, validate_spec
from .store import Store, summary
from .skill_rules import SKILL_CHOICES, SKILL_ID, load_snapshot, skill_note, skill_title, style_innovation_note
from .reference_inputs import recent_reference_items
from .style_previews import AUTO_STYLE, PREVIEW_CELLS, preview_pixmap
from .completion import completion_target, completion_targets
from .safety_repair import moderation_blocked, active as repair_active

LABELS = {'ready': '等待提交', 'submitting': '正在提交', 'unknown': '提交待核对',
          'running': '云端处理中', 'collecting': '正在收取', 'cancelling': '取消确认中',
          'attention': '需处理（检查可恢复）',
          'paused': '已暂停',
          'planning': '正在创新提示词', 'planning_unknown': '改写提交待核对', 'planning_failed': '提示词创新失败',
          'repairing': '正在合规改词／自动补全', 'repair_unknown': '合规改词待核对',
          'cancelled': '已取消', 'done': '已完成', 'partial': '部分完成', 'failed': '失败'}


def thumbnail(path, size):
    reader = QtGui.QImageReader(str(path))
    reader.setAutoTransform(True)
    dimensions = reader.size()
    if not dimensions.isValid() or dimensions.width() * dimensions.height() > 40000000:
        return QtGui.QPixmap()
    reader.setScaledSize(dimensions.scaled(size, QtCore.Qt.AspectRatioMode.KeepAspectRatio))
    return QtGui.QPixmap.fromImage(reader.read())


class ImagePreview(QtWidgets.QFrame):
    def __init__(self, parent):
        super().__init__(parent)
        self.pixmap = QtGui.QPixmap()
        self._loaded_key = None
        self.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        self.setBackgroundRole(QtGui.QPalette.ColorRole.Base)
        self.setAutoFillBackground(True)
        self.setContentsMargins(6, 6, 6, 6)
        self.setMinimumSize(230, 140)
        self.set_image('')

    def set_image(self, path):
        path = str(path or '')
        if path:
            try:
                stat = Path(path).stat()
                key = (path, stat.st_mtime_ns, stat.st_size)
            except OSError:
                key = (path, None, None)
        else:
            key = ('', None, None)
        if key == self._loaded_key and (not path or not self.pixmap.isNull()):
            return
        self._loaded_key = key
        self.pixmap = thumbnail(path, QtCore.QSize(1600, 1600)) if path else QtGui.QPixmap()
        self.message = ('图片暂时无法读取，请检查文件是否存在。' if path else '选择参考图或生成结果查看完整画面')
        self.setAccessibleName(self.message if self.pixmap.isNull() else '图片预览')
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        bounds = self.contentsRect()
        painter = QtGui.QPainter(self)
        if self.pixmap.isNull():
            painter.setPen(self.palette().color(QtGui.QPalette.ColorRole.Text))
            options = QtGui.QTextOption(QtCore.Qt.AlignmentFlag.AlignCenter)
            painter.drawText(QtCore.QRectF(bounds), self.message, options)
        else:
            size = self.pixmap.size().scaled(bounds.size(), QtCore.Qt.AspectRatioMode.KeepAspectRatio)
            target = QtCore.QRect(QtCore.QPoint(), size)
            target.moveCenter(bounds.center())
            painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(target, self.pixmap)


class TableSection(QtWidgets.QStackedWidget):
    """Hide the table and its grid when there are no actual rows."""

    def __init__(self, table, empty_text, parent=None):
        super().__init__(parent)
        self.table = table
        self.empty = QtWidgets.QLabel(empty_text, self)
        self.empty.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setContentsMargins(12, 8, 12, 8)
        self.setAccessibleName(empty_text)
        self.addWidget(table)
        self.addWidget(self.empty)
        self.setMinimumHeight(table.minimumHeight())
        model = table.model()
        for signal in (model.rowsInserted, model.rowsRemoved, model.modelReset):
            signal.connect(self.sync)
        self.sync()

    def sync(self, *_args):
        self.setCurrentWidget(self.table if self.table.rowCount() else self.empty)


class RemixDialog(QtWidgets.QDialog):
    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        if getattr(plugin, 'submission_api_version', 0) < 9:
            raise RuntimeError('图片翻版已更新，请重启软件后使用；已阻止新旧提交代码混用。')
        self.plugin = plugin
        self.jobs = []
        self.preview_path = ''
        self._draft_read_failed = False
        self._restoring_batch_rows = False
        self.setWindowTitle('GPT 图片翻版 · 即时／Batch')
        self.resize(1130, 800)
        self.setWindowFlag(QtCore.Qt.WindowType.WindowMaximizeButtonHint, True)
        outer = QtWidgets.QVBoxLayout(self)
        split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal, self)
        split.setChildrenCollapsible(False)
        left = QtWidgets.QWidget(split)
        left_outer = QtWidgets.QVBoxLayout(left); left_outer.setContentsMargins(0,0,0,0)
        self.inputs = QtWidgets.QTabWidget(left)
        self.prompt = QtWidgets.QPlainTextEdit(self.inputs)
        self.prompt.setPlaceholderText('输入文字需求或原始图片提示词，参考图可选。')
        self.prompt.setMinimumHeight(110)
        self.inputs.addTab(self.prompt, '单条提示词')
        self.inputs.addTab(self.build_batch_input(), '批量录入')
        left_outer.addWidget(self.inputs, 3)
        scroll = QtWidgets.QScrollArea(left); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setMinimumHeight(110)
        body = QtWidgets.QWidget(scroll); scroll.setWidget(body); left_outer.addWidget(scroll, 2)
        form = QtWidgets.QVBoxLayout(body)
        form.setContentsMargins(0, 0, 8, 0)
        fields = QtWidgets.QFormLayout()
        fields.setLabelAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        fields.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.mode = QtWidgets.QComboBox(left)
        self.mode.addItem('即时生成 · 标准价，不等Batch排队', 'instant')
        self.mode.addItem('Batch · 优惠价，24小时处理窗口', 'batch')
        fields.addRow('提交方式', self.mode)
        self.count = QtWidgets.QSpinBox(left); self.count.setRange(1, 500); self.count.setValue(4)
        fields.addRow('生成数量', self.count)
        self.auto_safety_repair = QtWidgets.QCheckBox('审核失败时，AI合规改词并自动重试一次', left)
        self.auto_safety_repair.setChecked(True)
        self.auto_safety_repair.setToolTip('AI 选出需要删除的原文片段，程序执行删减并自动重试一次。无法仅靠删减修正时，自动结束该项。会产生额外文字和生图费用。')
        fields.addRow('', self.auto_safety_repair)
        self.prompt_skill = QtWidgets.QComboBox(left)
        self.prompt_skill.setIconSize(QtCore.QSize(44,44))
        self.prompt_skill.addItem('不使用SKILL · 通用创新', 'none')
        for sid, stitle in SKILL_CHOICES:
            self.prompt_skill.addItem(QtGui.QIcon(preview_pixmap(sid,88)),stitle,sid)
        self.prompt_skill.setCurrentIndex(1)
        skill_row=QtWidgets.QWidget(left); skill_bar=QtWidgets.QHBoxLayout(skill_row); skill_bar.setContentsMargins(0,0,0,0)
        view_skill=QtWidgets.QPushButton('查看规则',left); view_skill.clicked.connect(self.view_skill)
        skill_bar.addWidget(self.prompt_skill,1);skill_bar.addWidget(view_skill)
        self.style_gallery_button=QtWidgets.QPushButton('画风图鉴',left)
        self.style_gallery_button.clicked.connect(self.choose_style_gallery)
        skill_bar.addWidget(self.style_gallery_button)
        fields.addRow('提示词SKILL',skill_row)
        self.skill_note=WrappedHint(skill_note(SKILL_ID),left)
        self.skill_note.setWordWrap(True);fields.addRow('',self.skill_note)
        preview_row=QtWidgets.QWidget(left); preview_layout=QtWidgets.QHBoxLayout(preview_row)
        preview_layout.setContentsMargins(0,0,0,0)
        self.style_preview=QtWidgets.QLabel(preview_row)
        self.style_preview.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.style_preview.setFixedSize(132,132)
        self.style_preview.setToolTip('AI生成的画风示意，实际成品由任务提示词和模型决定。')
        preview_layout.addWidget(self.style_preview)
        details=QtWidgets.QVBoxLayout()
        self.style_preview_note=WrappedHint(preview_row);self.style_preview_note.setWordWrap(True)
        details.addWidget(self.style_preview_note)
        self.style_preview_button=QtWidgets.QPushButton('查看大图',preview_row)
        self.style_preview_button.clicked.connect(self.show_style_preview)
        details.addWidget(self.style_preview_button); details.addStretch(1)
        preview_layout.addLayout(details,1)
        fields.addRow('风格预览',preview_row)
        self.update_style_preview()
        self.reference_mode=QtWidgets.QComboBox(left)
        self.reference_mode.addItem('整图参考 · 理解画风、构图、动作和服装','scene')
        self.reference_mode.addItem('仅人物形象 · 场景和动作可创新','identity')
        fields.addRow('有图时的用途',self.reference_mode)
        self.prompt_skill.currentIndexChanged.connect(self.update_skill)
        self.rewrite_model = QtWidgets.QComboBox(left); self.rewrite_model.setEditable(True)
        self.rewrite_model.addItem(DEFAULT_REWRITE_MODEL)
        self.rewrite_model.setToolTip('先由此文字模型批量改写提示词，再调用图片模型。可填写账号支持Responses与结构化输出的模型ID。')
        text_model_row = QtWidgets.QWidget(left); model_bar = QtWidgets.QHBoxLayout(text_model_row); model_bar.setContentsMargins(0, 0, 0, 0)
        self.refresh_models = QtWidgets.QPushButton('刷新账号模型', left)
        self.refresh_models.clicked.connect(lambda: plugin.launch('models'))
        model_bar.addWidget(self.rewrite_model, 1); model_bar.addWidget(self.refresh_models)
        fields.addRow('提示词模型', text_model_row)
        self.innovation = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, left)
        self.innovation.setRange(0, 100); self.innovation.setValue(20)
        row = QtWidgets.QWidget(left); bar = QtWidgets.QHBoxLayout(row); bar.setContentsMargins(0, 0, 0, 0)
        self.innovation_number = QtWidgets.QLabel(row)
        bar.addWidget(self.innovation, 1); bar.addWidget(self.innovation_number)
        fields.addRow('创新程度', row)
        self.innovation_hint = WrappedHint(left); self.innovation_hint.setWordWrap(True)
        fields.addRow('', self.innovation_hint)
        self.innovation.valueChanged.connect(self.update_innovation)
        self.update_innovation()
        self.size = QtWidgets.QComboBox(left)
        for text, size in zip(('竖图 2:3', '方图 1:1', '横图 3:2', '竖屏 9:16', '横屏 16:9'), SIZES):
            self.size.addItem(text + ' · ' + size, size)
        fields.addRow('输出比例', self.size)
        self.quality = QtWidgets.QComboBox(left)
        for title, value in (('低', 'low'), ('中', 'medium'), ('高', 'high')):
            self.quality.addItem(title, value)
        self.quality.setCurrentIndex(1); fields.addRow('质量', self.quality)
        self.model = QtWidgets.QComboBox(left)
        self.model.setEditable(True)
        for title, value in zip(('Flare · 日常生成', 'Sunburst · 精细生成'), MODELS):
            self.model.addItem(value, value)
        self.model.setToolTip('下拉选择，也可直接输入GPT图片模型ID。可用列表由“刷新账号模型”读取，不自动替换已提交任务的模型。')
        fields.addRow('图片模型', self.model)
        form.addLayout(fields)
        form.addStretch()
        reference_bar = QtWidgets.QHBoxLayout()
        self.reference_label = QtWidgets.QLabel(left)
        reference_bar.addWidget(self.reference_label, 1)
        add = QtWidgets.QPushButton('添加…', left); add.clicked.connect(self.add_references)
        reference_bar.addWidget(add)
        self.recent_references=QtWidgets.QPushButton('最近使用…',left)
        self.recent_references.setToolTip('复用最近提交任务已保存的参考图副本，不额外复制缓存。')
        self.recent_references.clicked.connect(self.choose_recent_references)
        reference_bar.addWidget(self.recent_references)
        self.references = QtWidgets.QListWidget(left)
        self.references.setViewMode(QtWidgets.QListView.ViewMode.IconMode)
        self.references.setMovement(QtWidgets.QListView.Movement.Static)
        self.references.setWrapping(False)
        self.references.setTextElideMode(QtCore.Qt.TextElideMode.ElideMiddle)
        self.references.setIconSize(QtCore.QSize(64, 64))
        self.references.setGridSize(QtCore.QSize(90, 90))
        self.references.setFixedHeight(92 + self.references.horizontalScrollBar().sizeHint().height())
        self.references.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.references.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.references.customContextMenuRequested.connect(self.reference_menu)
        self.references.itemDoubleClicked.connect(lambda item: self.preview(item.data(QtCore.Qt.ItemDataRole.UserRole)))
        output_bar = QtWidgets.QHBoxLayout()
        self.output = QtWidgets.QLineEdit(left); self.output.setPlaceholderText('选择结果保存目录；每批创建独立子目录')
        choose = QtWidgets.QPushButton('目录…', left); choose.clicked.connect(self.choose_output)
        output_bar.addWidget(self.output, 1); output_bar.addWidget(choose); left_outer.addLayout(output_bar)
        right = QtWidgets.QWidget(split); preview_layout = QtWidgets.QVBoxLayout(right)
        preview_layout.setContentsMargins(4, 0, 0, 0)
        preview_layout.addLayout(reference_bar)
        preview_layout.addWidget(self.references)
        self.image = ImagePreview(right)
        preview_layout.addWidget(self.image, 1)
        self.results = QtWidgets.QListWidget(right); self.results.setMaximumHeight(110)
        self.results.itemClicked.connect(lambda item: self.preview(item.data(QtCore.Qt.ItemDataRole.UserRole)))
        self.results.itemDoubleClicked.connect(lambda item: QtGui.QDesktopServices.openUrl(
            QtCore.QUrl.fromLocalFile(item.data(QtCore.Qt.ItemDataRole.UserRole))))
        preview_layout.addWidget(self.results)
        split.setSizes([660, 440]); outer.addWidget(split, 3)
        actions = QtWidgets.QHBoxLayout()
        self.generate = QtWidgets.QPushButton('生成 · 提交Batch', self)
        self.generate.clicked.connect(self.generate_clicked); actions.addWidget(self.generate)
        self.check = QtWidgets.QPushButton('检查并收取结果', self)
        self.check.clicked.connect(lambda: plugin.check(manual=True)); actions.addWidget(self.check)
        self.complete_button = QtWidgets.QPushButton('重试全部失败…', self)
        self.complete_button.clicked.connect(lambda: self.complete_missing(all_jobs=True))
        actions.addWidget(self.complete_button); actions.addStretch()
        self.stop_button = QtWidgets.QPushButton('停止后续图片', self)
        self.stop_button.clicked.connect(self.stop_instant); actions.addWidget(self.stop_button)
        self.cancel_button = QtWidgets.QPushButton('取消所选…', self)
        self.cancel_button.setToolTip('支持 Ctrl / Shift 多选历史任务，一键批量取消云端 Batch 或停止即时任务。')
        self.cancel_button.clicked.connect(self.cancel_selected_jobs); actions.addWidget(self.cancel_button)
        self.mode_note = WrappedHint(self)
        self.mode_note.setWordWrap(True); actions.addWidget(self.mode_note); outer.addLayout(actions)
        self.mode.currentIndexChanged.connect(self.update_mode)
        self.inputs.currentChanged.connect(self.update_mode)
        self.update_mode()
        self.history = QtWidgets.QTableWidget(0, 5, self)
        self.history.setHorizontalHeaderLabels(['提交时间', '提示词', '状态／数量', '创新', '模型'])
        self.history.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.history.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.history.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.history.verticalHeader().hide()
        header = self.history.horizontalHeader()
        for column in (0, 2, 3, 4):
            header.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.history.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.history.customContextMenuRequested.connect(self.history_menu)
        self.history.itemSelectionChanged.connect(self.show_results)
        self.history.setMinimumHeight(145)
        self.history_area = TableSection(self.history, '还没有生成记录', self)
        outer.addWidget(self.history_area, 1)
        self.status = WrappedHint(plugin.message, self); self.status.setWordWrap(True)
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText); outer.addWidget(self.status)
        self.refresh(plugin.jobs, plugin.message, plugin.handle is not None)
        self.update_skill()
        self.restore_draft()
        self.draft_timer = QtCore.QTimer(self)
        self.draft_timer.setSingleShot(True)
        self.draft_timer.setInterval(250)
        self.draft_timer.timeout.connect(self.save_draft)
        for signal in (self.output.textChanged, self.mode.currentIndexChanged, self.count.valueChanged,
                       self.prompt.textChanged, self.inputs.currentChanged, self.prompt_table.cellChanged,
                       self.prompt_table.model().rowsRemoved, self.prompt_table.model().rowsInserted,
                       self.references.model().rowsInserted, self.references.model().rowsRemoved,
                       self.innovation.valueChanged, self.size.currentIndexChanged, self.quality.currentIndexChanged,
                       self.rewrite_model.currentTextChanged, self.model.currentTextChanged,
                       self.prompt_skill.currentIndexChanged, self.reference_mode.currentIndexChanged,
                       self.auto_safety_repair.toggled):
            signal.connect(self.schedule_draft_save)

    def build_batch_input(self):
        page = QtWidgets.QWidget(self.inputs)
        layout = QtWidgets.QVBoxLayout(page)
        hint = WrappedHint('批量草稿会自动保存，提交成功后才清空。数量可留空；多选后可批量设置参考图。', page)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.prompt_table = QtWidgets.QTableWidget(0, 3, page)
        self.prompt_table.setHorizontalHeaderLabels(['图片提示词', '出图数量', '参考图'])
        self.prompt_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        header = self.prompt_table.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Fixed)
        header.resizeSection(2, 112)
        self.prompt_table.setMinimumHeight(122)
        self.batch_area = TableSection(self.prompt_table, '暂无提示词。点击「添加行」或「粘贴提示词」开始。', page)
        layout.addWidget(self.batch_area, 1)
        actions = QtWidgets.QHBoxLayout()
        for label, handler in (('添加行', self.add_prompt_row), ('删除所选行', self.remove_prompt_rows),
                               ('粘贴提示词', self.paste_prompt_rows)):
            button = QtWidgets.QPushButton(label, page)
            button.clicked.connect(handler)
            actions.addWidget(button)
        self.bulk_reference_button = QtWidgets.QPushButton('批量参考图', page)
        self.bulk_reference_button.setToolTip('只改所选且已填写提示词的行，不影响未选行或右侧共用参考图。')
        reference_menu = QtWidgets.QMenu(self.bulk_reference_button)
        self.bulk_reference_actions = {}
        for mode, title in (('shared', '所选行使用共用参考图'),
                            ('none', '所选行不使用参考图'),
                            ('choose', '给所选行统一选图…')):
            action = reference_menu.addAction(title)
            action.triggered.connect(lambda _checked=False, kind=mode: self.apply_batch_references(kind))
            self.bulk_reference_actions[mode] = action
        self.bulk_reference_button.setMenu(reference_menu)
        self.prompt_table.itemSelectionChanged.connect(self.update_batch_reference_actions)
        self.prompt_table.cellChanged.connect(self.batch_prompt_changed)
        self.update_batch_reference_actions()
        actions.addWidget(self.bulk_reference_button)
        actions.addStretch()
        layout.addLayout(actions)
        return page

    def append_prompt_row(self):
        row = self.prompt_table.rowCount()
        self.prompt_table.insertRow(row)
        item = QtWidgets.QTableWidgetItem()
        item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
        button = QtWidgets.QPushButton(self.prompt_table)
        button.clicked.connect(lambda: self.edit_row_references(item, button))
        self.prompt_table.setItem(row, 2, item)
        self.prompt_table.setCellWidget(row, 2, button)
        self.set_row_references(item, button, None)
        return row

    def add_prompt_row(self):
        row = self.append_prompt_row()
        self.prompt_table.setCurrentCell(row, 0)
        self.prompt_table.setFocus()

    def remove_prompt_rows(self):
        rows = {index.row() for index in self.prompt_table.selectedIndexes()}
        for row in sorted(rows, reverse=True):
            self.prompt_table.removeRow(row)

    def selected_prompt_rows(self):
        rows = {index.row() for index in self.prompt_table.selectedIndexes()}
        return [row for row in sorted(rows) if self.prompt_row(row)[0]]

    def update_batch_reference_actions(self):
        self.bulk_reference_button.setEnabled(bool(self.selected_prompt_rows()))

    def batch_prompt_changed(self, _row, column):
        if column == 0:
            self.update_batch_reference_actions()

    def apply_batch_references(self, mode):
        rows = self.selected_prompt_rows()
        if not rows:
            return
        if mode == 'shared':
            paths = None
            result = ('使用右侧共用参考图。' if self.references.count()
                      else '使用右侧共用参考图；目前未添加共用图。')
        elif mode == 'none':
            paths = []
            result = '不使用参考图。'
        elif mode == 'choose':
            paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
                self, '为所选行选择同一组参考图', '', '图片 (*.png *.jpg *.jpeg *.webp)')
            if not paths:
                return
            if len(paths) > 4:
                self.status.setText('最多选 4 张参考图，所选行未修改。')
                return
            result = f'使用同一组 {len(paths)} 张参考图。'
        else:
            return
        for row in rows:
            self.set_row_references(self.prompt_table.item(row, 2), self.prompt_table.cellWidget(row, 2),
                                    None if paths is None else list(paths))
        self.status.setText(f'已设置 {len(rows)} 行：{result}')

    def set_row_references(self, item, button, paths):
        item.setData(QtCore.Qt.ItemDataRole.UserRole, paths)
        if paths is None:
            label, tip = '共用图…', '使用右侧的共用参考图。'
        elif paths:
            label, tip = f'本行 {len(paths)} 张…', '\n'.join(paths)
        else:
            label, tip = '无参考图…', '本行仅用文字提示词。'
        button.setText(label)
        button.setToolTip(tip)

    def edit_row_references(self, item, button):
        self.prompt_table.setCurrentItem(item)
        paths = item.data(QtCore.Qt.ItemDataRole.UserRole)
        menu = QtWidgets.QMenu(button)
        choose = menu.addAction('选择本行参考图…')
        recent = menu.addAction('从最近使用中选择…')
        use_shared = menu.addAction('使用右侧共用图')
        no_images = menu.addAction('本行不使用参考图')
        previews = {}
        if paths:
            menu.addSeparator()
            for path in paths:
                previews[menu.addAction('预览 · ' + Path(path).name)] = path
        action = menu.exec(button.mapToGlobal(button.rect().bottomLeft()))
        if action == choose:
            directory = str(Path(paths[0]).parent) if paths else ''
            files, _ = QtWidgets.QFileDialog.getOpenFileNames(
                self, '选择本行参考图', directory, '图片 (*.png *.jpg *.jpeg *.webp)')
        elif action == recent:
            files = self.pick_recent_references()
        elif action == use_shared:
            self.set_row_references(item, button, None)
            return
        elif action == no_images:
            self.set_row_references(item, button, [])
            return
        elif action in previews:
            self.preview(previews[action])
            return
        else:
            return
        if len(files) > 4:
            self.status.setText('每行最多选 4 张参考图，请重新选择。')
        elif files:
            self.set_row_references(item, button, files)
            self.preview(files[0])

    def row_references(self, row):
        return self.prompt_table.item(row, 2).data(QtCore.Qt.ItemDataRole.UserRole)

    def prompt_row(self, row):
        cells = [self.prompt_table.item(row, column) for column in range(2)]
        return tuple(cell.text().strip() if cell is not None else '' for cell in cells)

    def commit_batch_editor(self):
        editor = QtWidgets.QApplication.focusWidget()
        if isinstance(editor, QtWidgets.QLineEdit) and self.prompt_table.viewport().isAncestorOf(editor):
            self.prompt_table.commitData(editor)

    def batch_draft_rows(self):
        rows = []
        for index in range(self.prompt_table.rowCount()):
            cells = [self.prompt_table.item(index, column) for column in range(2)]
            prompt, quantity = (cell.text() if cell is not None else '' for cell in cells)
            rows.append({'prompt': prompt, 'quantity': quantity, 'references': self.row_references(index)})
        while rows and not rows[-1]['prompt'] and not rows[-1]['quantity'] and rows[-1]['references'] is None:
            rows.pop()
        return rows

    def restore_batch_rows(self, rows):
        if not isinstance(rows, list):
            raise ValueError('批量草稿格式异常，未覆盖原草稿。')
        for item in rows:
            if (not isinstance(item, dict) or not isinstance(item.get('prompt'), str)
                    or not isinstance(item.get('quantity'), str) or 'references' not in item):
                raise ValueError('批量草稿行格式异常，未覆盖原草稿。')
            refs = item['references']
            if refs is not None and (not isinstance(refs, list) or len(refs) > 4
                                     or any(not isinstance(ref, str) or not ref for ref in refs)):
                raise ValueError('批量草稿参考图格式异常，未覆盖原草稿。')
        # The headers, index widgets and empty page must receive the model's
        # row notifications. Suppress only the dialog's draft side effects.
        self._restoring_batch_rows = True
        try:
            with QtCore.QSignalBlocker(self.prompt_table):
                self.prompt_table.setRowCount(0)
                for index, row in enumerate(rows):
                    self.append_prompt_row()
                    for column, key in enumerate(('prompt', 'quantity')):
                        if row[key]:
                            self.prompt_table.setItem(index, column, QtWidgets.QTableWidgetItem(row[key]))
                    self.set_row_references(self.prompt_table.item(index, 2),
                                            self.prompt_table.cellWidget(index, 2), row['references'])
        finally:
            self._restoring_batch_rows = False
        self.update_batch_reference_actions()

    def paste_prompt_rows(self):
        text = QtWidgets.QApplication.clipboard().text()
        try:
            rows = [[line] for line in text.splitlines()]
            if '\t' in text:
                rows = list(csv.reader(StringIO(text, newline=''), delimiter='\t', strict=True))
            elif text.startswith('"'):
                try:
                    rows = list(csv.reader(StringIO(text, newline=''), delimiter='\t', strict=True))
                except csv.Error:
                    pass  # A plain-text prompt may also begin with quotation marks.
            if any(len(cells) > 2 for cells in rows):
                raise ValueError('请复制一列提示词，或复制提示词和出图数量两列。')
            if not any(cell.strip() for cells in rows for cell in cells):
                raise ValueError('剪贴板里没有可粘贴的提示词。')
        except csv.Error:
            self.status.setText('无法读取剪贴板表格。请复制提示词列和可选的数量列。')
            return
        except ValueError as error:
            self.status.setText(str(error))
            return

        row = max((index + 1 for index in range(self.prompt_table.rowCount())
                   if any(self.prompt_row(index)) or self.row_references(index) is not None), default=0)
        first = row
        for cells in rows:
            if not any(cell.strip() for cell in cells):
                continue
            if row == self.prompt_table.rowCount():
                self.append_prompt_row()
            for column, value in enumerate(cells):
                self.prompt_table.setItem(row, column, QtWidgets.QTableWidgetItem(value))
            row += 1
        self.prompt_table.setCurrentCell(first, 0)
        self.prompt_table.clearSelection()
        self.prompt_table.setRangeSelected(QtWidgets.QTableWidgetSelectionRange(first, 0, row - 1, 1), True)
        self.status.setText(f'已粘贴 {row - first} 行。')

    def batch_specs(self):
        shared = self.spec()
        specs = []
        for row in range(self.prompt_table.rowCount()):
            prompt, quantity = self.prompt_row(row)
            references = self.row_references(row)
            if not prompt and not quantity and references is None:
                continue
            try:
                if quantity and not quantity.isdecimal():
                    raise ValueError
                count = int(quantity) if quantity else shared['count']
                if not 1 <= count <= 500:
                    raise ValueError
            except ValueError:
                raise ValueError(f'第 {row + 1} 行：出图数量需填 1–500 之间的整数，也可留空。') from None
            try:
                if references is None:
                    references = shared['references']
                for path in references:
                    if not Path(path).is_file():
                        raise ValueError(f'找不到参考图「{Path(path).name}」，请重新选择。')
                specs.append(validate_spec({**shared, 'prompt': prompt, 'count': count, 'references': references}))
            except ValueError as error:
                raise ValueError(f'第 {row + 1} 行：{error}') from None
        if not specs:
            raise ValueError('请在表格中填写至少一条提示词。')
        return specs

    def update_innovation(self):
        value = self.innovation.value()
        self.innovation_number.setText(str(value))
        skill=self.prompt_skill.currentData() if hasattr(self,'prompt_skill') else 'none'
        note=style_innovation_note(skill,value) or innovation_note(value)
        if skill!='none':
            note+=' SKILL约束始终有效：人物身份、故事阶段、人体受力和明确要求不因高创新而放宽。'
        self.innovation_hint.setText(note)

    def update_skill(self, *_args):
        current=self.prompt_skill.currentData()
        enabled=current!='none'
        self.reference_mode.setEnabled(enabled)
        if enabled:
            self.skill_note.setText(skill_note(current))
        self.skill_note.setVisible(enabled)
        self.update_style_preview()
        self.update_innovation()

    def update_style_preview(self):
        identifier=self.prompt_skill.currentData()
        pixmap=preview_pixmap(identifier,132)
        self.style_preview.setPixmap(pixmap)
        self.style_preview.setVisible(not pixmap.isNull())
        self.style_preview_button.setVisible(not pixmap.isNull())
        if identifier=='none':
            note='通用创新没有固定画风，由提示词决定。'
        elif identifier=='style-preserving-image-prompts':
            note='保持原图画风：随你提供的参考图或文字决定，不绑定固定的示意图。'
        elif pixmap.isNull():
            note='本地样图暂不可用，技能仍可正常选择。'
        elif identifier==AUTO_STYLE:
            note='多种艺术媒介的对照样图。按创新程度探索庄重、明亮的风格。'
        else:
            note='同主题风格示意；实际生成的角色、场景与效果以任务为准。'
        self.style_preview_note.setText(note)

    def show_style_preview(self):
        identifier=self.prompt_skill.currentData()
        pixmap=preview_pixmap(identifier,900 if identifier==AUTO_STYLE else None)
        if pixmap.isNull():return
        dialog=QtWidgets.QDialog(self);dialog.setWindowTitle(skill_title(identifier)+' · 风格样图')
        dialog.resize(760 if identifier==AUTO_STYLE else 420,780 if identifier==AUTO_STYLE else 450)
        root=QtWidgets.QVBoxLayout(dialog)
        scroll=QtWidgets.QScrollArea(dialog);scroll.setWidgetResizable(True)
        picture=QtWidgets.QLabel();picture.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        picture.setPixmap(pixmap.scaled(690,690,QtCore.Qt.AspectRatioMode.KeepAspectRatio,
            QtCore.Qt.TransformationMode.SmoothTransformation) if identifier==AUTO_STYLE else pixmap)
        scroll.setWidget(picture);root.addWidget(scroll,1)
        root.addWidget(WrappedHint('AI生成的固定风格示意，不代表每次真实生图效果。',dialog))
        dialog.exec()

    def choose_style_gallery(self):
        dialog=QtWidgets.QDialog(self);dialog.setWindowTitle('画风图鉴 · 点选风格')
        dialog.resize(660,680); layout=QtWidgets.QVBoxLayout(dialog)
        layout.addWidget(WrappedHint('同一个主体、不同艺术媒介。点击任意样图即选定提示词技能，不会生成图片。',dialog))
        scroll=QtWidgets.QScrollArea(dialog);scroll.setWidgetResizable(True)
        panel=QtWidgets.QWidget();grid=QtWidgets.QGridLayout(panel);grid.setSpacing(10)
        ids=[AUTO_STYLE,*PREVIEW_CELLS]
        for idx,identifier in enumerate(ids):
            button=QtWidgets.QToolButton(panel);button.setObjectName('styleChoice-'+identifier)
            button.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIcon(QtGui.QIcon(preview_pixmap(identifier,160)));button.setIconSize(QtCore.QSize(152,152))
            button.setText(skill_title(identifier).split(' · ')[0]);button.setToolTip(skill_title(identifier)+'\n'+skill_note(identifier))
            button.setCheckable(True);button.setChecked(identifier==self.prompt_skill.currentData())
            button.clicked.connect(lambda _checked=False,sid=identifier:(self.prompt_skill.setCurrentIndex(self.prompt_skill.findData(sid)),dialog.accept()))
            grid.addWidget(button,idx//3,idx%3)
        scroll.setWidget(panel);layout.addWidget(scroll,1)
        dialog.exec()

    def view_skill(self):
        try:
            current=self.prompt_skill.currentData()
            snapshot=load_snapshot(current)
            if snapshot is None:
                self.status.setText('当前不使用SKILL，按通用创新规则处理。');return
            dialog=QtWidgets.QDialog(self);dialog.setWindowTitle(skill_title(current)+' · 文字创新规则');dialog.resize(780,650)
            layout=QtWidgets.QVBoxLayout(dialog);text=QtWidgets.QPlainTextEdit(dialog);text.setReadOnly(True)
            text.setPlainText('\n\n'.join('--- '+name+' ---\n'+body for name,body in snapshot['documents'].items()))
            layout.addWidget(text);dialog.exec()
        except Exception as error:self.status.setText(str(error))

    def update_mode(self):
        instant = self.mode.currentData() == 'instant'
        batch = self.inputs.currentIndex() == 1
        self.reference_label.setText('共用参考图（最多4张）' if batch else '参考图（可选，最多4张）')
        if batch:
            self.generate.setText('批量提交 · 即时' if instant else '批量提交 · Batch')
        else:
            self.generate.setText('生成 · 即时提交' if instant else '生成 · 提交Batch')
        self.mode_note.setText('先文字创新，再生图；两步均按标准价计费。逐张保存，结果不明不自动重发。'
                              if instant else '两步均用Batch优惠价；先改写后生图，可能需要两轮24小时处理窗口。')

    def stop_instant(self):
        active = [j for j in self.selected_jobs() if j['spec'].get('mode', 'batch') == 'instant' and j['status'] in ('ready', 'running', 'submitting', 'planning', 'repairing', 'repair_unknown')]
        if not active:
            return
        try:
            store = Store(self.plugin.context.storage.path)
            for job in active:
                store.request_stop(job['id'])
                if job['id'] in self.plugin.queued_ids:
                    self.plugin.queued_ids = [qid for qid in self.plugin.queued_ids if qid != job['id']]
            label = f'已要求停止所选 {len(active)} 条即时任务的后续图片。' if len(active) > 1 else '已要求停止后续图片。'
            self.status.setText(label + '当前已发送的请求不能保证撤回或退费；返回后仍会保存结果。')
            if not self.plugin.busy(): self.plugin.check(manual=True)
        except Exception as error:
            self.status.setText(str(error))

    def spec(self):
        return {'rewrite_enabled': True, 'rewrite_model': self.rewrite_model.currentText().strip(),
                'auto_safety_repair': self.auto_safety_repair.isChecked(),
                'prompt_skill':self.prompt_skill.currentData(),
                'reference_mode':self.reference_mode.currentData() if self.prompt_skill.currentData()!='none' else 'identity',
                'mode': self.mode.currentData(), 'prompt': self.prompt.toPlainText(), 'count': self.count.value(),
                'innovation': self.innovation.value(), 'size': self.size.currentData(),
                'quality': self.quality.currentData(), 'model': self.model.currentText().strip(),
                'output': self.output.text().strip(),
                'references': [self.references.item(i).data(QtCore.Qt.ItemDataRole.UserRole)
                               for i in range(self.references.count())]}

    def restore_draft(self):
        try:
            store = Store(self.plugin.context.storage.path)
            draft = store.draft()
            if not draft.get('output'):
                last = store.latest_spec()
                if last:
                    settings = {key: value for key, value in last.items() if key not in ('prompt', 'references')}
                    draft = {**settings, **draft, 'output': draft.get('output') or last.get('output', '')}
            self.load_draft(draft)
        except Exception as error:
            self._draft_read_failed = True
            self.status.setText('读取图片翻版设置失败：' + str(error))

    def schedule_draft_save(self, *_args):
        if not self._restoring_batch_rows:
            self.draft_timer.start()

    def draft_state(self):
        return {**self.spec(), 'reference_mode': self.reference_mode.currentData(),
                'input_tab': 'batch' if self.inputs.currentIndex() == 1 else 'single',
                'batch_rows': self.batch_draft_rows()}

    def save_draft(self, draft=None):
        try:
            if self._draft_read_failed:
                raise ValueError('旧草稿尚未能读取，为避免覆盖，请重新打开插件后再试。')
            Store(self.plugin.context.storage.path).draft(self.draft_state() if draft is None else draft)
        except Exception as error:
            self.status.setText('保存图片翻版草稿失败：' + str(error))
            return False
        return True

    def load_draft(self, draft, *, preserve_legacy=False):
        if self.prompt.toPlainText().strip() or not draft:
            return
        self.prompt.setPlainText(str(draft.get('prompt', '')))
        self.auto_safety_repair.setChecked(bool(draft.get('auto_safety_repair', True)))
        profile=draft.get('prompt_skill','none' if preserve_legacy else SKILL_ID)
        index=self.prompt_skill.findData(profile)
        if index>=0:self.prompt_skill.setCurrentIndex(index)
        index=self.reference_mode.findData(draft.get('reference_mode','identity'))
        if index>=0:self.reference_mode.setCurrentIndex(index)
        model = draft.get('rewrite_model') or DEFAULT_REWRITE_MODEL
        self.rewrite_model.setCurrentText(DEFAULT_REWRITE_MODEL if model in RETIRED_REWRITE_MODELS else str(model))
        for key in ('count', 'innovation'):
            if type(draft.get(key)) is int:
                getattr(self, key).setValue(draft[key])
        self.model.setCurrentText(str(draft.get('model') or MODELS[0]))
        for key in ('mode', 'size', 'quality'):
            widget = getattr(self, key); index = widget.findData(draft.get(key, 'batch' if key == 'mode' else None))
            if index >= 0: widget.setCurrentIndex(index)
        self.output.setText(str(draft.get('output', '')))
        for path in draft.get('references', [])[:4]:
            if isinstance(path, str) and path:
                self.add_reference(path)
        if 'batch_rows' in draft:
            self.restore_batch_rows(draft['batch_rows'])
        if draft.get('input_tab') in ('single', 'batch'):
            self.inputs.setCurrentIndex(int(draft['input_tab'] == 'batch'))

    def choose_output(self):
        directory = QtWidgets.QFileDialog.getExistingDirectory(self, '结果保存目录', self.output.text())
        if directory: self.output.setText(directory)

    def set_models(self, models):
        for widget, key in ((self.rewrite_model, 'text'), (self.model, 'image')):
            selected = widget.currentText()
            widget.blockSignals(True)
            widget.clear()
            values = list(dict.fromkeys([selected, *models.get(key, [])]))
            for value in values:
                if value: widget.addItem(value, value)
            widget.setCurrentText(selected); widget.blockSignals(False)

    def add_references(self):
        files, _ = QtWidgets.QFileDialog.getOpenFileNames(self, '添加参考图', '', '图片 (*.png *.jpg *.jpeg *.webp)')
        for path in files:
            if self.references.count() >= 4: break
            if path not in self.spec()['references']: self.add_reference(path)

    def add_reference(self, path):
        item = QtWidgets.QListWidgetItem(QtGui.QIcon(thumbnail(path, QtCore.QSize(90, 90))), Path(path).name)
        item.setData(QtCore.Qt.ItemDataRole.UserRole, path); item.setToolTip(path)
        self.references.addItem(item)

    def pick_recent_references(self):
        rows=recent_reference_items(self.jobs,self.plugin.context.storage.path)
        if not rows:
            self.status.setText('还没有已提交任务的可用参考图；添加并提交一次后就能在这里找回。')
            return []
        dialog=QtWidgets.QDialog(self);dialog.setWindowTitle('最近使用的参考图');dialog.resize(650,440)
        layout=QtWidgets.QVBoxLayout(dialog)
        tip=WrappedHint('选择最近提交使用过的图片。这里直接使用已保存的参考图副本。',dialog)
        tip.setWordWrap(True);layout.addWidget(tip)
        images=QtWidgets.QListWidget(dialog);images.setViewMode(QtWidgets.QListView.ViewMode.IconMode)
        images.setIconSize(QtCore.QSize(110,110));images.setResizeMode(QtWidgets.QListView.ResizeMode.Adjust)
        images.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        for row in rows:
            item=QtWidgets.QListWidgetItem(QtGui.QIcon(thumbnail(row['path'],QtCore.QSize(110,110))),row['name'])
            item.setData(QtCore.Qt.ItemDataRole.UserRole,row['path']);item.setToolTip(row['name'])
            images.addItem(item)
        layout.addWidget(images)
        buttons=QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok|QtWidgets.QDialogButtonBox.StandardButton.Cancel,dialog)
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setText('使用所选')
        buttons.accepted.connect(dialog.accept);buttons.rejected.connect(dialog.reject);layout.addWidget(buttons)
        images.itemDoubleClicked.connect(lambda _item:dialog.accept())
        if dialog.exec()==QtWidgets.QDialog.DialogCode.Accepted:
            return [item.data(QtCore.Qt.ItemDataRole.UserRole) for item in images.selectedItems()]
        return []

    def choose_recent_references(self):
        files = self.pick_recent_references()
        for path in files:
            if self.references.count() >= 4:
                break
            if path not in self.spec()['references']:
                self.add_reference(path)
        if files:
            self.preview(files[0])

    def reference_menu(self, position):
        menu = QtWidgets.QMenu(self)
        action = menu.addAction('移除所选参考图')
        if menu.exec(self.references.mapToGlobal(position)) == action:
            for item in self.references.selectedItems(): self.references.takeItem(self.references.row(item))

    def preview(self, path):
        self.preview_path = str(path or '')
        self.image.set_image(self.preview_path)

    def generate_clicked(self):
        self.commit_batch_editor()
        self.draft_timer.stop()
        draft = self.draft_state()
        if not self.save_draft(draft):
            return
        try:
            batch = self.inputs.currentIndex() == 1
            specs = self.batch_specs() if batch else [validate_spec(self.spec())]
            spec = specs[0]
            if not Path(spec['output']).is_absolute() or not Path(spec['output']).is_dir():
                raise ValueError('请先选择有效的结果保存目录。')
            try:
                self.plugin.submission_credential()
            except (OSError, RuntimeError, ValueError) as error:
                self.status.setText(f'未提交：{error} 草稿已保存。')
                return
            count = sum(item['count'] for item in specs)
            overview = (f'提交 {len(specs)} 条提示词，共生成 {count} 张。\n' if batch else f'生成 {count} 张，')
            if batch:
                with_refs = sum(bool(item['references']) for item in specs)
                reference_summary = f'{with_refs}/{len(specs)} 条任务使用参考图（按每行设置上传给OpenAI）。'
            else:
                reference_summary = f'参考图：{len(spec["references"])} 张（会上传给OpenAI）。'
            answer = QtWidgets.QMessageBox.question(self, '提交付费图片批次',
                overview + f'创新程度 {spec["innovation"]}，{self.quality.currentText()}质量。\n'
                f'模型：{spec["model"]}\n{reference_summary}\n' +
                ('SKILL：'+skill_title(spec['prompt_skill'])+'；有图时文字模型也会读取缩略图，产生图片输入费用。\n' if spec['prompt_skill']!='none' else '') +
                f'先用 {spec["rewrite_model"]} 创新提示词（另有文字费用），完成并校验后才生图。\n' +
                ('已启用审核失败自动合规修正：每张最多一次，产生额外文字和生图费用；不保证审核通过。\n' if spec['auto_safety_repair'] else '') +
                ('即时生成：使用普通API标准价格，不享受Batch折扣。逐张提交，按实际用量计费。确认提交？'
                 if spec['mode'] == 'instant' else '两步使用Batch优惠价，可能需要两轮24小时处理窗口。确认提交？'),
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No)
            if answer == QtWidgets.QMessageBox.StandardButton.Yes:
                if batch:
                    if self.plugin.submit_many(specs, draft_after={**draft, 'batch_rows': []}):
                        self.restore_batch_rows([])
                        self.draft_timer.stop()
                    else:
                        self.status.setText('未提交。批量草稿已保存。')
                elif self.plugin.submit(spec):
                    self.draft_timer.stop()
                    if not self.plugin.queued_ids:
                        self.status.setText('已保存任务，正在提交。关闭此窗口不取消。')
        except Exception as error:
            self.status.setText(str(error))

    def selected_jobs(self):
        selection = self.history.selectionModel()
        if selection is None:
            return []
        rows = sorted({index.row() for index in selection.selectedRows()})
        return [self.jobs[row] for row in rows if 0 <= row < len(self.jobs)]

    def selected_job(self):
        jobs = self.selected_jobs()
        row = self.history.currentRow()
        if 0 <= row < len(self.jobs) and self.jobs[row] in jobs:
            return self.jobs[row]
        return jobs[0] if jobs else None

    def _cancellable_jobs(self, jobs):
        return [j for j in jobs if j['status'] not in ('done', 'partial', 'failed', 'cancelled')]

    def _removable_jobs(self, jobs):
        return [j for j in jobs if j['status'] in ('done', 'partial', 'failed', 'cancelled')]

    def select_all_cancellable(self):
        model = self.history.model()
        selection = self.history.selectionModel()
        if model is None or selection is None:
            return
        item_selection = QtCore.QItemSelection()
        count = 0
        for row, job in enumerate(self.jobs):
            if job['status'] not in ('done', 'partial', 'failed', 'cancelled'):
                idx = model.index(row, 0)
                item_selection.select(idx, idx)
                count += 1
        selection.clearSelection()
        if not item_selection.isEmpty():
            flags = QtCore.QItemSelectionModel.SelectionFlag.Select | QtCore.QItemSelectionModel.SelectionFlag.Rows
            selection.select(item_selection, flags)
            self.status.setText(f'已选中全部 {count} 条可取消任务，可直接点「取消所选」或右键批量取消。')
        else:
            self.status.setText('当前没有可取消的活动任务。')

    def cancel_selected_jobs(self, jobs=None):
        targets = self._cancellable_jobs(self.selected_jobs() if jobs is None else jobs)
        if not targets:
            self.status.setText('所选任务中没有可取消的活动任务。')
            return
        instant_jobs = [j for j in targets if j['spec'].get('mode', 'batch') == 'instant']
        batch_jobs = [j for j in targets if j['spec'].get('mode', 'batch') != 'instant']
        if self.plugin.busy():
            if instant_jobs and not batch_jobs:
                self.stop_instant()
                return
            self.status.setText('当前有后台操作正在执行，请稍候片刻后再批量取消云端 Batch 任务（即时任务可先点「停止后续图片」）。')
            return
        parts = []
        if batch_jobs: parts.append(f'{len(batch_jobs)} 条云端 Batch')
        if instant_jobs: parts.append(f'{len(instant_jobs)} 条即时任务')
        detail = '、'.join(parts)
        message = (f'确认批量取消所选 {len(targets)} 条任务（{detail}）？\n'
                   '尚未提交云端的任务会直接取消；已提交的云端 Batch 会发出取消请求（已执行的图片仍可能计费并继续收取）；'
                   '即时任务将停止后续图片。')
        if QtWidgets.QMessageBox.question(self, '确认批量取消任务', message,
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            target_ids = [j['id'] for j in targets]
            self.plugin.queued_ids = [qid for qid in self.plugin.queued_ids if qid not in target_ids]
            if self.plugin.launch('cancel', ids=target_ids):
                self.status.setText(f'正在批量取消 {len(targets)} 条任务…')
        except Exception as error:
            self.status.setText(str(error))

    def delete_selected_jobs(self, jobs=None):
        if self.plugin.busy():
            self.status.setText('当前有后台操作正在执行，请稍候再删除记录。')
            return
        targets = self._removable_jobs(self.selected_jobs() if jobs is None else jobs)
        if not targets:
            self.status.setText('所选任务中没有可删除的已结束记录（活动任务请先取消）。')
            return
        message = f'确认删除所选 {len(targets)} 条本地任务记录？\n所有已保存的图片及参考图均会保留。'
        if QtWidgets.QMessageBox.question(self, '确认批量删除记录', message,
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            if self.plugin.launch('delete', ids=[j['id'] for j in targets]):
                self.status.setText(f'正在删除 {len(targets)} 条本地记录…')
        except Exception as error:
            self.status.setText(str(error))

    def complete_missing(self, *, all_jobs=True, jobs=None):
        if self.plugin.busy():
            return
        if jobs is not None:
            pool = jobs
        elif all_jobs:
            pool = self.jobs
        else:
            pool = self.selected_jobs()
        targets = completion_targets(pool)
        if not targets:
            self.status.setText('没有可重试的明确失败项。提交待核对或收取异常可先点「检查并收取结果」。')
            return
        count = sum(len(target.get('item_ids', ())) for target in targets)
        planning = sum('planning_chunks' in target for target in targets)
        planning_note = f'其中 {planning} 条将从失败的提示词创新阶段继续。\n' if planning else ''
        if planning:
            planning_note += f'使用已停用 gpt-5-mini 的失败任务将改用 {DEFAULT_REWRITE_MODEL}。\n'
        message = (f'重试 {len(targets)} 条任务，共 {count} 张明确失败的图片。\n' + planning_note +
                   '只处理这些失败项；已成功图片、模型、参考图和原账号保持不变。\n' +
                   ('审核拦截项先自动删减不合规描写，再重试生图。无法仅靠删减修正的项目会自动结束。每张最多修正一次，会产生额外文字和生图费用。\n'
                    if self.auto_safety_repair.isChecked() else '自动合规修正已关闭，将原样重试失败项。\n') +
                   '按各任务原来的即时或 Batch 方式提交，会产生新增费用。\n'
                   '正在运行、提交结果不明、尚待收取的批次均跳过；不会无限自动重试。\n确认提交？')
        if QtWidgets.QMessageBox.question(self, '确认付费重试失败项', message,
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.No) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            if self.plugin.launch('complete', targets=targets, repair_moderation=self.auto_safety_repair.isChecked()):
                self.status.setText(f'正在处理 {len(targets)} 条任务的重试申请。')
        except Exception as error:
            self.status.setText(str(error))

    def update_completion_controls(self):
        targets = completion_targets(self.jobs)
        count = sum(len(target.get('item_ids', ())) for target in targets)
        suffix = f'（{len(targets)} 条／{count} 张）' if targets else ''
        self.complete_button.setText(f'重试全部失败{suffix}…')
        self.complete_button.setEnabled(not self.operation_busy and bool(targets))
        self.complete_button.setToolTip('确认一次，重试历史记录中符合条件的即时、Batch 和提示词创新失败项。')

    def refresh(self, jobs, message, busy):
        self.operation_busy = busy
        selected_ids = {j['id'] for j in self.selected_jobs()}
        primary = self.selected_job()
        primary_id = primary['id'] if primary else None
        self.jobs = jobs
        header = self.history.horizontalHeader()
        self.history.setUpdatesEnabled(False)
        self.history.blockSignals(True)
        try:
            for column in (0, 2, 3, 4):
                header.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeMode.Interactive)
            self.history.setRowCount(len(jobs))
            restore_rows = []
            primary_row = -1
            for row, job in enumerate(jobs):
                done, failed, counts = summary(job)
                cloud = counts.get('completed', 0)
                status = LABELS.get(job['status'], job['status'])
                mode = '即时' if job['spec'].get('mode', 'batch') == 'instant' else 'Batch'
                text = f'{mode} · {status} · 已收取 {done}/{len(job["items"])}'
                target = completion_target(job)
                if target:
                    text += f' · 可补全 {len(target["item_ids"])} 张' if 'item_ids' in target else ' · 可重试提示词创新'
                exhausted = 0 if repair_active(job) else sum(i['status'] == 'failed' and moderation_blocked(i) and bool(i.get('safety_repair')) for i in job['items'])
                if exhausted: text += f' · 审核后未生成 {exhausted} 张'
                if job.get('planning') and job['planning']['state'] != 'done':
                    planned = sum(len(c['indices']) for c in job['planning']['chunks'] if c['state'] == 'done')
                    text += f' · 创意方案 {planned}/{len(job["items"])}'
                if mode == 'Batch' and job['status'] in ('running', 'cancelling'): text += f' · 云端完成 {cloud}'
                values = [time.strftime('%m-%d %H:%M', time.localtime(job['created'])),
                          job['spec']['prompt'].replace('\n', ' ')[:120], text,
                          str(job['spec']['innovation']), job['spec']['model'].removeprefix('gpt-image-')]
                detail = job.get('error') or '\n'.join(i['error'] for i in job['items'] if i.get('error'))[:2500]
                for column, value in enumerate(values):
                    item = QtWidgets.QTableWidgetItem(value)
                    note = '继续等待不会自动补全。点击「重试全部失败」可一次提交可重试的任务。\n' if column == 2 and target else ''
                    item.setToolTip(note + (detail or value)); self.history.setItem(row, column, item)
                if job['id'] in selected_ids:
                    restore_rows.append(row)
                if job['id'] == primary_id:
                    primary_row = row
            self.history.clearSelection()
            if restore_rows:
                model = self.history.model()
                selection = self.history.selectionModel()
                item_selection = QtCore.QItemSelection()
                for row in restore_rows:
                    idx = model.index(row, 0)
                    item_selection.select(idx, idx)
                flags = QtCore.QItemSelectionModel.SelectionFlag.Select | QtCore.QItemSelectionModel.SelectionFlag.Rows
                selection.select(item_selection, flags)
                focus_row = primary_row if primary_row >= 0 else restore_rows[0]
                selection.setCurrentIndex(model.index(focus_row, 0), QtCore.QItemSelectionModel.SelectionFlag.NoUpdate)
            elif not selected_ids and jobs:
                self.history.selectRow(0)
            for column in (0, 2, 3, 4):
                self.history.resizeColumnToContents(column)
        finally:
            self.history.blockSignals(False)
            self.history.setUpdatesEnabled(True)
        self.generate.setEnabled(not self.plugin.stopping); self.check.setEnabled(not busy)
        self.refresh_models.setEnabled(not busy)
        self.status.setText(message)
        self.show_results()

    def show_results(self):
        self.update_completion_controls()
        selected = self.selected_jobs()
        active_instant = [j for j in selected if j['spec'].get('mode', 'batch') == 'instant' and j['status'] in ('ready', 'running', 'submitting', 'planning', 'repairing', 'repair_unknown')]
        cancellable = self._cancellable_jobs(selected)
        self.stop_button.setText(f'停止后续图片（{len(active_instant)}）' if len(active_instant) > 1 else '停止后续图片')
        self.stop_button.setEnabled(bool(active_instant))
        self.cancel_button.setText(f'取消所选（{len(cancellable)}）…' if len(cancellable) > 1 else '取消所选…')
        can_cancel_now = bool(cancellable) and (not self.operation_busy or len(active_instant) == len(cancellable))
        self.cancel_button.setEnabled(can_cancel_now)
        job = self.selected_job(); self.results.clear()
        self.results.setVisible(False)
        if not job: return
        for result in job['items']:
            if result['status'] == 'done':
                item = QtWidgets.QListWidgetItem(f'{result["index"] + 1:04d}.png')
                item.setData(QtCore.Qt.ItemDataRole.UserRole, result['path']); self.results.addItem(item)
        self.results.setVisible(self.results.count()>0)
        if self.results.count() and self.preview_path not in [self.results.item(i).data(QtCore.Qt.ItemDataRole.UserRole)
                                                            for i in range(self.results.count())]:
            self.preview(self.results.item(0).data(QtCore.Qt.ItemDataRole.UserRole))

    def history_menu(self, position):
        row = self.history.rowAt(position.y())
        selected_rows = {index.row() for index in self.history.selectionModel().selectedRows()}
        if row >= 0 and row not in selected_rows:
            self.history.selectRow(row)
        jobs = self.selected_jobs()
        if not jobs: return
        if len(jobs) > 1:
            menu = QtWidgets.QMenu(self)
            cancellable = self._cancellable_jobs(jobs)
            removable = self._removable_jobs(jobs)
            retryable = completion_targets(jobs)
            all_cancellable = self._cancellable_jobs(self.jobs)
            batch_cancel = menu.addAction(f'批量取消所选任务（{len(cancellable)} 条）…')
            batch_cancel.setEnabled(bool(cancellable) and not self.plugin.busy())
            batch_retry = menu.addAction(f'批量补全／重试所选失败任务（{len(retryable)} 条）…')
            batch_retry.setEnabled(bool(retryable) and not self.plugin.busy())
            batch_remove = menu.addAction(f'批量删除所选记录（{len(removable)} 条，保留图片）…')
            batch_remove.setEnabled(bool(removable) and not self.plugin.busy())
            menu.addSeparator()
            select_active = menu.addAction(f'选中全部可取消任务（{len(all_cancellable)} 条）')
            select_active.setEnabled(bool(all_cancellable))
            chosen = menu.exec(self.history.viewport().mapToGlobal(position))
            if chosen == batch_cancel:
                self.cancel_selected_jobs(jobs)
            elif chosen == batch_retry:
                self.complete_missing(all_jobs=False, jobs=jobs)
            elif chosen == batch_remove:
                self.delete_selected_jobs(jobs)
            elif chosen == select_active:
                self.select_all_cancellable()
            return
        job = jobs[0]
        menu = QtWidgets.QMenu(self)
        inspect = menu.addAction('查看提示词与错误详情')
        folder = menu.addAction('打开结果目录')
        reuse = menu.addAction('用这套参数再做一批…')
        menu.addSeparator()
        instant = job['spec'].get('mode', 'batch') == 'instant'
        retry = menu.addAction('继续未提交／重试失败图片…' if instant else '补全当前Batch缺失图片…')
        retry.setEnabled((job['status'] in ('partial', 'failed', 'cancelled', 'paused', 'unknown') if instant
                          else bool(completion_target(job))) and not self.plugin.busy())
        resume = menu.addAction('仅继续尚未提交的图片…') if instant else None
        uncertain = menu.addAction('确认重试未确认图片（可能重复计费）…') if instant else None
        if instant:
            resume.setEnabled(any(i['status'] == 'pending' for i in job['items']) and not self.plugin.busy())
            uncertain.setEnabled(any(i['status'] == 'unknown' for i in job['items']) and not self.plugin.busy())
        cancel = menu.addAction('停止后续图片…' if instant else '取消云端批次…')
        cancel.setEnabled(job['status'] not in ('done', 'partial', 'failed', 'cancelled') and not self.plugin.busy())
        remove = menu.addAction('删除记录（保留图片）…')
        remove.setEnabled(job['status'] in ('done', 'partial', 'failed', 'cancelled') and not self.plugin.busy())
        bind = menu.addAction('关联控制台批次ID（提交不明时备用）…')
        bind.setEnabled(not instant and job['status'] in ('unknown', 'submitting', 'planning_unknown') and not self.plugin.busy())
        planning_retry = menu.addAction('重试失败／未确认的提示词创新…')
        planning_retry.setEnabled(job.get('planning', {}).get('state') in ('failed', 'unknown')
                                  and not job['attempts'] and not self.plugin.busy())
        all_cancellable = self._cancellable_jobs(self.jobs)
        select_active = None
        if len(all_cancellable) > 1:
            menu.addSeparator()
            select_active = menu.addAction(f'选中全部可取消任务（{len(all_cancellable)} 条）')
        chosen = menu.exec(self.history.viewport().mapToGlobal(position))
        try:
            if chosen == select_active and select_active is not None:
                self.select_all_cancellable()
            elif chosen == folder: QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(job['output']))
            elif chosen == inspect:
                dialog = QtWidgets.QDialog(self); dialog.setWindowTitle('图片批次详情'); dialog.resize(750, 600)
                layout = QtWidgets.QVBoxLayout(dialog); text = QtWidgets.QPlainTextEdit(dialog); text.setReadOnly(True)
                content = ['原始提示词：', job['spec']['prompt'], '\n批次：', *[a.get('batch_id') or a['state'] for a in job['attempts']],
                           '\n最近提示：', job.get('error', '')]
                if job.get('skill'):content += ['\nSKILL快照：',job['skill']['id'],job['skill']['version'],job['skill']['sha256']]
                import json
                content += [f'\n{i["index"] + 1:04d} · {i["status"]}\n{i["prompt"]}\n{i["error"]}\n'
                            + json.dumps({'审核修正': i.get('safety_repair'), '历史错误': i.get('failure_history', [])}, ensure_ascii=False, indent=2)
                            for i in job['items']]
                text.setPlainText('\n'.join(content)); layout.addWidget(text); dialog.exec()
            elif chosen == reuse:
                self.inputs.setCurrentIndex(0)
                self.prompt.clear(); self.references.clear(); self.load_draft(job['spec'],preserve_legacy=True)
                # Prefer persistent snapshots when original reference files moved.
                self.references.clear()
                for ref in job['references']:
                    self.add_reference(str(self.plugin.context.storage.path / job['id'] / 'references' / ref['file']))
            elif chosen == bind:
                identifier, accepted = QtWidgets.QInputDialog.getText(self, '关联已存在批次',
                    '从OpenAI控制台复制本次batch_开头的ID。只关联身份匹配的原批次，不重新生成：')
                if accepted and identifier.strip():
                    self.plugin.launch('bind', id=job['id'], batch_id=identifier.strip())
            elif chosen == planning_retry:
                if QtWidgets.QMessageBox.question(self, '重试提示词创新',
                    '仅重试未完成／失败的文字改写，已接受方案保留。'
                    f'已停用的 gpt-5-mini 将更换为 {DEFAULT_REWRITE_MODEL}。'
                    '未确认的文字请求可能已计费，重试可能产生额外文字费用。继续？',
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No) == QtWidgets.QMessageBox.StandardButton.Yes:
                    self.plugin.launch('retry_planning', id=job['id'])
            elif chosen == retry and not instant:
                self.complete_missing(all_jobs=False)
            elif chosen is not None and chosen in (retry, cancel, remove, resume, uncertain):
                action = {retry: 'retry', cancel: 'cancel', remove: 'delete', resume: 'resume', uncertain: 'retry_unknown'}[chosen]
                message = {'retry': ('按标准价继续未提交和已明确失败的图片；未确认请求不重发，已成功图片不重做。' if instant
                                     else '仅重新生成失败图片，会产生新的Batch费用；已成功图片不会重做。'),
                           'resume': '仅提交尚未发送的图片，按标准价计费；已完成和结果未确认的请求都不重发。',
                           'retry_unknown': '警告：未确认的请求可能已在云端成功并计费。继续会重新生成这些图片，可能重复计费；也会继续未提交／失败项。确认承担这笔费用？',
                           'cancel': ('停止后续图片，当前已发送请求不能保证撤回或退费，返回后仍保存。' if instant
                                      else '请求取消剩余云端生成。已执行的图片仍可能计费并会继续收取；取消可能需要数分钟。'),
                           'delete': '删除本地任务记录，但保留所有已保存图片及参考图。'}[action]
                if QtWidgets.QMessageBox.question(self, '确认操作', message,
                    QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                    QtWidgets.QMessageBox.StandardButton.No) == QtWidgets.QMessageBox.StandardButton.Yes:
                    self.plugin.launch(action, id=job['id'])
        except Exception as error:
            self.status.setText(str(error))

    def closeEvent(self, event):
        self.commit_batch_editor()
        self.draft_timer.stop()
        self.save_draft()
        event.accept()
