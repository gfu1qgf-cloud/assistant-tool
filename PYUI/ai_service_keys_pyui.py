"""The shared AI credential editor. Plugin enablement does not affect this page."""

from copy import deepcopy

from qt_compat import QtWidgets
from PYUI.gemini_keys_pyui import GeminiKeysEditor
from PYUI.provider_key_editor import ProviderKeysEditor
from PYUI.wrapped_hint import WrappedHint
from model.AIProviderKeys import ENV_KEYS, KEYS_CONFIG_KEY, PROVIDER_NAMES
from model.GeminiKeyManager import (
    KEYS_CONFIG_KEY as GEMINI_KEYS_CONFIG_KEY,
    STATUSES_CONFIG_KEY as GEMINI_STATUSES_CONFIG_KEY,
)


class AIServiceKeysPage(QtWidgets.QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._loaded_pools = {}
        self._has_pools = False
        self._has_gemini = False
        self._gemini_loaded_snapshot = None
        self._compat_cloudflare_account = ''
        self.editors = {}
        self.errors = {}
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(WrappedHint(
            '试用台、图片翻版及其他使用这些服务的插件共用此处。切换服务商不会丢失待保存修改。'
            'Gemini 密钥兼容沿用原有配置并自动记录冷却状态；其他服务商 Key 由 Windows 当前用户加密。ElevenLabs 仍在独立设置页。', self))
        self.service = QtWidgets.QComboBox(self)
        form = QtWidgets.QFormLayout()
        form.addRow('服务商', self.service)
        layout.addLayout(form)
        self.count = WrappedHint(self)
        layout.addWidget(self.count)
        self.pages = QtWidgets.QStackedWidget(self)
        layout.addWidget(self.pages)
        for provider, name in PROVIDER_NAMES.items():
            self.service.addItem(name, provider)
            page = QtWidgets.QWidget(self.pages)
            body = QtWidgets.QVBoxLayout(page)
            body.setContentsMargins(0, 4, 0, 0)
            error = WrappedHint(page)
            self.errors[provider] = error
            body.addWidget(error)
            editor = ProviderKeysEditor(provider, page, account_provider=lambda: self._compat_cloudflare_account)
            self.editors[provider] = editor
            editor.changed.connect(self._update_counts)
            body.addWidget(editor)
            env = ENV_KEYS[provider]
            if provider == 'cloudflare':
                env += ' / CLOUDFLARE_ACCOUNT_ID'
                body.addWidget(WrappedHint('添加 Token 时可分别设置 Account ID；旧列表继续沿用原来的 Account ID。', page))
            if provider == 'openai':
                body.addWidget(WrappedHint(
                    '已提交的生图批次仍绑定原 Key。设为当前只影响新提交；旧批次收取完之前请保留原 Key。', page))
            body.addWidget(WrappedHint('也可使用环境变量 ' + env + '。', page))
            body.addStretch(1)
            self.pages.addWidget(page)
        self.service.addItem('Gemini', 'gemini')
        gemini_page = QtWidgets.QWidget(self.pages)
        gemini_body = QtWidgets.QVBoxLayout(gemini_page)
        gemini_body.setContentsMargins(0, 4, 0, 0)
        self.gemini_editor = GeminiKeysEditor(parent=gemini_page)
        self.gemini_editor.changed.connect(self._update_counts)
        gemini_body.addWidget(self.gemini_editor)
        self.pages.addWidget(gemini_page)
        self.service.currentIndexChanged.connect(self.pages.setCurrentIndex)
        layout.addStretch(1)
        self.load_config({})

    def select_provider(self, provider):
        index = self.service.findData(provider)
        if index >= 0:
            self.service.setCurrentIndex(index)

    def load_config(self, config):
        self._has_pools = KEYS_CONFIG_KEY in config
        self._loaded_pools = deepcopy(config.get(KEYS_CONFIG_KEY, {}))
        pools = self._loaded_pools if isinstance(self._loaded_pools, dict) else {}
        old_settings = config.get('ai_model_client') or {}
        self._compat_cloudflare_account = (
            str(old_settings.get('cloudflare_account_id') or '') if isinstance(old_settings, dict) else '')
        for provider, editor in self.editors.items():
            problem = ''
            try:
                if not isinstance(self._loaded_pools, dict):
                    raise ValueError('invalid pool')
                # Also reads the old DPAPI single-Key format. Loading/ordinary
                # saves do not change the original ciphertext or active ID.
                editor.load(pools.get(provider))
            except (ValueError, TypeError):
                problem = '保存的密钥列表格式异常，原记录已保留。此列表不可修改，其他服务不受影响。'
                editor.load(None)
            self.errors[provider].setText(problem)
            self.errors[provider].setVisible(bool(problem))
            editor.setEnabled(not problem)
        self._has_gemini = any(
            key in config for key in (GEMINI_KEYS_CONFIG_KEY, 'gemini_api_key', GEMINI_STATUSES_CONFIG_KEY)
        )
        self.gemini_editor.load_config(config)
        self._gemini_loaded_snapshot = deepcopy(self.gemini_editor.get_config())
        self._update_counts()

    def _update_counts(self):
        total = 0
        for provider, name in PROVIDER_NAMES.items():
            count = len(self.editors[provider].pool['items'])
            total += count
            self.service.setItemText(self.service.findData(provider), f'{name}（{count} 个 Key）')
        gemini_count = len(self.gemini_editor.keys())
        gemini_index = self.service.findData('gemini')
        if gemini_index >= 0:
            self.service.setItemText(gemini_index, f'Gemini（{gemini_count} 个 Key）')
        if gemini_count:
            self.count.setText(f'共保存 {total} 个可读取的 Key，另含 {gemini_count} 个 Gemini Key（不含环境变量）。')
        else:
            self.count.setText(f'共保存 {total} 个可读取的 Key（不含环境变量）。')

    def update_config(self, config):
        gemini_cfg = self.gemini_editor.get_config()
        gemini_changed = gemini_cfg != self._gemini_loaded_snapshot
        if self._has_gemini or gemini_changed or GEMINI_KEYS_CONFIG_KEY in config or GEMINI_STATUSES_CONFIG_KEY in config:
            config[GEMINI_KEYS_CONFIG_KEY] = gemini_cfg[GEMINI_KEYS_CONFIG_KEY]
            config[GEMINI_STATUSES_CONFIG_KEY] = gemini_cfg[GEMINI_STATUSES_CONFIG_KEY]
            self._gemini_loaded_snapshot = deepcopy(gemini_cfg)
        source = config.get(KEYS_CONFIG_KEY, self._loaded_pools)
        if not isinstance(source, dict):
            if any(editor.dirty for editor in self.editors.values()):
                raise ValueError('密钥配置格式异常，未覆盖原记录。')
            if self._has_pools and KEYS_CONFIG_KEY not in config:
                config[KEYS_CONFIG_KEY] = deepcopy(source)
            return
        pools = deepcopy(source)
        updated = []
        for provider, editor in self.editors.items():
            if not editor.dirty:
                continue
            value = editor.value()
            if pools.get(provider) not in (editor.original, editor.exported_value, value):
                raise ValueError('该服务商的密钥列表已被其他窗口修改，请重新打开程序设置。')
            if value is None:
                pools.pop(provider, None)
            else:
                pools[provider] = value
            updated.append((editor, value))
        # Project the entire field into the fresh settings dictionary, even
        # when removing the last Key. The host merges against disk on save.
        if pools or self._has_pools or KEYS_CONFIG_KEY in config or updated:
            config[KEYS_CONFIG_KEY] = pools
        for editor, value in updated:
            editor.exported_value = deepcopy(value)
