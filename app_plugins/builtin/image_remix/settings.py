"""Link to the application-owned AI credentials without a second editor."""

from qt_compat import QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.SensitiveData import redact_sensitive_text


class RemixSettingsPage:
    def __init__(self, context, parent=None):
        self.context = context
        self.widget = QtWidgets.QWidget(parent)
        layout = QtWidgets.QVBoxLayout(self.widget)
        layout.addWidget(WrappedHint(
            'OpenAI Key 由主程序统一管理。已提交批次仍绑定提交时的 Key，收取完成前请保留原 Key。',
            self.widget))
        self.manage_button = QtWidgets.QPushButton('管理 OpenAI / GPT 密钥…', self.widget)
        self.manage_button.clicked.connect(self.open_key_manager)
        layout.addWidget(self.manage_button)
        layout.addStretch(1)

    def open_key_manager(self):
        try:
            self.context.open_ai_service_keys('openai', parent=self.widget)
        except Exception as error:
            QtWidgets.QMessageBox.warning(self.widget, 'AI 服务密钥', redact_sensitive_text(str(error)))
