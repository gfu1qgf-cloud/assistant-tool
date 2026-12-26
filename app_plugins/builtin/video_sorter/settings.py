"""One remembered video inbox for both sorter commands."""
import math
from pathlib import Path

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint

SOURCE_KEY = 'video_sorting_station_path'
THRESHOLD_KEY = 'video_match_ratio_threshold'


def saved_source(config):
    return str(config.get(SOURCE_KEY) or '').strip()


def saved_threshold(config):
    try:
        value = float(config.get(THRESHOLD_KEY, .03))
    except (TypeError, ValueError, OverflowError):
        value = .03
    return min(1, max(0, value)) if math.isfinite(value) else .03


def folder_value(text):
    text = text.strip()
    if not text:
        return ''
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1].strip()
    path = Path(text).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError('请选择有效的分拣目录。')
    return str(path)


class RememberedSourceEdit(QtWidgets.QLineEdit):
    feedback = QtCore.pyqtSignal(str)

    def __init__(self, context, parent=None):
        super().__init__(parent)
        self.context = context
        self._saved = None
        self._dirty = False
        self.setToolTip('选择目录或输入完成后会自动记住；在「程序设置 → 分拣视频」可更改或清空。')
        self.textEdited.connect(self._edited)
        self.editingFinished.connect(self.remember_edit)

    def _edited(self, _text):
        self._dirty = True

    def load_saved(self, config, *, force=False):
        value = saved_source(config)
        if force or value != self._saved:
            self._saved, self._dirty = value, False
            self.setText(value)

    def choose(self, folder):
        self.setText(folder)
        self._dirty = True
        return self.remember_edit()

    def remember_edit(self):
        if not self._dirty:
            return True
        if not self.text().strip():
            # Clearing the working field should not erase the saved inbox.
            self._dirty = False
            if self._saved:
                self.setText(self._saved)
                self.feedback.emit('已保留默认目录；可在程序设置中清空。')
            return True
        try:
            value = folder_value(self.text())
        except (OSError, RuntimeError, ValueError):
            self.feedback.emit('分拣目录无效或不可用，原默认目录没有改变。')
            return False
        self._dirty = False
        if not value:
            return False
        if self.text() != value:
            self.setText(value)
        try:
            config = self.context.load_config()
            previous = saved_source(config)
            if value == previous:
                self._saved = value
                return True
            if self.context.patch_config({SOURCE_KEY: value}, expected=config) is False:
                raise OSError('保存未完成')
        except (OSError, RuntimeError, ValueError, TypeError):
            self.feedback.emit('默认目录未能保存，本次仍可使用所选目录。')
            return True
        self._saved = value
        self.feedback.emit('已记住分拣目录，下次自动填入。')
        return True


class VideoSorterSettingsPage:
    def __init__(self, parent=None):
        self.widget = QtWidgets.QWidget(parent)
        layout = QtWidgets.QVBoxLayout(self.widget)
        form = QtWidgets.QFormLayout()
        self.source = QtWidgets.QLineEdit(self.widget)
        self.source.setPlaceholderText('选择平时放待分拣视频的文件夹')
        self.source.setClearButtonEnabled(True)
        select = QtWidgets.QPushButton('选择目录…', self.widget)
        select.setAutoDefault(False)
        select.clicked.connect(self.choose)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.source, 1)
        row.addWidget(select)
        form.addRow('默认分拣目录：', row)
        self.threshold = QtWidgets.QDoubleSpinBox(self.widget)
        self.threshold.setRange(0, 100)
        self.threshold.setDecimals(1)
        self.threshold.setSingleStep(.5)
        self.threshold.setSuffix(' %')
        form.addRow('默认最低匹配度：', self.threshold)
        layout.addLayout(form)
        layout.addWidget(WrappedHint(
            '整批分拣和任务右键都使用这个目录。在分拣窗口中选好目录也会自动记住。\n'
            '指定几个视频不会改默认目录；如要清空默认目录，在这里清空后保存设置。', self.widget))
        layout.addStretch(1)
        self.load_config({})

    def choose(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self.widget, '选择默认分拣目录', self.source.text())
        if path:
            self.source.setText(path)

    def load_config(self, config):
        self._initial_source = saved_source(config)
        self.source.setText(self._initial_source)
        self.threshold.setValue(saved_threshold(config) * 100)
        self._initial_threshold = self.threshold.value()

    def validate(self):
        if self.source.text().strip() != self._initial_source:
            folder_value(self.source.text())

    def update_config(self, config):
        if self.source.text().strip() != self._initial_source:
            config[SOURCE_KEY] = folder_value(self.source.text())
        if self.threshold.value() != self._initial_threshold:
            config[THRESHOLD_KEY] = self.threshold.value() / 100
        return config
