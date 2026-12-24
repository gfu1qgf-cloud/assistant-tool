from qt_compat import QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.QtThreadLifecycle import thread_is_active
from .settings import RememberedSourceEdit, saved_threshold


class VideoSorterDialog(QtWidgets.QDialog):
    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self.setWindowTitle('分拣视频 · 按任务图片匹配')
        self.resize(760, 480)
        config = plugin.context.load_config()
        layout = QtWidgets.QVBoxLayout(self)
        note = WrappedHint('按图片特征匹配并移动视频。任务里已有相同视频时，分拣来源的副本移入回收站。关闭窗口不停止分拣。')
        note.setWordWrap(True); layout.addWidget(note)
        form = QtWidgets.QFormLayout(); layout.addLayout(form)
        self.source = RememberedSourceEdit(plugin.context, self)
        self.target = QtWidgets.QLineEdit(str(plugin.context.current_project_directory(require_loaded=False) or ''))
        self.inputs = []
        for title, edit in [('视频来源目录', self.source), ('任务图片目录', self.target)]:
            row = QtWidgets.QWidget(self); horizontal = QtWidgets.QHBoxLayout(row); horizontal.setContentsMargins(0, 0, 0, 0)
            button = QtWidgets.QPushButton('选择…'); horizontal.addWidget(edit, 1); horizontal.addWidget(button)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, field=edit: self.choose(field))
            self.inputs.extend((edit, button)); form.addRow(title, row)
        self.threshold = QtWidgets.QDoubleSpinBox(); self.threshold.setRange(0, 1); self.threshold.setDecimals(3)
        self.threshold.setSingleStep(.005)
        self._default_threshold = None
        self.inputs.append(self.threshold)
        form.addRow('匹配阈值', self.threshold)
        actions = QtWidgets.QHBoxLayout(); layout.addLayout(actions)
        self.run_button = QtWidgets.QPushButton('分拣视频'); self.run_button.clicked.connect(self.run)
        self.run_button.setAutoDefault(False)
        actions.addWidget(self.run_button)
        self.log = QtWidgets.QPlainTextEdit(); self.log.setReadOnly(True); self.log.document().setMaximumBlockCount(200)
        layout.addWidget(self.log, 1)
        self.source.feedback.connect(self.log.appendPlainText)
        self.refresh_defaults(config)

    def refresh_defaults(self, config):
        self.source.load_saved(config)
        threshold = saved_threshold(config)
        if threshold != self._default_threshold:
            self._default_threshold = threshold
            self.threshold.setValue(threshold)

    def choose(self, field):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, '选择目录', field.text())
        if path:
            if field is self.source:
                self.source.choose(path)
            else:
                field.setText(path)

    def run(self):
        if not thread_is_active(self.plugin.assign_video_thread):
            if not self.source.remember_edit():
                return
            if not self.source.text().strip() or not self.target.text().strip():
                QtWidgets.QMessageBox.warning(self, '请选择目录', '请先选择视频来源目录和任务图片目录。'); return
        try:
            self.plugin.assignVideo()
        except (Exception, SystemExit) as error:
            if not thread_is_active(self.plugin.assign_video_thread):
                self.busy(False); self.run_button.setEnabled(True); self.run_button.setText('分拣视频')
            QtWidgets.QMessageBox.warning(self, '分拣未启动', str(error))

    def busy(self, value):
        for widget in self.inputs: widget.setEnabled(not value)
