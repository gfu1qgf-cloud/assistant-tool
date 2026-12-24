"""Wrap-friendly, model-aware inspector for the speech compute node."""
from functools import partial
from pathlib import Path

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from PYUI.node_input_bindings import lock_wired_parameter
from model.AudioSettings import normalize_audio_settings
from .speech_workflow import CLASSIC, DEFAULTS, EDGE_VOICES, ID, MODELS, PARAMETERS, V4


class SpeechInspector(QtWidgets.QWidget):
    def __init__(self, context, params, changed, parent):
        super().__init__(parent)
        self.values = {**DEFAULTS, **params}
        self.changed = changed
        self.rows, self.controls = {}, {}
        self.parameter_sources = getattr(parent, 'workflow_parameter_sources', {})
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.tag_button = QtWidgets.QPushButton('插入表演标签…', self)
        menu = QtWidgets.QMenu(self.tag_button)
        for name, tag in (('低语', '[whispers]'), ('提高声音', '[shouts]'), ('笑', '[laughs]'),
                          ('叹气', '[sighs]'), ('好奇', '[curious]')):
            menu.addAction(name + ' ' + tag, partial(self.insert_tag, tag))
        self.tag_button.setMenu(menu)
        self.hint = self.note('')
        self.advanced = QtWidgets.QToolButton(self)
        self.advanced.setCheckable(True)
        self.advanced.setText('更多设置')
        self.advanced.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced.toggled.connect(self.refresh)
        voices = self.saved_voices(context)
        self._advanced_parameters = []
        self._advanced_rows = QtWidgets.QVBoxLayout()
        advanced_parameter = False
        for parameter in PARAMETERS:
            key = parameter.key
            if key == 'language':
                outer.addWidget(self.advanced)
                outer.addLayout(self._advanced_rows)
                advanced_parameter = True
            elif key == 'edge_voice':
                advanced_parameter = False
            if advanced_parameter:
                self._advanced_parameters.append(parameter)
                continue
            self.add_parameter_row(outer, parameter, voices)
            if key == 'text':
                outer.addWidget(self.tag_button, alignment=QtCore.Qt.AlignmentFlag.AlignLeft)
            if key == 'model':
                outer.addWidget(self.hint)
        self.tag_button.setEnabled(not self.is_linked('text'))
        self.refresh()

    def add_parameter_row(self, target, parameter, voices=()):
        key = parameter.key
        row = QtWidgets.QWidget(self)
        box = QtWidgets.QVBoxLayout(row)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        label = self.note(parameter.title, row)
        control = self.make_control(parameter, voices, row)
        label.setBuddy(control)
        box.addWidget(label)
        if parameter.kind == 'number':
            slider = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, row)
            slider.setAccessibleName(parameter.title)
            slider.setRange(round(parameter.minimum * 100), round(parameter.maximum * 100))
            slider.setValue(round(control.value() * 100))
            slider.valueChanged.connect(lambda value: control.setValue(value / 100))
            control.valueChanged.connect(lambda value: slider.setValue(round(value * 100)))
            bar = QtWidgets.QHBoxLayout()
            bar.addWidget(slider, 1)
            bar.addWidget(control)
            box.addLayout(bar)
        elif key == 'directory':
            bar = QtWidgets.QHBoxLayout()
            self.directory_button = QtWidgets.QPushButton('浏览…', row)
            self.directory_button.clicked.connect(self.pick_directory)
            bar.addWidget(control, 1)
            bar.addWidget(self.directory_button)
            box.addLayout(bar)
            control.setPlaceholderText('留空用任务目录或插件数据目录' if not self.is_linked(key) else '由连线提供')
        else:
            box.addWidget(control)
        controls = (control, self.directory_button) if key == 'directory' else (control,)
        locked = lock_wired_parameter(self.parameter_sources, key, *controls)
        if locked is not None:
            box.addWidget(locked)
        self.controls[key], self.rows[key] = control, row
        target.addWidget(row)

    def is_linked(self, field):
        return field in self.parameter_sources

    def note(self, text, parent=None):
        label = WrappedHint(text, parent or self)
        label.setWordWrap(True)
        label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        return label

    @staticmethod
    def saved_voices(context):
        try:
            profiles = normalize_audio_settings(context.load_config().get('audio_settings'))
        except (AttributeError, TypeError, ValueError, OSError):
            profiles = {}
        seen, choices = set(), []
        for name, profile in profiles.items():
            if profile.get('model') not in {'elevenlabs', 'elevenlabs3'}:
                continue
            for field in ('voices', 'voice_ids'):
                entries = profile.get(field)
                for entry in entries if isinstance(entries, list) else ():
                    voice = entry.get('id') if isinstance(entry, dict) else entry
                    if isinstance(voice, str) and ID.fullmatch(voice) and voice not in seen:
                        seen.add(voice)
                        choices.append((voice, f'{name} · {voice}'))
        return choices

    def make_control(self, parameter, voices, parent):
        key, kind, value = parameter.key, parameter.kind, self.values[parameter.key]
        if kind == 'choice' or key in {'voice_id', 'edge_voice'}:
            control = QtWidgets.QComboBox(parent)
            control.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            control.setMinimumContentsLength(8)
            editable = kind != 'choice'
            control.setEditable(editable)
            control.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
            options = parameter.choices if not editable else voices if key == 'voice_id' else tuple(EDGE_VOICES.items())
            for item, label in options:
                control.addItem(label, item)
                control.setItemData(control.count() - 1, label, QtCore.Qt.ItemDataRole.ToolTipRole)
            control.setCurrentIndex(control.findData(value))
            if editable:
                edit = control.lineEdit()
                edit.setText(str(value))
                edit.setPlaceholderText('从下拉选已有声音，或粘贴 ID')
                edit.textEdited.connect(partial(self.update, key))
                control.activated.connect(partial(self.choose_voice, key, control))
            else:
                control.currentIndexChanged.connect(lambda _index: self.update(key, control.currentData()))
        elif kind in {'number','integer'}:
            control = QtWidgets.QDoubleSpinBox(parent) if kind == 'number' else QtWidgets.QSpinBox(parent)
            control.setRange(parameter.minimum, parameter.maximum)
            if kind == 'number':
                control.setDecimals(2)
                control.setSingleStep(.01)
            control.setValue(value)
            control.valueChanged.connect(partial(self.update, key))
        elif kind == 'multiline':
            control = QtWidgets.QPlainTextEdit(value, parent)
            control.setFixedHeight(86 if key == 'text' else 60)
            control.textChanged.connect(lambda: self.update(key, control.toPlainText()))
        else:
            control = QtWidgets.QLineEdit(value, parent)
            control.textChanged.connect(partial(self.update, key))
        control.setAccessibleName(parameter.title)
        return control

    def choose_voice(self, key, control, index):
        value = control.itemData(index)
        if value is not None:
            control.setEditText(value)
            self.update(key, value)

    def update(self, key, value):
        if self.is_linked(key):
            return
        if self.values[key] != value:
            self.values[key] = value
            self.changed({key: value})
        if key in {'provider', 'model', 'override', 'clone_override', 'effects', 'environment_id'}:
            self.refresh()

    def pick_directory(self):
        if self.is_linked('directory'):
            return
        initial = self.values['directory']
        path = QtWidgets.QFileDialog.getExistingDirectory(self, '选择配音保存目录',
            initial if Path(initial).is_dir() else str(Path.home()))
        if path:
            self.controls['directory'].setText(path)

    def insert_tag(self, tag):
        if self.is_linked('text'):
            return
        edit = self.controls['text']
        edit.insertPlainText(tag + ' ')
        edit.setFocus()

    def refresh(self, *_args):
        model = self.values['model']
        pro = self.values['provider'] == 'elevenlabs'
        override = pro and self.values['override'] == 'yes'
        advanced = pro and self.advanced.isChecked()
        if advanced and self._advanced_parameters:
            for parameter in self._advanced_parameters:
                self.add_parameter_row(self._advanced_rows, parameter)
            self._advanced_parameters.clear()
        shown = {'provider', 'text', 'directory', 'name'}
        if pro:
            shown.update(('model', 'voice_id', 'format', 'override'))
        else:
            shown.update(key for key in self.rows if key.startswith('edge_'))
        if override:
            shown.add('stability_v3' if model == 'eleven_v3' else 'stability')
            if model != 'eleven_v3':
                shown.add('similarity')
            if model in CLASSIC:
                shown.update(('style', 'speed', 'speaker_boost'))
            if model in V4:
                shown.add('clone_override')
                if self.values['clone_override'] == 'yes':
                    shown.add('clone_strength')
        if advanced:
            shown.update(('normalization', 'seed', 'timestamps', 'effects'))
            shown.update(key for key in self.rows if key.startswith('dictionary_'))
            if model != 'eleven_multilingual_v2':
                shown.add('language')
            if model != 'eleven_v3':
                shown.update(('previous_text', 'next_text'))
            if self.values['effects'] == 'yes':
                shown.update(('pan', 'distance', 'filter_preset_id', 'environment_id', 'background_noise_id'))
                if self.values['environment_id'].strip():
                    shown.add('send_level')
        for key, row in self.rows.items():
            row.setVisible(key in shown)
        self.tag_button.setVisible(pro and (model in V4 or model == 'eleven_v3'))
        self.hint.setVisible(pro)
        if pro:
            self.hint.setText(f'每次最多 {MODELS[model][1]:,} 字符；正式运行可能消耗额度。')
        self.advanced.setVisible(pro)
        self.advanced.setArrowType(QtCore.Qt.ArrowType.DownArrow if advanced else QtCore.Qt.ArrowType.RightArrow)
