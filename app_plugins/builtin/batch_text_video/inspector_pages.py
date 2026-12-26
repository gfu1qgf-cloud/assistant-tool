"""Arrange the existing bound editors by user task, with a fixed tab bar."""
from qt_compat import QtCore, QtWidgets
from .property_sections import PropertySection

SEARCH_ALIASES = {'底色': '白底 底板 背景框', '启用随机字号': '随机大小 大字小字',
                  '边缘渐隐': '裁切渐变 羽化', '素材不足时循环；关闭则播完隐藏': '重复播放'}


def detach(widget):
    parent = widget.parentWidget()
    if parent is None or parent.layout() is None:
        return
    layout = parent.layout()
    if isinstance(layout, QtWidgets.QFormLayout) and layout.getWidgetPosition(widget)[0] != -1:
        layout.takeRow(widget)
    else:
        layout.removeWidget(widget)


def transfer_rows(source, target, widgets, *, at=None):
    for widget in widgets:
        row = source.takeRow(widget)
        if not row.fieldItem:
            continue
        index = target.rowCount() if at is None else at
        if row.labelItem:
            target.insertRow(index, row.labelItem.widget(), widget)
        else:
            target.insertRow(index, widget)
        if at is not None:
            at += 1


def form_widget():
    widget = QtWidgets.QWidget()
    form = QtWidgets.QFormLayout(widget)
    form.setContentsMargins(0, 0, 0, 0)
    form.setRowWrapPolicy(QtWidgets.QFormLayout.RowWrapPolicy.WrapLongRows)
    form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    return widget, form


def text_appearance(editor, *, caption=False):
    # The same controls and signals now sit beside the font section.
    sections = ('outline', 'shadow', 'text_depth', 'background') if caption else ('outline', 'shadow', 'background')
    for name in sections:
        section = editor.style_sections.sections[name]
        detach(section)
        editor.style_sections.body.addWidget(section)
    editor.style_sections.sections['font'].set_expanded(False)
    if not caption:
        from .property_pairs import pair_form_fields
        form = editor.style_sections.sections['background'].content.layout()
        for title, directions in (('横向扩展', (('left','左'), ('right','右'))),
                                  ('纵向扩展', (('top','上'), ('bottom','下')))):
            pair_form_fields(form, title,
                [(key, label, editor.controls['background_extra_' + key]) for key, label in directions])
    return editor


class InspectorPages(QtWidgets.QWidget):
    def __init__(self, groups, *, tools=(), parent=None):
        super().__init__(parent)
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)
        toolbar = QtWidgets.QHBoxLayout()
        self.search = QtWidgets.QLineEdit()
        self.search.setProperty('workspaceField', 'search')
        self.search.setPlaceholderText('搜索当前控件参数…')
        self.search.setClearButtonEnabled(True)
        toolbar.addWidget(self.search, 1)
        for button in tools:
            detach(button)
            toolbar.addWidget(button)
        root.addLayout(toolbar)
        self.results = QtWidgets.QListWidget()
        self.results.setMaximumHeight(164)
        self.results.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.results.hide()
        root.addWidget(self.results)
        self.tabs = QtWidgets.QTabBar()
        self.tabs.setDocumentMode(True)
        self.tabs.setProperty('workspaceTabs', 'compact')
        self.tabs.setExpanding(False)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setElideMode(QtCore.Qt.TextElideMode.ElideNone)
        root.addWidget(self.tabs)
        self.stack = QtWidgets.QStackedWidget()
        root.addWidget(self.stack, 1)
        for title, widgets in groups:
            self.tabs.addTab(title)
            scroll = QtWidgets.QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            scroll.setMinimumSize(0, 120)
            page = QtWidgets.QWidget()
            page.setObjectName('workspaceInspectorPage')
            page.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
            page.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
            form = QtWidgets.QVBoxLayout(page)
            form.setContentsMargins(4, 8, 4, 4)
            form.setSpacing(7)
            form.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
            for widget in widgets:
                detach(widget)
                form.addWidget(widget)
                widget.show()
            scroll.setWidget(page)
            self.stack.addWidget(scroll)
        self.tabs.currentChanged.connect(self.stack.setCurrentIndex)
        self.tabs.setCurrentIndex(0)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Expanding)

        self.matches = {}
        self.search.textChanged.connect(self.index_parameters)
        self.search.returnPressed.connect(self.activate_result)
        self.search.installEventFilter(self)
        self.results.installEventFilter(self)
        self.results.itemClicked.connect(lambda item: self.locate_match(item.text()))
        self.results.itemActivated.connect(lambda item: self.locate_match(item.text()))
        self.flash = None
        self.pending = None
        self.reveal_timer = QtCore.QTimer(self)
        self.reveal_timer.setSingleShot(True)
        self.reveal_timer.timeout.connect(self.finish_reveal)

    def page_index(self, widget):
        for index in range(self.stack.count()):
            if self.stack.widget(index).isAncestorOf(widget):
                return index
        return -1

    def show_widget(self, widget):
        index = self.page_index(widget)
        if index >= 0:
            self.tabs.setCurrentIndex(index)
            return self.stack.widget(index)
        return None

    def reset_search(self):
        self.reveal_timer.stop()
        self.pending = None
        self.search.clear()
        self.results.clear()
        self.results.hide()
        self.matches.clear()

    def eventFilter(self, watched, event):
        if event.type() == QtCore.QEvent.Type.KeyPress and self.results.isVisible():
            if event.key() == QtCore.Qt.Key.Key_Escape:
                self.search.clear()
                self.search.setFocus()
                return True
            if watched is self.search and event.key() in (QtCore.Qt.Key.Key_Down, QtCore.Qt.Key.Key_Up):
                direction = 1 if event.key() == QtCore.Qt.Key.Key_Down else -1
                index = self.results.currentRow() + direction
                self.results.setCurrentRow(max(0, min(self.results.count() - 1, index)))
                return True
        return super().eventFilter(watched, event)

    def activate_result(self):
        item = self.results.currentItem()
        if item is not None:
            self.locate_match(item.text())

    def reveal(self, widget, *, focus=False):
        scroll = self.show_widget(widget)
        if scroll is None:
            return
        parent = widget
        while parent is not scroll and parent is not None:
            if isinstance(parent, PropertySection):
                parent.set_expanded(True)
            parent = parent.parentWidget()

        self.pending = (widget, scroll, focus)
        self.reveal_timer.start(0)

    def finish_reveal(self):
        if self.pending is None:
            return
        widget, scroll, focus = self.pending
        self.pending = None
        if not widget.isVisibleTo(scroll) or scroll is not self.stack.currentWidget():
            return
        scroll.ensureWidgetVisible(widget, 14, 28)
        if focus and self.isVisible():
            from .caption_parameter_window import ParameterFlash
            widget.setFocus(QtCore.Qt.FocusReason.OtherFocusReason)
            if self.flash is not None:
                try: self.flash.stop()
                except RuntimeError: pass  # The previous animation already ended.
            self.flash = ParameterFlash(widget)

    def index_parameters(self, query):
        self.matches.clear()
        self.results.clear()
        query = query.strip().casefold()
        if not query:
            self.results.hide()
            return
        for index in range(self.stack.count()):
            page = self.stack.widget(index).widget()
            title = self.tabs.tabText(index)
            entries = []
            entries.extend((item.toggle.text(), item) for item in page.findChildren(PropertySection))
            entries.extend((item.text(), item) for item in page.findChildren(QtWidgets.QCheckBox) if item.text())
            if title == '预设':
                entries.extend((item.text(), item) for item in page.findChildren(QtWidgets.QPushButton))
            for label in page.findChildren(QtWidgets.QLabel):
                target = label.buddy()
                form = label.parentWidget().layout()
                if target is None and isinstance(form, QtWidgets.QFormLayout):
                    row, role = form.getWidgetPosition(label)
                    if row >= 0 and role == QtWidgets.QFormLayout.ItemRole.LabelRole:
                        field = form.itemAt(row, QtWidgets.QFormLayout.ItemRole.FieldRole)
                        target = field.widget() if field is not None else None
                if target is not None and not label.isHidden():
                    entries.append((label.text(), target))
            for label, target in entries:
                if not label or target.isHidden():
                    continue
                group = title
                parent = target.parentWidget()
                while parent is not None and parent is not page:
                    if isinstance(parent, PropertySection):
                        group += ' / ' + parent.toggle.text()
                        break
                    parent = parent.parentWidget()
                name = f'{label}  ·  {group}'
                searchable = name + ' ' + SEARCH_ALIASES.get(label, '')
                if all(word in searchable.casefold() for word in query.split()):
                    self.matches.setdefault(name, target)
        self.results.addItems(list(self.matches))
        if self.results.count():
            self.results.setCurrentRow(0)
            self.results.setFixedHeight(min(164, self.results.sizeHintForRow(0) * self.results.count() + 4))
        else:
            self.results.addItem('没有匹配参数')
            self.results.item(0).setFlags(QtCore.Qt.ItemFlag.NoItemFlags)
            self.results.setFixedHeight(self.results.sizeHintForRow(0) + 4)
        self.results.show()

    def locate_match(self, label):
        target = self.matches.get(label)
        if target is not None:
            self.reset_search()
            self.reveal(target, focus=True)


def install_pages(panel, kind):
    if not panel.flat_sources:
        return
    tools = ()
    presets = []
    if kind in {'title', 'body', 'text'}:
        presets = [panel.text_properties.font_presets]
        position = [panel.geometry_editor]
        if 'text_wrap' in panel.sections:
            position.append(panel.sections['text_wrap'])
        groups = [('内容', [panel.content_editor]), ('变换', position),
                  ('外观', [text_appearance(panel.text_properties)]),
                  ('动画', [panel.timing_editor, panel.sections['scroll']])]
    elif kind == 'caption':
        cp = panel.caption_properties
        base = panel.sections['basic']
        base.toggle.setText('字幕来源与时间戳')
        tools = (cp.parameter_button,)
        fields = cp.controls
        cp.preset_page, preset_form = form_widget()
        transfer_rows(cp.forms['caption'], preset_form, (fields['caption_preset'], cp.preset_actions))
        cp.forms['presets'] = preset_form
        preset_form.labelForField(fields['caption_preset']).setText('字幕预设')
        presets = [cp.preset_page]
        if 'rotation' in panel.sections:
            presets.append(panel.sections['rotation'])
        rhythm = cp.forms['caption_layout']
        transfer_rows(cp.forms['caption'], rhythm, (fields['caption_display_mode'], cp.display_note), at=0)
        clip, clip_form = form_widget()
        transfer_rows(cp.forms['timing'], clip_form, (fields['caption_clip_axis'], fields['caption_clip_feather']))
        cp.forms['clip'] = clip_form
        appearance = text_appearance(panel.text_properties, caption=True)
        cp.rhythm_section.toggle.setText('字幕显示与换行')
        cp.rhythm_section.set_expanded(True)
        cp.follow_section.set_expanded(True)
        content = [panel.content_editor, base] if hasattr(panel, 'content_editor') else [base]
        if panel.mode == 'variant':
            base.toggle.setText('名称与不透明度')
        groups = [('内容', content)]
        animation = [cp.follow_section, panel.sections['caption']]
        if panel.mode != 'variant':
            groups.append(('变换', [panel.geometry_editor]))
            animation.insert(0, panel.timing_editor)
        groups.extend([('字幕', [cp.rhythm_section, clip]), ('外观', [appearance]), ('动画', animation)])
    elif kind == 'image':
        visual = panel.visual_properties
        presets = [visual.edge_preset]
        playback, form = form_widget()
        keys = ('media_loop', 'media_loop_transition', 'media_loop_fade', 'media_audio_enabled', 'media_audio_volume')
        transfer_rows(visual.basic_form, form, [visual.controls[key] for key in keys] +
                      [visual.loop_region_button, visual.loop_region_note])
        visual.hide()
        panel.sections['visual'].set_expanded(True)
        groups = [('内容', [panel.content_editor, playback]), ('变换', [panel.geometry_editor]),
                  ('画面', [visual.basic_form.parentWidget()]), ('抠像', [panel.sections['visual']]),
                  ('动画', [panel.timing_editor, panel.sections['animation'], panel.sections['appearance']])]
    elif kind == 'background':
        source, = [panel.body.itemAt(index).widget() for index in range(panel.body.count())
                   if isinstance(panel.body.itemAt(index).widget(), QtWidgets.QLabel)]
        panel.visual_properties.hide()
        groups = [('内容', [source]), ('动画', [panel.timing_editor, panel.sections['animation']])]
    elif kind == 'watermark':
        editor = panel.watermark_properties
        presets = [editor.text_style.font_presets]
        groups = [('内容', [editor.content_group]), ('变换', [editor.position_group]),
                  ('外观', [text_appearance(editor.text_style)]), ('动画', [panel.timing_editor])]
        detach(editor)
        panel.body.addWidget(editor.corner_group)
        panel.targets['watermark'] = editor.content_group
        editor.hide()
    elif kind == 'audio_visualizer':
        form = panel.audio_visualizer_properties
        groups = [('内容', [form.source_widget]), ('变换', [panel.geometry_editor]),
                  ('外观', [form.appearance_widget]), ('动画', [panel.timing_editor])]
    else:
        groups = [('内容', [panel.node_effect_properties]), ('动画', [panel.timing_editor])]

    if presets:
        groups.insert(1, ('预设', presets))
    panel.pages = InspectorPages(groups, tools=tools, parent=panel)
    panel.body.addWidget(panel.pages, 1)
    if kind == 'background':
        panel.pages.show_widget(panel.sections['animation'])
