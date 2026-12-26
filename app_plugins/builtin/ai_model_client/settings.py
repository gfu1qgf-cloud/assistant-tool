from copy import deepcopy
import os

from qt_compat import QtCore, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from model.AIProviderKeys import PROVIDER_NAMES
from model.LocalLLMClient import (
    LOCAL_CONFIG_KEY, default_local_settings, normalize_local_settings, validate_loopback_url,
)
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
        tip = WrappedHint("设置试用台的模型筛选、本地模型路径和使用偏好。云端服务 Key 请在主程序的密钥管理中维护。", self.widget)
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
            'local': '支持直接加载已下载的 GGUF 模型（如 Gemma 4 12B）、HuggingFace 本地目录（safetensors），或连接本机回环推理服务（Ollama / LM Studio / llama-server）。完全离线可用，不消耗 API 额度。',
        }
        for provider in ('openai', 'gemini', 'mistral', 'openrouter', 'cloudflare', 'groq', 'local'):
            if provider == 'gemini':
                title = 'Gemini'
            elif provider == 'local':
                title = '本地模型'
            else:
                title = PROVIDER_NAMES[provider]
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
            if provider == 'local':
                self._build_local_page(page, body)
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

    def _build_local_page(self, page, body):
        self.local_paths_list = QtWidgets.QListWidget(page)
        self.local_paths_list.setMinimumHeight(110)
        self.local_paths_list.setMaximumHeight(160)
        body.addWidget(self.local_paths_list)

        btn_row = QtWidgets.QHBoxLayout()
        add_file_btn = QtWidgets.QPushButton("＋ 添加 .gguf 文件…", page)
        add_dir_btn = QtWidgets.QPushButton("＋ 添加模型目录…", page)
        remove_btn = QtWidgets.QPushButton("移除选中", page)
        add_file_btn.clicked.connect(self._add_local_file)
        add_dir_btn.clicked.connect(self._add_local_dir)
        remove_btn.clicked.connect(self._remove_local_item)
        btn_row.addWidget(add_file_btn)
        btn_row.addWidget(add_dir_btn)
        btn_row.addWidget(remove_btn)
        btn_row.addStretch(1)
        body.addLayout(btn_row)

        form = QtWidgets.QFormLayout()
        server_row = QtWidgets.QHBoxLayout()
        self.llama_server_edit = QtWidgets.QLineEdit(page)
        self.llama_server_edit.setPlaceholderText("留空则自动查找系统 PATH 中的 llama-server.exe")
        browse_bin = QtWidgets.QPushButton("浏览…", page)
        browse_bin.clicked.connect(self._browse_llama_server)
        server_row.addWidget(self.llama_server_edit, 1)
        server_row.addWidget(browse_bin)
        form.addRow("llama-server 路径：", server_row)

        self.local_server_url = QtWidgets.QLineEdit(page)
        self.local_server_url.setPlaceholderText("可选，仅限本机 127.0.0.1 / localhost OpenAI 兼容端点（如 Ollama / LM Studio）")
        form.addRow("本机兼容服务：", self.local_server_url)

        perf_row = QtWidgets.QHBoxLayout()
        self.local_ctx = QtWidgets.QSpinBox(page)
        self.local_ctx.setRange(1024, 131072)
        self.local_ctx.setSingleStep(1024)
        self.local_ctx.setPrefix("上下文 ")
        self.local_gpu_layers = QtWidgets.QSpinBox(page)
        self.local_gpu_layers.setRange(-1, 256)
        self.local_gpu_layers.setSpecialValueText("GPU 自动/全层")
        self.local_gpu_layers.setPrefix("GPU层 ")
        self.local_threads = QtWidgets.QSpinBox(page)
        self.local_threads.setRange(0, 128)
        self.local_threads.setSpecialValueText("线程 自动")
        self.local_threads.setPrefix("线程 ")
        perf_row.addWidget(self.local_ctx)
        perf_row.addWidget(self.local_gpu_layers)
        perf_row.addWidget(self.local_threads)
        perf_row.addStretch(1)
        form.addRow("推理参数：", perf_row)
        body.addLayout(form)

    def _append_local_entry(self, kind, path):
        norm = os.path.normpath(str(path).strip())
        if not norm:
            return
        for idx in range(self.local_paths_list.count()):
            existing = self.local_paths_list.item(idx).data(QtCore.Qt.ItemDataRole.UserRole)
            if existing and existing[1].casefold() == norm.casefold():
                return
        prefix = "[文件] " if kind == "file" else "[目录] "
        item = QtWidgets.QListWidgetItem(prefix + norm)
        item.setData(QtCore.Qt.ItemDataRole.UserRole, (kind, norm))
        self.local_paths_list.addItem(item)

    def _add_local_file(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(
            self.widget, "选择已下载的 GGUF 模型文件", "", "GGUF 模型 (*.gguf);;所有文件 (*)"
        )
        for p in paths:
            self._append_local_entry("file", p)

    def _add_local_dir(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(self.widget, "选择模型所在文件夹或 HuggingFace 模型目录")
        if folder:
            self._append_local_entry("dir", folder)

    def _remove_local_item(self):
        row = self.local_paths_list.currentRow()
        if row >= 0:
            self.local_paths_list.takeItem(row)

    def _browse_llama_server(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self.widget, "选择 llama-server 可执行文件", "", "可执行文件 (*.exe);;所有文件 (*)"
        )
        if path:
            self.llama_server_edit.setText(os.path.normpath(path))

    def _collect_local_settings(self):
        model_files = []
        model_dirs = []
        for idx in range(self.local_paths_list.count()):
            data = self.local_paths_list.item(idx).data(QtCore.Qt.ItemDataRole.UserRole)
            if not data:
                continue
            kind, path = data
            if kind == "file":
                model_files.append(path)
            else:
                model_dirs.append(path)
        raw_url = self.local_server_url.text().strip()
        validated_url = validate_loopback_url(raw_url) if raw_url else ""
        return normalize_local_settings({
            "model_files": model_files,
            "model_dirs": model_dirs,
            "llama_server_path": self.llama_server_edit.text().strip(),
            "server_url": validated_url,
            "ctx_size": self.local_ctx.value(),
            "gpu_layers": self.local_gpu_layers.value(),
            "threads": self.local_threads.value(),
        })

    def load_config(self, config):
        settings = config.get(CONFIG_KEY) or {}
        settings = settings if isinstance(settings, dict) else {}
        self._loaded_settings = deepcopy(settings)
        self.free_only.setChecked(settings.get("free_only", True))
        self.foreign_only.setChecked(settings.get("foreign_only", True))
        self.cf_free_only.setChecked(settings.get("cf_free_only", True))
        self.account.setText(str(settings.get("cloudflare_account_id") or ""))
        local_cfg = normalize_local_settings(settings.get(LOCAL_CONFIG_KEY) or default_local_settings())
        self.local_paths_list.clear()
        for p in local_cfg["model_files"]:
            self._append_local_entry("file", p)
        for p in local_cfg["model_dirs"]:
            self._append_local_entry("dir", p)
        self.llama_server_edit.setText(local_cfg["llama_server_path"])
        self.local_server_url.setText(local_cfg["server_url"])
        self.local_ctx.setValue(local_cfg["ctx_size"])
        self.local_gpu_layers.setValue(local_cfg["gpu_layers"])
        self.local_threads.setValue(local_cfg["threads"])

    def _change_service(self, index):
        self.pages.setCurrentIndex(index)
        provider = self.service.currentData()
        self.manage_button.setVisible(provider != 'local')
        self.manage_button.setText('管理已有 Gemini 密钥…' if provider == 'gemini'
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
        raw_url = self.local_server_url.text().strip()
        if raw_url:
            validate_loopback_url(raw_url)

    def update_config(self, config):
        self.validate()
        previous = config.get(CONFIG_KEY, self._loaded_settings)
        settings = dict(previous) if isinstance(previous, dict) else {}
        settings.update(
            free_only=self.free_only.isChecked(),
            foreign_only=self.foreign_only.isChecked(),
            cf_free_only=self.cf_free_only.isChecked(),
            cloudflare_account_id=self.account.text().strip().lower(),
            **{LOCAL_CONFIG_KEY: self._collect_local_settings()},
        )
        config[CONFIG_KEY] = settings
