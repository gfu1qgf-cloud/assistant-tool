from copy import deepcopy

from qt_compat import QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.AIProviderKeys import PROVIDER_NAMES
from model.SensitiveData import redact_sensitive_text

CONFIG_KEY = "ai_model_client"


def default_options():
    return {"system": "", "rounds": 20, "max_tokens": 4096,
            'context_chars': 0, 'history_images': True,
            'request_mode': 'instant',
            "temperature": None, "free_only": True, "foreign_only": True, "cf_free_only": True,
            'reasoning_effort':'default','reasoning_mode':'default','verbosity':'default',
            'thinking_budget':None,'top_p':None,'web_search':False,'search_mode':'auto','search_limit':3}


class ClientSettingsPage:
    def __init__(self, context, parent=None):
        self.context = context
        self.widget = QtWidgets.QWidget(parent)
        layout = QtWidgets.QVBoxLayout(self.widget)
        tip = WrappedHint("仅设置试用台的模型筛选和使用偏好。添加、切换或删除 Key 请使用主程序的密钥管理。", self.widget)
        tip.setWordWrap(True)
        layout.addWidget(tip)
        self.service = QtWidgets.QComboBox(self.widget)
        self.pages = QtWidgets.QStackedWidget(self.widget)
        selector = QtWidgets.QFormLayout()
        selector.addRow("服务商", self.service)
        layout.addLayout(selector)
        self.manage_button = QtWidgets.QPushButton('管理主程序 AI 服务密钥…', self.widget)
        self.manage_button.clicked.connect(self.open_key_manager)
        layout.addWidget(self.manage_button)
        layout.addWidget(self.pages)
        notes = {
            'openai': '仅连接 api.openai.com。试用台按当前 Key 读取账号可用模型；按 API 用量计费，余额以官方账单为准。',
            'gemini': '使用主程序的 Gemini 密钥库。',
            'mistral': '具体可用模型、限流与费用以账号为准。',
            'openrouter': '可默认只列出已确认零价格的具体模型；不会自动改用收费款。',
            'cloudflare': '每日额度按 Neurons 计算，不等于 tokens；付费账号超额可能计费。',
            'groq': 'Free 账号有速率／每日限额，Developer 账号可能计费；图片模型可能被国外厂商筛选隐藏。',
        }
        for provider in ('openai', 'gemini', 'mistral', 'openrouter', 'cloudflare', 'groq'):
            title = 'Gemini' if provider == 'gemini' else PROVIDER_NAMES[provider]
            self.service.addItem(title, provider)
            page = QtWidgets.QWidget(self.pages)
            body = QtWidgets.QVBoxLayout(page)
            body.setContentsMargins(0, 8, 0, 0)
            note = WrappedHint(notes[provider], page)
            note.setWordWrap(True); body.addWidget(note)
            if provider == 'openrouter':
                self.free_only = QtWidgets.QCheckBox('默认只用免费模型（不自动换收费款）', page)
                body.addWidget(self.free_only)
            if provider == 'cloudflare':
                form = QtWidgets.QFormLayout()
                self.account = QtWidgets.QLineEdit(page)
                self.account.setPlaceholderText('仅供旧配置兼容；新 Key 的 Account ID 在主程序密钥页设置')
                form.addRow('兼容 Account ID', self.account)
                body.addLayout(form)
                self.cf_free_only = QtWidgets.QCheckBox('默认仅选已核实适用每日额度的模型（非零费用保证）', page)
                body.addWidget(self.cf_free_only)
            body.addStretch(1)
            self.pages.addWidget(page)
        self.service.currentIndexChanged.connect(self._change_service)
        common = QtWidgets.QGroupBox('通用默认设置', self.widget)
        common_layout = QtWidgets.QVBoxLayout(common)
        self.foreign_only = QtWidgets.QCheckBox("默认筛选国外厂商模型", common)
        self.foreign_only.setToolTip("按已知发布者筛选，不代表推理服务器所在国家；未知发布者默认不列出，可手动关闭筛选。")
        common_layout.addWidget(self.foreign_only)
        layout.addWidget(common)
        layout.addStretch(1)
        self._change_service(self.service.currentIndex())
        self.load_config(context.load_config())

    def load_config(self, config):
        settings = config.get(CONFIG_KEY) or {}
        settings = settings if isinstance(settings, dict) else {}
        self._loaded_settings = deepcopy(settings)
        self.free_only.setChecked(settings.get("free_only", True))
        self.foreign_only.setChecked(settings.get("foreign_only", True))
        self.cf_free_only.setChecked(settings.get("cf_free_only", True))
        self.account.setText(str(settings.get("cloudflare_account_id") or ""))

    def _change_service(self, index):
        self.pages.setCurrentIndex(index)
        self.manage_button.setText('管理已有 Gemini 密钥…' if self.service.currentData() == 'gemini'
                                   else '管理主程序 AI 服务密钥…')

    def open_key_manager(self):
        try:
            provider = self.service.currentData()
            if provider == 'gemini':
                self.context.open_gemini_key_manager()
            else:
                self.context.open_ai_service_keys(provider, parent=self.widget)
        except Exception as error:
            QtWidgets.QMessageBox.warning(self.widget, "AI 服务密钥", redact_sensitive_text(str(error)))

    def validate(self):
        import re
        if self.account.text().strip() and not re.fullmatch(r"[0-9a-fA-F]{32}", self.account.text().strip()):
            raise ValueError("Cloudflare Account ID 应为32位十六进制，请不要把 API Token 填到这里。")

    def update_config(self, config):
        self.validate()
        previous = config.get(CONFIG_KEY, self._loaded_settings)
        settings = dict(previous) if isinstance(previous, dict) else {}
        settings.update(free_only=self.free_only.isChecked(), foreign_only=self.foreign_only.isChecked(),
                        cf_free_only=self.cf_free_only.isChecked(), cloudflare_account_id=self.account.text().strip().lower())
        config[CONFIG_KEY] = settings
