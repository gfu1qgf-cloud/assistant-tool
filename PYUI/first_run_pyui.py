"""First-use UI; only a verified encrypted store may start the application."""
from pathlib import Path

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.FirstRun import (RECOMMENDED_WHISPER_MODEL, FirstUseDecision,
                            first_use_state, initial_settings, read_config_object)


class InitialSetupFields(QtWidgets.QWidget):
    """Shared optional startup settings. Constructing this widget never saves."""

    def __init__(self, parent, initial_config=None):
        super().__init__(parent)
        form = QtWidgets.QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        holder = QtWidgets.QWidget(self)
        row = QtWidgets.QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        self.task_path = QtWidgets.QLineEdit(holder)
        self.task_path.setPlaceholderText('选填，进入主界面后仍可选择')
        browse = QtWidgets.QPushButton('浏览…', holder)
        browse.clicked.connect(self.choose_task_path)
        row.addWidget(self.task_path, 1)
        row.addWidget(browse)
        form.addRow('任务目录：', holder)
        self.model = QtWidgets.QComboBox(self)
        for name in ('large-v3', 'medium', 'small', 'base'):
            self.model.addItem(name + ('（推荐，精度优先）' if name == RECOMMENDED_WHISPER_MODEL else ''), name)
        form.addRow('字幕模型：', self.model)
        self.offline = QtWidgets.QCheckBox('离线模式（不下载模型，需已有本地模型）', self)
        form.addRow(self.offline)
        from model.OfflineMode import is_offline
        forced_offline = is_offline()
        seed = initial_config if isinstance(initial_config, dict) else {}
        self.task_path.setText(str(seed.get('task_path') or ''))
        saved = seed.get('smart_video_editor', {})
        if isinstance(saved, dict):
            index = self.model.findData(saved.get('whisper_model_size', RECOMMENDED_WHISPER_MODEL))
            if index >= 0:
                self.model.setCurrentIndex(index)
        self.offline.setChecked(forced_offline or bool(seed.get('offline_mode')))
        self.offline.setEnabled(not forced_offline)
        if forced_offline:
            self.offline.setToolTip('本次启动已强制离线。')

    def choose_task_path(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, '选择任务目录', self.task_path.text())
        if path:
            self.task_path.setText(path)

    def values(self):
        return {'task_path': self.task_path.text().strip(), 'offline': self.offline.isChecked(),
                'model': self.model.currentData()}


class FirstRunDialog(QtWidgets.QDialog):
    def __init__(self, program_root, *, parent=None, initial_config=None, draft_only=False):
        super().__init__(parent)
        self.program_root = Path(program_root)
        self.draft_only = draft_only
        self.state = first_use_state(self.program_root)
        self.decision = None
        self.setWindowTitle('欢迎使用 · 首次配置')
        self.resize(570, 350)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 14)
        self.pages = QtWidgets.QStackedWidget(self)
        layout.addWidget(self.pages)

        home, home_layout = self.page('欢迎使用辅助小工具', '配置和凭据只保存在 VeraCrypt 加密卷中。')
        self.quick_start = self.action(home_layout, '快速开始', '第一次使用？在加密卷内创建配置。', self.show_quick_start)
        self.quick_start.setEnabled(self.state == 'fresh')
        if self.state != 'fresh':
            self.note(home_layout, '已检测到旧配置或数据，请选择「使用已有配置」。')
        home_layout.addSpacing(16)
        home_layout.addStretch(2)
        self.existing = self.action(home_layout, '使用已有配置', '继续用原来的加密卷，或从备份恢复。', self.show_existing)
        home_layout.addStretch(1)

        self.quick, quick_layout = self.page('快速开始', '接下来选择一个已挂载、可写的 VeraCrypt 加密卷。没有可用加密卷，不能继续。')
        self.note(quick_layout, '字幕默认使用 large-v3，优先保证识别准确率；首次下载和识别可能稍慢。任务目录可以进入程序后再选。')
        self.advanced = QtWidgets.QToolButton(self.quick)
        self.advanced.setText('高级选项')
        self.advanced.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced.setArrowType(QtCore.Qt.ArrowType.RightArrow)
        self.advanced.setCheckable(True)
        quick_layout.addWidget(self.advanced)
        self.options = InitialSetupFields(self.quick, initial_config if self.state == 'fresh' else None)
        self.task_path, self.model, self.offline = self.options.task_path, self.options.model, self.options.offline
        self.options.hide()
        self.advanced.toggled.connect(self.toggle_advanced)
        quick_layout.addWidget(self.options)
        quick_layout.addStretch(1)

        self.existing_page, existing_layout = self.page('使用已有配置', '已有加密卷时，优先直接打开原卷。')
        self.open_existing_button = self.action(existing_layout, '打开已有加密卷…',
            '继续使用卷内已有的配置、凭据和本地数据。', self.open_existing_volume)
        self.restore = self.action(existing_layout, '从配置备份恢复…',
            '只恢复所选配置，不恢复其他数据。必须选一个没有本工具数据的加密卷。', self.restore_config)
        self.restore.parentWidget().setVisible(self.state in {'fresh', 'recovery'})
        self.migrate = self.action(existing_layout, '迁移本机旧数据…',
            '将旧配置和其他私有数据复制到加密卷，原文件不会被删除。', self.migrate_config)
        self.migrate.parentWidget().setVisible(self.state == 'existing')
        existing_layout.addStretch(1)

        self.status = WrappedHint(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel, self)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.go_back)
        layout.addWidget(self.buttons)
        self.show_page(self.quick if draft_only else home)

    def page(self, title, description):
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        heading = QtWidgets.QLabel(title, page)
        font = heading.font()
        font.setPointSize(font.pointSize() + 5)
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        self.note(layout, description)
        self.pages.addWidget(page)
        return page, layout

    def note(self, layout, text):
        label = WrappedHint(text, self)
        label.setWordWrap(True)
        layout.addWidget(label)

    def action(self, layout, title, note, callback):
        container = QtWidgets.QWidget(self)
        box = QtWidgets.QVBoxLayout(container)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        button = QtWidgets.QPushButton(title, container)
        button.setMinimumHeight(37)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        box.addWidget(button)
        self.note(box, note)
        layout.addWidget(container)
        return button

    def show_page(self, page):
        self.pages.setCurrentWidget(page)
        self.status.clear()
        quick = page is self.quick
        next_button = self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        next_button.setVisible(quick)
        next_button.setText('保存草稿并返回选盘' if self.draft_only else '下一步：选择加密卷')
        self.buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Cancel).setText(
            '返回向导' if self.draft_only else ('退出' if self.pages.currentIndex() == 0 else '上一步'))

    def show_quick_start(self):
        if self.state == 'fresh':
            self.show_page(self.quick)

    def show_existing(self):
        if not self.draft_only:
            self.show_page(self.existing_page)

    def go_back(self):
        if self.draft_only or self.pages.currentIndex() == 0:
            self.reject()
        else:
            self.show_page(self.pages.widget(0))

    def toggle_advanced(self, expanded):
        self.options.setVisible(expanded)
        self.advanced.setArrowType(QtCore.Qt.ArrowType.DownArrow if expanded else QtCore.Qt.ArrowType.RightArrow)

    def open_existing_volume(self):
        if not self.draft_only:
            self.finish(FirstUseDecision('existing_veracrypt'))

    def migrate_config(self):
        if not self.draft_only and first_use_state(self.program_root) == 'existing':
            self.finish(FirstUseDecision('migrate_veracrypt'))

    def choose_task_path(self):
        self.options.choose_task_path()

    def accept(self):
        if self.pages.currentWidget() is not self.quick:
            return
        if first_use_state(self.program_root) != 'fresh':
            self.status.setText('已发现旧配置或数据，不能新建空配置。请返回「使用已有配置」。')
            return
        try:
            seed = initial_settings(self.program_root, **self.options.values())
        except (OSError, ValueError) as error:
            self.status.setText('无法继续：' + str(error))
            return
        self.finish(FirstUseDecision('veracrypt', seed))

    def restore_config(self):
        if self.draft_only or first_use_state(self.program_root) not in {'fresh', 'recovery'}:
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '选择已有配置备份', '', 'JSON 配置 (*.json);;所有文件 (*)')
        if not path:
            return
        try:
            seed = read_config_object(path)
            if not seed:
                raise ValueError('所选备份为空，请选择有效的配置备份。')
        except (OSError, ValueError) as error:
            self.status.setText('未恢复配置：' + str(error))
            return
        self.finish(FirstUseDecision('restore_veracrypt', seed))

    def finish(self, decision):
        self.decision = decision
        super().accept()


def configure_first_use(program_root, *, initial_config=None):
    if first_use_state(program_root) == 'bound':
        return FirstUseDecision()
    dialog = FirstRunDialog(program_root, initial_config=initial_config)
    try:
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return None
        return dialog.decision
    finally:
        dialog.deleteLater()
