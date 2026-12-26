"""Small configuration prompt opened from the selected task rows."""

from qt_compat import QtWidgets
from PYUI.wrapped_hint import WrappedHint


class SortWatchDialog(QtWidgets.QDialog):
    def __init__(self, parent, project, targets, source, threshold):
        super().__init__(parent)
        self.setWindowTitle('监视视频并分拣')
        self.setMinimumWidth(490)
        layout = QtWidgets.QVBoxLayout(self)
        scope = WrappedHint(f'{project.name} · 监视分拣到这 {len(targets)} 个任务：'
                            + '、'.join(item['task_id'] for item in targets[:10])
                            + (' 等' if len(targets) > 10 else ''), self)
        layout.addWidget(scope)
        form = QtWidgets.QFormLayout()
        row = QtWidgets.QHBoxLayout()
        self.source = QtWidgets.QLineEdit(source, self)
        self.source.setPlaceholderText('选择新视频放入的目录')
        choose = QtWidgets.QPushButton('选择目录…', self)
        choose.setAutoDefault(False)
        choose.clicked.connect(self.browse)
        row.addWidget(self.source, 1)
        row.addWidget(choose)
        form.addRow('监视目录：', row)
        form.addRow('最低匹配度：', QtWidgets.QLabel(f'{threshold:.1%}（沿用分拣设置）', self))
        layout.addLayout(form)
        layout.addWidget(WrappedHint(
            '只处理开启后新出现在此目录顶层的视频，等写入结束再分拣。'
            '匹配不清或重复的视频保留原位；不会删除旧视频，也不会随主界面切换任务。', self))
        self.persist = QtWidgets.QCheckBox('下次启动软件时继续此监视', self)
        self.persist.setToolTip('默认关闭。勾选后记住本次目录和任务；重开后只处理新出现的视频。')
        layout.addWidget(self.persist)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel, self)
        self.ok = buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        self.ok.setText('开始监视')
        self.source.textChanged.connect(lambda text: self.ok.setEnabled(bool(text.strip())))
        self.ok.setEnabled(bool(source.strip()))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def browse(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, '选择要监视的分拣目录', self.source.text())
        if folder:
            self.source.setText(folder)
