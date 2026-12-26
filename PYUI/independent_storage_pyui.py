"""Explicit new-profile form owned by the startup volume chooser."""
from qt_compat import QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.OfflineMode import is_offline
from model.StorageProfiles import existing_target, profile_name
from model.VeraCryptVolumes import VolumeError


class IndependentStorageDialog(QtWidgets.QDialog):
    def __init__(self, provider, profiles, parent):
        super().__init__(parent)
        self.provider, self.profiles = provider, profiles
        self.request = None
        self.setWindowTitle('新建独立配置')
        self.resize(510, 250)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(WrappedHint(
            '请选择另一个已挂载的可写 VeraCrypt 卷，只要卷里没有本工具的数据即可。原配置和绑定不会改变。\n'
            '新配置默认使用 large-v3；模型和原始素材可共用，账号和记录不复制。', self))
        form = QtWidgets.QFormLayout()
        self.name = QtWidgets.QLineEdit(self)
        self.name.setMaxLength(40)
        self.name.setPlaceholderText('例如：备用配置')
        form.addRow('配置名称：', self.name)
        self.targets = QtWidgets.QComboBox(self)
        self.refresh_button = QtWidgets.QPushButton('刷新', self)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.targets, 1)
        row.addWidget(self.refresh_button)
        form.addRow('加密卷：', row)
        layout.addLayout(form)
        self.offline = QtWidgets.QCheckBox('离线模式（不联网下载模型）', self)
        self.offline.setChecked(is_offline())
        self.offline.setEnabled(not is_offline())
        layout.addWidget(self.offline)
        self.status = WrappedHint(self)
        layout.addWidget(self.status)
        buttons = QtWidgets.QDialogButtonBox(self)
        self.confirm_button = buttons.addButton('创建并使用', QtWidgets.QDialogButtonBox.ButtonRole.AcceptRole)
        self.confirm_button.setDefault(True)
        buttons.addButton(QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.name.textChanged.connect(self.update_action)
        self.targets.currentIndexChanged.connect(self.update_action)
        self.refresh_button.clicked.connect(self.refresh)
        self.refresh()
        self.name.setFocus()

    def refresh(self):
        self.targets.clear()
        try:
            for volume in self.provider.mounted():
                try:
                    target = existing_target(volume, self.profiles)
                except (OSError, ValueError):
                    continue
                if target:
                    label = '可登记已有独立配置' if target.recovery_name else '可新建'
                    self.targets.addItem(f'{volume.root} · {label}', target)
            self.status.setText('' if self.targets.count() else
                '请先挂载另一块可写的 VeraCrypt 卷，再点「刷新」。有本工具数据或已绑定的卷不会用于新建。')
        except (VolumeError, OSError) as error:
            self.status.setText(str(error))
        self.update_action()

    def update_action(self):
        target = self.targets.currentData()
        recovery = bool(target and target.recovery_name)
        self.name.setPlaceholderText(target.recovery_name if recovery else '例如：备用配置')
        self.offline.setVisible(not recovery)
        self.confirm_button.setText('登记并使用' if recovery else '创建并使用')
        self.confirm_button.setEnabled(bool(target and (recovery or self.name.text().strip())))

    def accept(self):
        target = self.targets.currentData()
        if target is None:
            return
        try:
            name = profile_name(self.name.text().strip() or target.recovery_name)
            if any(p.name.casefold() == name.casefold() for p in self.profiles):
                raise ValueError('这个配置名称已存在，请换一个。')
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.request = (target, name, self.offline.isChecked())
        super().accept()
