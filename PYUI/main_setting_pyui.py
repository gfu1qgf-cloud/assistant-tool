from model.AppDataStorage import data_io, data_file, data_directory
from app_paths import APP_ROOT, DATA_ROOT

CONFIG_PATH = 'config.json' if DATA_ROOT == APP_ROOT else str(DATA_ROOT / 'config.json')
import copy
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from PYUI.gemini_keys_pyui import GeminiKeysEditor
from PYUI.ai_service_keys_pyui import AIServiceKeysPage
from PYUI.settings_navigation import SettingsNavigation
from qt_compat import QMessageBox

from QTUI.main_setting_ui import Ui_MainSettingDialog
from PYUI.task_schema_pyui import TaskTableSchemaDialog
from model.GlobalHotkey import (
    CHROME_NEXT_HOTKEY_CONFIG_KEY,
    DEFAULT_CHROME_NEXT_HOTKEY,
    DEFAULT_LOAD_TASK_HOTKEY,
    DEFAULT_TASK_RESULT_HOTKEY,
    LOAD_TASK_HOTKEY_CONFIG_KEY,
    TASK_RESULT_HOTKEY_CONFIG_KEY,
    normalize_hotkey_sequence,
)
from model.AppTheme import (
    DEFAULT_UI_THEME,
    THEME_CHOICES,
    UI_THEME_CONFIG_KEY,
    normalize_ui_theme,
)
from model.ConfigHotReload import merge_runtime_changes
from model.DriveUploadQueue import MAX_UPLOAD_WORKERS, UPLOAD_WORKERS_KEY, upload_workers
from model.TransferConcurrency import FILE_TRANSFER_CONFIG_KEY
from model.TaskIdentity import DEFAULT_CREATOR_KEY, DEFAULT_CREATOR_LOCATION, migrate_task_identity
from model.BackgroundTaskSettings import CONFIG_KEY as BACKGROUND_TASKS_CONFIG_KEY
from model.ExternalResources import CONFIG_KEY as RESOURCE_DIRECTORY_KEY, default_resource_root, validate_resource_root
from model.TaskFileDrop import KEEP_ARCHIVE_FOLDERS_KEY
from model.OfflineMode import OFFLINE_CONFIG_KEY, is_offline, offline_setting
from model.ApiKeyHelper import (
    API_KEY_STATUSES_CONFIG_KEY,
    api_key_id,
    describe_api_key_status,
    normalize_api_keys,
    prune_api_key_statuses,
)
from model.AudioSettings import (
    AudioSettingsError,
    audio_profile_voice_count,
    build_audio_profile,
    extra_settings_json,
    normalize_audio_settings,
    voice_lines_from_profile,
)
from model.FlowParameterGuard import (
    FLOW_ASPECT_RATIOS,
    FLOW_DURATIONS,
    FLOW_GENERATION_MODES,
    FLOW_GUARD_CONFIG_KEY,
    FLOW_KEEP_ORIGINAL,
    FLOW_MODELS,
    FLOW_OUTPUT_COUNTS,
    FLOW_RESOLUTIONS,
    FLOW_VIDEO_TYPES,
    normalize_flow_guard_settings,
)
from model.TaskResultOrganizer import (
    config_bool as task_result_config_bool,
    config_list as task_result_config_list,
    config_str as task_result_config_str,
    load_effective_config as load_task_result_config,
    migrate_legacy_task_result_config,
)
from model.TaskResultExporter import DEFAULT_OUTPUT_FILENAME_MAX_LENGTH
from model.TaskTableSchema import (
    FIELD_ORDER,
    SUBMISSION_FIELD_ORDER,
    TaskTableSchemaError,
    load_task_table_schema,
    save_task_table_schema,
)


from model.ConfigTransactions import config_file_lock, merge_latest_api_statuses
from model.ElevenLabsKeyPolicy import PREFERENCES, normalize_preferences


def _write_config_with_rolling_backups(config_path, config, retain=10, *, reset_api_key_ids=(), permission_updates=None):
    with config_file_lock(config_path):
        # Merge only worker-owned usage status, never keys or business fields.
        config = merge_latest_api_statuses(config_path, dict(config), reset_key_ids=reset_api_key_ids,
                                           permission_updates=permission_updates)
        if 'elevenlabs_api_keys' in config:
            config[API_KEY_STATUSES_CONFIG_KEY] = prune_api_key_statuses(
                config.get(API_KEY_STATUSES_CONFIG_KEY, {}), config['elevenlabs_api_keys'])
        return _write_config_with_rolling_backups_locked(config_path, config, retain)


def _write_config_with_rolling_backups_locked(config_path, config, retain=10):
    """Atomically save local settings and retain a small recovery history."""
    config_path = Path(config_path)
    if config_path.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = config_path.with_name(
            f"{config_path.name}.bak-settings-{stamp}"
        )
        data_io.copy2(config_path, backup_path)
        backups = sorted(
            config_path.parent.glob(f"{config_path.name}.bak-settings-*"),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        )
        for obsolete in backups[max(1, int(retain)):]:
            data_file(obsolete).unlink()

    temp_path = config_path.with_name(f"{config_path.name}.settings.tmp")
    try:
        with data_io.open(temp_path,"w", encoding="utf-8") as handle:
            handle.write(json.dumps(config, indent=4, ensure_ascii=False))
            handle.flush()
            os.fsync(handle.fileno())
        data_io.replace(temp_path, config_path)
    except Exception:
        try:
            data_file(temp_path).unlink()
        except FileNotFoundError:
            pass
        raise


class AudioProfileDialog(QtWidgets.QDialog):
    def __init__(
        self,
        existing_names=(),
        original_name="",
        profile=None,
        suggested_name="",
        parent=None,
    ):
        super().__init__(parent)
        self.existing_names = {
            str(name).strip().casefold()
            for name in existing_names
            if str(name).strip()
        }
        self.original_name = str(original_name or "").strip()
        self.result_name = ""
        self.result_profile = None
        profile = profile if isinstance(profile, dict) else {}
        self.original_profile = copy.deepcopy(profile)

        self.setWindowTitle("AI 语音生成配置")
        self.resize(620, 620)
        layout = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)

        self.name_edit = QtWidgets.QLineEdit()
        self.name_edit.setPlaceholderText("本地任务表格中的语音参数名称")
        self.model_combo = QtWidgets.QComboBox()
        self.model_combo.addItem("Microsoft Edge TTS", "edge")
        self.model_combo.addItem("ElevenLabs", "elevenlabs")
        self.model_combo.addItem("ElevenLabs v3", "elevenlabs3")
        self.sex_combo = QtWidgets.QComboBox()
        self.sex_combo.setEditable(True)
        self.sex_combo.addItems(["女声", "男声"])
        self.speed_spinbox = QtWidgets.QDoubleSpinBox()
        self.speed_spinbox.setRange(0.10, 4.00)
        self.speed_spinbox.setDecimals(2)
        self.speed_spinbox.setSingleStep(0.05)
        self.speed_spinbox.setValue(1.00)
        self.pitch_edit = QtWidgets.QLineEdit("+0Hz")
        self.pitch_edit.setPlaceholderText("例如 +0Hz 或 -20Hz")
        self.stability_spinbox = QtWidgets.QDoubleSpinBox()
        self.stability_spinbox.setRange(0.00, 1.00)
        self.stability_spinbox.setDecimals(2)
        self.stability_spinbox.setSingleStep(0.05)
        self.stability_spinbox.setValue(0.35)
        self.voices_edit = QtWidgets.QPlainTextEdit()
        self.voices_edit.setMinimumHeight(130)
        self.voice_help_label = WrappedHint()
        self.voice_help_label.setWordWrap(True)
        self.voice_help_label.setStyleSheet("color:#666;")
        self.extra_edit = QtWidgets.QPlainTextEdit()
        self.extra_edit.setMaximumHeight(110)
        self.extra_edit.setPlaceholderText("{}")

        form.addRow("配置名称：", self.name_edit)
        form.addRow("生成模型：", self.model_combo)
        form.addRow("性别/标签：", self.sex_combo)
        form.addRow("语速倍率：", self.speed_spinbox)
        form.addRow("音调：", self.pitch_edit)
        form.addRow("稳定性：", self.stability_spinbox)
        form.addRow("Voice ID 列表：", self.voices_edit)
        form.addRow("", self.voice_help_label)
        form.addRow("其他参数（JSON）：", self.extra_edit)
        layout.addLayout(form)

        note = WrappedHint(
            "常用参数使用上面的输入框维护；无法识别的新参数会保存在“其他参数”中，"
            "因此以后扩展 JSON 字段也不会在编辑时丢失。",
            self,
        )
        note.setWordWrap(True)
        note.setStyleSheet("color:#666;")
        layout.addWidget(note)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.model_combo.currentIndexChanged.connect(self._update_model_fields)
        self._load_profile(suggested_name or self.original_name, profile)

    @staticmethod
    def _number(value, default):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def _load_profile(self, name, profile):
        self.name_edit.setText(str(name or ""))
        model = str(profile.get("model") or "edge").strip()
        index = self.model_combo.findData(model)
        self.model_combo.setCurrentIndex(index if index >= 0 else 0)
        self.sex_combo.setEditText(str(profile.get("sex") or "女声"))
        self.speed_spinbox.setValue(self._number(profile.get("speed"), 1.0))
        self.pitch_edit.setText(str(profile.get("pitch") or "+0Hz"))
        self.stability_spinbox.setValue(
            self._number(profile.get("stability"), 0.35)
        )
        self.voices_edit.setPlainText(voice_lines_from_profile(profile))
        self.extra_edit.setPlainText(extra_settings_json(profile))
        self._update_model_fields()
        self.name_edit.setFocus()

    def _update_model_fields(self):
        model = self.model_combo.currentData()
        is_edge = model == "edge"
        is_elevenlabs = model == "elevenlabs"
        self.speed_spinbox.setEnabled(is_edge or is_elevenlabs)
        self.pitch_edit.setEnabled(is_edge)
        self.stability_spinbox.setEnabled(model == "elevenlabs3")
        self.voices_edit.setEnabled(not is_edge)
        if is_edge:
            self.voice_help_label.setText(
                "Edge TTS 目前根据“女声/男声”自动选择内置 Voice，不需要填写 Voice ID。"
            )
        elif is_elevenlabs:
            self.voice_help_label.setText(
                "每行一个 Voice ID；需要为某个 Voice 单独设置语速时，写成：Voice ID | 0.90"
            )
        else:
            self.voice_help_label.setText("每行填写一个 ElevenLabs v3 Voice ID。")

    def accept(self):
        name = self.name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "缺少名称", "请填写配置名称。")
            self.name_edit.setFocus()
            return
        folded_name = name.casefold()
        if (
            folded_name in self.existing_names
            and folded_name != self.original_name.casefold()
        ):
            QMessageBox.warning(self, "名称重复", "已经存在同名语音配置。")
            self.name_edit.setFocus()
            return
        try:
            profile = build_audio_profile(
                self.model_combo.currentData(),
                sex=self.sex_combo.currentText(),
                speed=self.speed_spinbox.value(),
                pitch=self.pitch_edit.text(),
                stability=self.stability_spinbox.value(),
                voice_lines=self.voices_edit.toPlainText(),
                extra_json=self.extra_edit.toPlainText(),
                original_profile=self.original_profile,
            )
        except (AudioSettingsError, TypeError, ValueError) as error:
            QMessageBox.warning(self, "配置无效", str(error))
            return
        self.result_name = name
        self.result_profile = profile
        super().accept()


class MainSettingDialog(QtWidgets.QDialog, Ui_MainSettingDialog):
    def __init__(self, parent=None, plugin_host=None):
        super(MainSettingDialog, self).__init__(parent)
        self.plugin_host = plugin_host
        self._chrome_managed_by_plugin = bool(
            plugin_host is not None
            and (plugin_host.plugin("chrome_launcher") is not None or
                 getattr(plugin_host.plugin('flow_assistant'), 'browser_launcher', None) is not None)
        )
        self._audio_managed_by_plugin = bool(
            plugin_host is not None
            and plugin_host.plugin("task_audio_subtitle") is not None
        )
        self.setupUi(self)
        if self._chrome_managed_by_plugin:
            # The old widgets remain as a source-run compatibility fallback,
            # but the installed application exposes this setting only through
            # the Chrome plugin page.
            self.chrome_hotkey_label.hide()
            self.chrome_hotkey_edit.hide()
            self.chrome_hotkey_help_label.hide()
        self._build_additional_hotkey_editors()
        self._build_appearance_tab()
        self._build_common_identity_tab()
        self._build_resource_storage_tab()
        self._build_background_tasks_tab()
        self._build_google_accounts_tab()
        self._build_network_tab()
        self._build_gemini_tab()
        self.ai_service_keys = AIServiceKeysPage(self.settingTabWidget)
        self.settingTabWidget.addTab(self.ai_service_keys, 'AI 服务密钥')
        self._build_elevenlabs_alignment_settings()
        self._build_flow_guard_tab()
        self.audio_settings = {}
        if self._audio_managed_by_plugin:
            audio_tab_index = self.settingTabWidget.indexOf(self.tab_3)
            if audio_tab_index >= 0:
                self.settingTabWidget.removeTab(audio_tab_index)
        else:
            self._build_audio_settings_editor()
        self._build_task_result_tab()
        self._build_task_schema_tab()
        self.plugin_settings_pages = []
        if self.plugin_host is not None:
            self.plugin_settings_pages = self.plugin_host.create_settings_pages(
                self,
                self.settingTabWidget,
            )
        self._build_settings_navigation()
        self.api_key_statuses = {}
        self._reset_api_key_ids = set()
        
        # 连接按钮信号
        self.ok_btn.clicked.connect(self.accept)
        self.cancel_btn.clicked.connect(self.reject)
        self.add_api_key_btn.clicked.connect(self.add_api_key)
        self.remove_api_key_btn.clicked.connect(self.remove_selected_api_keys)
        self.reset_api_key_status_btn.clicked.connect(self.reset_selected_api_key_statuses)
        self.elevenlabs_api_key_edit.returnPressed.connect(self.add_api_key)
        
        # 加载当前配置
        self.load_config()

    def _build_common_identity_tab(self):
        self.common_identity_tab = QtWidgets.QWidget(self.settingTabWidget)
        form = QtWidgets.QFormLayout(self.common_identity_tab)
        self.default_task_creator_edit = QtWidgets.QLineEdit(self.common_identity_tab)
        self.default_task_creator_edit.setPlaceholderText("与业务表格中的姓名一致，可留空")
        self.default_task_creator_edit.setToolTip("这是表格中的姓名，不是 Google 账号，也不是成品文件名里的人员代号。")
        form.addRow("默认任务制作人：", self.default_task_creator_edit)
        hint = WrappedHint(
            "每日数量、任务提交表和审核表共用这个姓名。任务表或审核表用不同姓名时，可在任务交付设置单独填写。"
            "只扫描网盘、本地统计或复制时，不要求填写。",
            self.common_identity_tab,
        )
        hint.setWordWrap(True)
        form.addRow(hint)
        self.settingTabWidget.addTab(self.common_identity_tab, "通用资料")

    def _build_settings_navigation(self):
        # The generated, empty sorting tab is an obsolete placeholder, not a
        # settings page. Existing editors and all configuration keys stay put.
        empty_index = self.settingTabWidget.indexOf(self.tab_2)
        if empty_index >= 0 and self.tab_2.layout() is None:
            self.settingTabWidget.removeTab(empty_index)
        self.settingTabWidget.setTabText(self.settingTabWidget.indexOf(self.tab_4), "ElevenLabs 密钥")
        self.settingTabWidget.setTabText(self.settingTabWidget.indexOf(self.gemini_keys_editor), "Gemini 密钥")
        if self.plugin_host is not None and self.plugin_host.plugin("task_delivery") is not None:
            self.task_result_tab.setProperty("settings_plugin_id", "task_delivery")
            self.task_result_tab.setProperty("settings_plugin_name", "任务交付")
            self.task_result_tab.setProperty("settings_page_id", "task_delivery.organize")
            self.settingTabWidget.setTabText(self.settingTabWidget.indexOf(self.task_result_tab), "任务交付")
        self.gridLayout.removeWidget(self.settingTabWidget)
        self.settings_navigation = SettingsNavigation(self.settingTabWidget, self)
        self.gridLayout.addWidget(self.settings_navigation, 0, 0, 1, 1)
        self.setWindowTitle("程序与插件设置")
        screen = self.screen()
        available = screen.availableGeometry() if screen is not None else QtCore.QRect(0, 0, 1200, 900)
        self.resize(min(1080, available.width() - 40), min(760, available.height() - 60))
        self.settingTabWidget.setCurrentWidget(self.appearance_tab)
    
    def load_config(self):
        """加载配置到界面"""
        hotkey = DEFAULT_CHROME_NEXT_HOTKEY
        task_result_hotkey = DEFAULT_TASK_RESULT_HOTKEY
        load_task_hotkey = DEFAULT_LOAD_TASK_HOTKEY
        flow_guard_settings = normalize_flow_guard_settings({})
        ui_theme = DEFAULT_UI_THEME
        config = load_task_result_config()
        try:
            migrate_legacy_task_result_config(CONFIG_PATH)
            if data_file(CONFIG_PATH).exists():
                with data_io.open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    config = load_task_result_config(json.load(f))
                    if not self._audio_managed_by_plugin:
                        self.audio_settings = normalize_audio_settings(
                            config.get("audio_settings", {})
                        )
                    api_keys = config.get('elevenlabs_api_keys')
                    if api_keys is None:
                        api_keys = config.get('elevenlabs_api_key', '')
                    self.api_key_statuses = config.get(
                        API_KEY_STATUSES_CONFIG_KEY, {}
                    )
                    if not isinstance(self.api_key_statuses, dict):
                        self.api_key_statuses = {}
                    self._api_key_preferences = normalize_preferences(config.get(PREFERENCES), api_keys)
                    for api_key in normalize_api_keys(api_keys):
                        self._append_api_key(api_key)
                    self._refresh_alignment_keys(str(config.get('elevenlabs_alignment_key_id') or ''))
                    hotkey = config.get(
                        CHROME_NEXT_HOTKEY_CONFIG_KEY,
                        DEFAULT_CHROME_NEXT_HOTKEY,
                    )
                    task_result_hotkey = config.get(
                        TASK_RESULT_HOTKEY_CONFIG_KEY,
                        DEFAULT_TASK_RESULT_HOTKEY,
                    )
                    load_task_hotkey = config.get(
                        LOAD_TASK_HOTKEY_CONFIG_KEY,
                        DEFAULT_LOAD_TASK_HOTKEY,
                    )
                    flow_guard_settings = normalize_flow_guard_settings(
                        config.get(FLOW_GUARD_CONFIG_KEY)
                    )
                    ui_theme = normalize_ui_theme(config.get(UI_THEME_CONFIG_KEY))
            self._load_task_result_config(config)
        except Exception as e:
            print(f"加载配置失败: {e}")
            self._load_task_result_config(config)
        if not self._audio_managed_by_plugin:
            self._refresh_audio_settings_table()
        try:
            hotkey = normalize_hotkey_sequence(hotkey)
        except ValueError:
            hotkey = DEFAULT_CHROME_NEXT_HOTKEY
        self.chrome_hotkey_edit.setKeySequence(QtGui.QKeySequence(hotkey))
        try:
            task_result_hotkey = normalize_hotkey_sequence(task_result_hotkey)
        except ValueError:
            task_result_hotkey = DEFAULT_TASK_RESULT_HOTKEY
        self.task_result_hotkey_edit.setKeySequence(
            QtGui.QKeySequence(task_result_hotkey)
        )
        try:
            load_task_hotkey = normalize_hotkey_sequence(load_task_hotkey)
        except ValueError:
            load_task_hotkey = DEFAULT_LOAD_TASK_HOTKEY
        self.load_task_hotkey_edit.setKeySequence(QtGui.QKeySequence(load_task_hotkey))
        self._load_flow_guard_settings(flow_guard_settings)
        self.gemini_keys_editor.load_config(config)
        self.ai_service_keys.load_config(config)
        theme_index = self.ui_theme_combo.findData(ui_theme)
        self.ui_theme_combo.setCurrentIndex(max(0, theme_index))
        if self.plugin_host is not None:
            self.plugin_host.load_settings_pages(config)
        self.config_hot_reload_checkbox.setChecked(config.get('config_hot_reload', {}).get('enabled', True))
        self.offline_mode_checkbox.setChecked(offline_setting(config.get(OFFLINE_CONFIG_KEY, False)))
        self.background_task_settings.set_settings(config.get(BACKGROUND_TASKS_CONFIG_KEY))
        self.background_task_settings.set_transfer_settings(config)
        self.task_drop_keep_archive_folders_checkbox.setChecked(config.get(KEEP_ARCHIVE_FOLDERS_KEY) is True)
        resource_root = config.get(RESOURCE_DIRECTORY_KEY)
        self.external_resource_edit.setText(resource_root if isinstance(resource_root, str) else "")
        self._config_form_baseline = copy.deepcopy(self.get_config())
        if self.background_task_settings.invalid:
            self._config_form_baseline[BACKGROUND_TASKS_CONFIG_KEY]=copy.deepcopy(config.get(BACKGROUND_TASKS_CONFIG_KEY))
        self._config_form_baseline[API_KEY_STATUSES_CONFIG_KEY] = copy.deepcopy(self.api_key_statuses)
        self._config_disk_baseline = migrate_task_identity(
            data_file(CONFIG_PATH).read_json(encoding='utf-8-sig') if data_file(CONFIG_PATH).exists() else {}
        )

    def _build_additional_hotkey_editors(self):
        insert_index = max(0, self.hotkey_layout.count() - 1)

        self.task_result_hotkey_label = QtWidgets.QLabel(
            '整理任务结果的全局快捷键：',
            self.hotkey_tab,
        )
        self.task_result_hotkey_edit = QtWidgets.QKeySequenceEdit(self.hotkey_tab)
        self.task_result_hotkey_help_label = WrappedHint(
            '在其他软件中也可直接开始整理与上传；任务正在运行时不会重复启动。',
            self.hotkey_tab,
        )
        self.task_result_hotkey_help_label.setWordWrap(True)

        self.load_task_hotkey_label = QtWidgets.QLabel(
            '加载当前任务的全局快捷键：',
            self.hotkey_tab,
        )
        self.load_task_hotkey_edit = QtWidgets.QKeySequenceEdit(self.hotkey_tab)
        self.load_task_hotkey_help_label = WrappedHint(
            '按主界面当前的任务路径和目标日期重新加载任务列表。',
            self.hotkey_tab,
        )
        self.load_task_hotkey_help_label.setWordWrap(True)

        for widget in (
            self.task_result_hotkey_label,
            self.task_result_hotkey_edit,
            self.task_result_hotkey_help_label,
            self.load_task_hotkey_label,
            self.load_task_hotkey_edit,
            self.load_task_hotkey_help_label,
        ):
            self.hotkey_layout.insertWidget(insert_index, widget)
            insert_index += 1

    def _build_flow_guard_tab(self):
        self.flow_guard_tab = QtWidgets.QWidget(self.settingTabWidget)
        layout = QtWidgets.QVBoxLayout(self.flow_guard_tab)

        self.flow_guard_enabled_checkbox = QtWidgets.QCheckBox(
            "启用 Flow 参数守卫",
            self.flow_guard_tab,
        )
        self.flow_guard_enabled_checkbox.setToolTip(
            "由本程序统一检查所有普通 Chrome 窗口，不需要为每个浏览器配置安装插件"
        )
        layout.addWidget(self.flow_guard_enabled_checkbox)

        form = QtWidgets.QFormLayout()

        def create_target_combo(options):
            combo = QtWidgets.QComboBox(self.flow_guard_tab)
            combo.addItems([FLOW_KEEP_ORIGINAL, *options])
            combo.setToolTip("选择“保持原样”时，守卫不会修改这一项")
            return combo

        self.flow_guard_generation_mode_combo = create_target_combo(
            FLOW_GENERATION_MODES
        )
        form.addRow("模式：", self.flow_guard_generation_mode_combo)

        self.flow_guard_video_type_combo = create_target_combo(FLOW_VIDEO_TYPES)
        form.addRow("视频类型：", self.flow_guard_video_type_combo)

        self.flow_guard_aspect_ratio_combo = create_target_combo(
            FLOW_ASPECT_RATIOS
        )
        form.addRow("宽高比：", self.flow_guard_aspect_ratio_combo)

        self.flow_guard_model_combo = create_target_combo(FLOW_MODELS)
        form.addRow("模型：", self.flow_guard_model_combo)

        self.flow_guard_resolution_combo = create_target_combo(FLOW_RESOLUTIONS)
        form.addRow("视频分辨率：", self.flow_guard_resolution_combo)

        self.flow_guard_duration_combo = create_target_combo(FLOW_DURATIONS)
        form.addRow("视频时长：", self.flow_guard_duration_combo)

        self.flow_guard_output_count_combo = create_target_combo(
            FLOW_OUTPUT_COUNTS
        )
        form.addRow("输出数量：", self.flow_guard_output_count_combo)

        self.flow_guard_poll_spinbox = QtWidgets.QDoubleSpinBox(self.flow_guard_tab)
        self.flow_guard_poll_spinbox.setRange(0.5, 30.0)
        self.flow_guard_poll_spinbox.setDecimals(1)
        self.flow_guard_poll_spinbox.setSingleStep(0.5)
        self.flow_guard_poll_spinbox.setSuffix(" 秒")
        form.addRow("检查间隔：", self.flow_guard_poll_spinbox)
        layout.addLayout(form)

        self.flow_guard_new_page_checkbox = QtWidgets.QCheckBox(
            "主动展开设置检查（不推荐）",
            self.flow_guard_tab,
        )
        self.flow_guard_new_page_checkbox.setToolTip(
            "默认关闭。开启后会在进入 Flow 项目时短暂展开设置并立即收起；"
            "为避免干扰网页生成，建议保持关闭，手动展开设置时仍会自动纠正"
        )
        layout.addWidget(self.flow_guard_new_page_checkbox)

        help_label = WrappedHint(
            "仅处理标题中包含“Google Flow”的 Chrome 窗口。每一项都可以设为"
            "“保持原样”；Flow 会根据模式和模型只显示兼容选项，当前不可用的目标"
            "会跳过。发生自动修正时，会在主程序日志和系统通知中留下记录。",
            self.flow_guard_tab,
        )
        help_label.setWordWrap(True)
        help_label.setStyleSheet("color:#666;")
        layout.addWidget(help_label)
        layout.addStretch(1)
        self.settingTabWidget.addTab(self.flow_guard_tab, "Flow 守卫")

        self.flow_guard_enabled_checkbox.toggled.connect(
            self._update_flow_guard_enabled_state
        )

    def _update_flow_guard_enabled_state(self):
        enabled = self.flow_guard_enabled_checkbox.isChecked()
        for widget in (
            self.flow_guard_generation_mode_combo,
            self.flow_guard_video_type_combo,
            self.flow_guard_aspect_ratio_combo,
            self.flow_guard_model_combo,
            self.flow_guard_resolution_combo,
            self.flow_guard_duration_combo,
            self.flow_guard_output_count_combo,
            self.flow_guard_poll_spinbox,
            self.flow_guard_new_page_checkbox,
        ):
            widget.setEnabled(enabled)

    def _load_flow_guard_settings(self, settings):
        settings = normalize_flow_guard_settings(settings)
        self.flow_guard_enabled_checkbox.setChecked(settings["enabled"])
        self.flow_guard_generation_mode_combo.setCurrentText(
            settings["generation_mode"]
        )
        self.flow_guard_video_type_combo.setCurrentText(settings["video_type"])
        self.flow_guard_aspect_ratio_combo.setCurrentText(settings["aspect_ratio"])
        self.flow_guard_model_combo.setCurrentText(settings["model"])
        self.flow_guard_resolution_combo.setCurrentText(settings["resolution"])
        self.flow_guard_duration_combo.setCurrentText(settings["duration"])
        self.flow_guard_output_count_combo.setCurrentText(
            settings["output_count"]
        )
        self.flow_guard_poll_spinbox.setValue(settings["poll_seconds"])
        self.flow_guard_new_page_checkbox.setChecked(
            settings["actively_open_settings"]
        )
        self._update_flow_guard_enabled_state()

    def _get_flow_guard_settings(self):
        return normalize_flow_guard_settings(
            {
                "enabled": self.flow_guard_enabled_checkbox.isChecked(),
                "generation_mode": (
                    self.flow_guard_generation_mode_combo.currentText()
                ),
                "video_type": self.flow_guard_video_type_combo.currentText(),
                "aspect_ratio": self.flow_guard_aspect_ratio_combo.currentText(),
                "model": self.flow_guard_model_combo.currentText(),
                "resolution": self.flow_guard_resolution_combo.currentText(),
                "duration": self.flow_guard_duration_combo.currentText(),
                "output_count": (
                    self.flow_guard_output_count_combo.currentText()
                ),
                "poll_seconds": self.flow_guard_poll_spinbox.value(),
                "actively_open_settings": (
                    self.flow_guard_new_page_checkbox.isChecked()
                ),
            }
        )

    @staticmethod
    def _section_label(text, parent):
        label = QtWidgets.QLabel(text, parent)
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        return label

    def _build_audio_settings_editor(self):
        table = self.tableWidget
        table.setColumnCount(7)
        table.setHorizontalHeaderLabels(
            ["名称", "模型", "Voice 数量", "语速", "音调", "稳定性", "性别/标签"]
        )
        table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        table.verticalHeader().setVisible(False)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        table.doubleClicked.connect(
            lambda index: self.edit_audio_profile(index.row())
        )

        button_widget = QtWidgets.QWidget(self.tab_3)
        button_layout = QtWidgets.QHBoxLayout(button_widget)
        button_layout.setContentsMargins(0, 0, 0, 0)
        self.add_audio_profile_btn = QtWidgets.QPushButton("新增")
        self.edit_audio_profile_btn = QtWidgets.QPushButton("查看/编辑")
        self.copy_audio_profile_btn = QtWidgets.QPushButton("复制")
        self.remove_audio_profile_btn = QtWidgets.QPushButton("删除")
        button_layout.addWidget(self.add_audio_profile_btn)
        button_layout.addWidget(self.edit_audio_profile_btn)
        button_layout.addWidget(self.copy_audio_profile_btn)
        button_layout.addWidget(self.remove_audio_profile_btn)
        button_layout.addStretch()
        self.gridLayout_2.addWidget(button_widget, 1, 0)

        help_label = WrappedHint(
            "双击配置可查看或修改。这里保存的名称应与本地任务表格中的语音参数完全一致。",
            self.tab_3,
        )
        help_label.setWordWrap(True)
        help_label.setStyleSheet("color:#666;")
        self.gridLayout_2.addWidget(help_label, 2, 0)

        self.add_audio_profile_btn.clicked.connect(self.add_audio_profile)
        self.edit_audio_profile_btn.clicked.connect(
            lambda: self.edit_audio_profile()
        )
        self.copy_audio_profile_btn.clicked.connect(self.copy_audio_profile)
        self.remove_audio_profile_btn.clicked.connect(self.remove_audio_profile)
        table.itemSelectionChanged.connect(self._update_audio_profile_buttons)
        self._update_audio_profile_buttons()

    @staticmethod
    def _audio_number_text(value):
        try:
            return "{:g}".format(float(value))
        except (TypeError, ValueError):
            return ""

    def _refresh_audio_settings_table(self, selected_name=""):
        table = self.tableWidget
        table.setRowCount(0)
        selected_row = -1
        for row, (name, profile) in enumerate(self.audio_settings.items()):
            table.insertRow(row)
            values = (
                name,
                str(profile.get("model") or ""),
                str(audio_profile_voice_count(profile)),
                self._audio_number_text(profile.get("speed")),
                str(profile.get("pitch") or ""),
                self._audio_number_text(profile.get("stability")),
                str(profile.get("sex") or ""),
            )
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                if column in (2, 3, 4, 5):
                    item.setTextAlignment(QtCore.Qt.AlignCenter)
                table.setItem(row, column, item)
            if name == selected_name:
                selected_row = row
        if selected_row >= 0:
            table.selectRow(selected_row)
            table.scrollToItem(table.item(selected_row, 0))
        self._update_audio_profile_buttons()

    def _selected_audio_profile_name(self):
        row = self.tableWidget.currentRow()
        if row < 0:
            return ""
        item = self.tableWidget.item(row, 0)
        return item.text() if item is not None else ""

    def _update_audio_profile_buttons(self):
        has_selection = bool(self._selected_audio_profile_name())
        self.edit_audio_profile_btn.setEnabled(has_selection)
        self.copy_audio_profile_btn.setEnabled(has_selection)
        self.remove_audio_profile_btn.setEnabled(has_selection)

    def _open_audio_profile_dialog(
        self,
        original_name="",
        profile=None,
        suggested_name="",
    ):
        dialog = AudioProfileDialog(
            existing_names=self.audio_settings,
            original_name=original_name,
            profile=profile,
            suggested_name=suggested_name,
            parent=self,
        )
        if dialog.exec() != QtWidgets.QDialog.Accepted:
            return None
        return dialog.result_name, dialog.result_profile

    def add_audio_profile(self):
        result = self._open_audio_profile_dialog(suggested_name="新语音配置")
        if result is None:
            return
        name, profile = result
        self.audio_settings[name] = profile
        self._refresh_audio_settings_table(name)

    def edit_audio_profile(self, row=None):
        if isinstance(row, int) and row >= 0:
            self.tableWidget.selectRow(row)
        original_name = self._selected_audio_profile_name()
        if not original_name:
            return
        result = self._open_audio_profile_dialog(
            original_name=original_name,
            profile=self.audio_settings[original_name],
        )
        if result is None:
            return
        name, profile = result
        updated = {}
        for existing_name, existing_profile in self.audio_settings.items():
            if existing_name == original_name:
                updated[name] = profile
            else:
                updated[existing_name] = existing_profile
        self.audio_settings = updated
        self._refresh_audio_settings_table(name)

    def copy_audio_profile(self):
        original_name = self._selected_audio_profile_name()
        if not original_name:
            return
        suggested_name = "{} - 副本".format(original_name)
        suffix = 2
        while suggested_name.casefold() in {
            name.casefold() for name in self.audio_settings
        }:
            suggested_name = "{} - 副本 {}".format(original_name, suffix)
            suffix += 1
        result = self._open_audio_profile_dialog(
            profile=copy.deepcopy(self.audio_settings[original_name]),
            suggested_name=suggested_name,
        )
        if result is None:
            return
        name, profile = result
        self.audio_settings[name] = profile
        self._refresh_audio_settings_table(name)

    def remove_audio_profile(self):
        name = self._selected_audio_profile_name()
        if not name:
            return
        answer = QMessageBox.question(
            self,
            "删除语音配置",
            "确定删除“{}”吗？\n引用这个名称的任务将无法生成音频。".format(name),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        self.audio_settings.pop(name, None)
        self._refresh_audio_settings_table()

    def _build_task_result_tab(self):
        self.resize(max(self.width(), 860), max(self.height(), 680))
        self.task_result_tab = QtWidgets.QWidget()
        tab_layout = QtWidgets.QVBoxLayout(self.task_result_tab)

        scroll = QtWidgets.QScrollArea(self.task_result_tab)
        self.task_result_scroll = scroll
        scroll.setWidgetResizable(True)
        scroll_content = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(scroll_content)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        form.setLabelAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)

        form.addRow(self._section_label('流程', scroll_content))
        self.task_result_run_export_checkbox = QtWidgets.QCheckBox('整理本地结果文件')
        self.task_result_run_upload_checkbox = QtWidgets.QCheckBox('上传到 Google Drive')
        self.task_result_only_changed_checkbox = QtWidgets.QCheckBox('只上传本次新增或更新的文件')
        self.task_result_open_dir_checkbox = QtWidgets.QCheckBox('完成后打开 result 目录')
        self.task_result_wsp_checkbox = QtWidgets.QCheckBox('同时整理 WSP 版本')
        flow_widget = QtWidgets.QWidget(scroll_content)
        flow_layout = QtWidgets.QGridLayout(flow_widget)
        flow_layout.setContentsMargins(0, 0, 0, 0)
        flow_layout.addWidget(self.task_result_run_export_checkbox, 0, 0)
        flow_layout.addWidget(self.task_result_run_upload_checkbox, 0, 1)
        flow_layout.addWidget(self.task_result_only_changed_checkbox, 1, 0)
        flow_layout.addWidget(self.task_result_open_dir_checkbox, 1, 1)
        flow_layout.addWidget(self.task_result_wsp_checkbox, 2, 0)
        form.addRow(flow_widget)
        self.task_result_filename_max_length_spinbox = QtWidgets.QSpinBox()
        self.task_result_filename_max_length_spinbox.setRange(0, 255)
        self.task_result_filename_max_length_spinbox.setSpecialValueText(
            '不限制（旧规则）'
        )
        self.task_result_filename_max_length_spinbox.setSuffix(' 个字符')
        self.task_result_filename_max_length_spinbox.setToolTip(
            '包含扩展名；默认 50。新生成的成品采用短名称，同目录已存在的旧长名称会继续识别，'
            '不会因此重复整理或上传。'
        )
        form.addRow(
            '成品文件名上限：',
            self.task_result_filename_max_length_spinbox,
        )

        form.addRow(self._section_label('视频审核与分流', scroll_content))
        self.task_result_detection_checkbox = QtWidgets.QCheckBox('检测视频中的目标元素并分流')
        self.task_result_detection_mode_combo = QtWidgets.QComboBox()
        self.task_result_detection_mode_combo.addItem('每次运行时询问', 'ask')
        self.task_result_detection_mode_combo.addItem('AI 自动检测', 'ai')
        self.task_result_detection_mode_combo.addItem('不检测，全部按未命中处理', 'skip')
        self.task_result_detection_mode_combo.addItem('逐个人工审核抽帧图', 'manual')
        self.task_result_review_confidence_spinbox = QtWidgets.QDoubleSpinBox()
        self.task_result_review_confidence_spinbox.setRange(0.0, 1.0)
        self.task_result_review_confidence_spinbox.setSingleStep(0.05)
        self.task_result_review_confidence_spinbox.setDecimals(2)
        self.task_result_failure_review_checkbox = QtWidgets.QCheckBox('检测失败时放入审核目录')
        self.task_result_review_folder_edit = QtWidgets.QLineEdit()
        form.addRow('', self.task_result_detection_checkbox)
        form.addRow('检测方式：', self.task_result_detection_mode_combo)
        form.addRow('判定阈值：', self.task_result_review_confidence_spinbox)
        form.addRow('', self.task_result_failure_review_checkbox)
        form.addRow('审核目录名：', self.task_result_review_folder_edit)

        form.addRow(self._section_label('AI 检测', scroll_content))
        self.task_result_target_name_edit = QtWidgets.QLineEdit()
        self.task_result_target_name_edit.setPlaceholderText('例如：目标元素')
        self.task_result_target_description_edit = QtWidgets.QPlainTextEdit()
        self.task_result_target_description_edit.setMaximumHeight(80)
        self.task_result_target_description_edit.setPlaceholderText('说明需要识别什么，以及哪些相似情况不应命中')
        self.task_result_detection_rules_edit = QtWidgets.QPlainTextEdit()
        self.task_result_detection_rules_edit.setMaximumHeight(100)
        self.task_result_detection_rules_edit.setPlaceholderText('每行一条判定规则')
        self.task_result_positive_keywords_edit = QtWidgets.QLineEdit()
        self.task_result_positive_keywords_edit.setPlaceholderText('多个词用逗号或分号分隔')
        self.task_result_negative_keywords_edit = QtWidgets.QLineEdit()
        self.task_result_negative_keywords_edit.setPlaceholderText('多个词用逗号或分号分隔')
        self.task_result_ambiguous_keywords_edit = QtWidgets.QLineEdit()
        self.task_result_ambiguous_keywords_edit.setPlaceholderText('多个词用逗号或分号分隔')
        self.task_result_report_name_edit = QtWidgets.QLineEdit()
        self.task_result_report_name_edit.setPlaceholderText('视频检测报告.json')
        self.task_result_gemini_model_edit = QtWidgets.QLineEdit()
        form.addRow('目标名称：', self.task_result_target_name_edit)
        form.addRow('目标说明：', self.task_result_target_description_edit)
        form.addRow('判定规则：', self.task_result_detection_rules_edit)
        form.addRow('明确命中词：', self.task_result_positive_keywords_edit)
        form.addRow('排除词：', self.task_result_negative_keywords_edit)
        form.addRow('模糊描述词：', self.task_result_ambiguous_keywords_edit)
        form.addRow('检测报告名：', self.task_result_report_name_edit)
        form.addRow('Gemini 模型：', self.task_result_gemini_model_edit)

        form.addRow(self._section_label('视频压缩', scroll_content))
        self.task_result_compress_checkbox = QtWidgets.QCheckBox('上传前按关键词压缩视频')
        self.task_result_compress_keywords_edit = QtWidgets.QLineEdit()
        self.task_result_compress_keywords_edit.setPlaceholderText('多个关键词用逗号或分号分隔')
        self.task_result_shana_ffmpeg_edit = QtWidgets.QLineEdit()
        self.task_result_shana_preset_edit = QtWidgets.QLineEdit()
        form.addRow('', self.task_result_compress_checkbox)
        form.addRow('压缩关键词：', self.task_result_compress_keywords_edit)
        form.addRow('Shana 编码器：', self.task_result_shana_ffmpeg_edit)
        form.addRow('Shana 预设：', self.task_result_shana_preset_edit)

        form.addRow(self._section_label('上传目标', scroll_content))
        self.task_result_drive_folder_edit = QtWidgets.QLineEdit()
        self.task_result_drive_folder_edit.setPlaceholderText('Google Drive 文件夹链接或 ID')
        self.task_result_upload_date_edit = QtWidgets.QLineEdit()
        self.task_result_upload_date_edit.setPlaceholderText('留空自动判断，例如 0819')
        self.task_result_upload_slot_combo = QtWidgets.QComboBox()
        self.task_result_upload_slot_combo.addItem('自动判断', '')
        self.task_result_upload_slot_combo.addItem('01', '01')
        self.task_result_upload_slot_combo.addItem('02', '02')
        self.task_result_upload_slot_combo.addItem('03', '03')
        form.addRow('Drive 父目录：', self.task_result_drive_folder_edit)
        form.addRow('指定上传日期：', self.task_result_upload_date_edit)
        form.addRow('指定上传批次：', self.task_result_upload_slot_combo)
        self.task_result_upload_workers_spin = QtWidgets.QSpinBox(scroll_content)
        self.task_result_upload_workers_spin.setRange(1, MAX_UPLOAD_WORKERS)
        self.task_result_upload_workers_spin.setSuffix(' 路')
        self.task_result_upload_workers_spin.setToolTip(
            '默认 3 路，1 路为串行。适用于下次提交的任务交付和简易上传的本地文件。'
            '同名和跨批次覆盖、网盘链接复制及直链转存仍按顺序处理。')
        form.addRow('同时上传文件数：', self.task_result_upload_workers_spin)

        form.addRow(self._section_label('上传历史与版本', scroll_content))
        self.task_result_upload_history_checkbox = QtWidgets.QCheckBox(
            '保存每个视频的网盘链接和上传状态'
        )
        self.task_result_upload_history_days_spinbox = QtWidgets.QSpinBox()
        self.task_result_upload_history_days_spinbox.setRange(7, 365)
        self.task_result_upload_history_days_spinbox.setSuffix(' 天')
        self.task_result_replace_old_checkbox = QtWidgets.QCheckBox(
            '修改版确认写入任务表后，将同名旧版移入网盘回收站'
        )
        self.task_result_replace_old_checkbox.setToolTip(
            '只匹配去掉 [SHANA] 前缀后完全同名的视频；新链接未通过任务表读回校验时不会处理旧文件。'
        )
        form.addRow('', self.task_result_upload_history_checkbox)
        form.addRow('活跃记录保留：', self.task_result_upload_history_days_spinbox)
        form.addRow('', self.task_result_replace_old_checkbox)

        form.addRow(self._section_label('Google 表格', scroll_content))
        self.task_result_review_sheet_checkbox = QtWidgets.QCheckBox('自动填写云端审核表（默认关闭）')
        self.task_result_review_sheet_checkbox.setToolTip('默认保存到任务交付的“今日审核表”，由你复制粘贴。开启后，才自动写云端审核表。')
        self.task_result_review_sheet_url_edit = QtWidgets.QLineEdit()
        self.task_result_review_submitter_edit = QtWidgets.QLineEdit()
        self.task_result_review_monitor_checkbox = QtWidgets.QCheckBox(
            '监视审核结果并提醒'
        )
        self.task_result_review_monitor_minutes_spinbox = QtWidgets.QSpinBox()
        self.task_result_review_monitor_minutes_spinbox.setRange(1, 1440)
        self.task_result_review_monitor_minutes_spinbox.setSuffix(' 分钟')
        self.task_result_review_monitor_minutes_spinbox.setToolTip(
            '只在状态变化时弹出系统提醒，不会反复提醒同一个结果'
        )
        self.task_result_submission_sheet_checkbox = QtWidgets.QCheckBox('写入任务提交表格')
        self.task_result_submission_sheet_url_edit = QtWidgets.QLineEdit()
        self.task_result_submission_creator_edit = QtWidgets.QLineEdit()
        self.daily_quantity_sheet_url_edit = QtWidgets.QLineEdit()
        self.daily_quantity_auto_write_checkbox=QtWidgets.QCheckBox('自动填写云端每日数量表（默认关闭）')
        self.daily_quantity_auto_write_checkbox.setToolTip('关闭后统计结果保存在每日数量窗口的“当日填写表”，可自行复制。新统计操作读取此设置。')
        self.daily_quantity_sheet_url_edit.setPlaceholderText(
            'https://docs.google.com/spreadsheets/d/…/edit'
        )
        self.daily_quantity_sheet_url_edit.setToolTip(
            '每日数量统计目标表；只写日期下 12/18/24 点的分类数字格，不修改定额与合计。'
        )
        for editor in (self.task_result_submission_creator_edit, self.task_result_review_submitter_edit):
            editor.setToolTip(f'仅在这张表需要不同姓名时填写；留空使用「{DEFAULT_CREATOR_LOCATION}」。')

        def update_identity_placeholders(name):
            hint = f'留空使用：{name.strip()}' if name.strip() else '留空使用「通用资料」中的默认任务制作人'
            self.task_result_submission_creator_edit.setPlaceholderText(hint)
            self.task_result_review_submitter_edit.setPlaceholderText(hint)

        self.default_task_creator_edit.textChanged.connect(update_identity_placeholders)
        update_identity_placeholders(self.default_task_creator_edit.text())
        self.task_result_creator_marker_edit = QtWidgets.QLineEdit()
        form.addRow('', self.task_result_review_sheet_checkbox)
        form.addRow('审核表格链接：', self.task_result_review_sheet_url_edit)
        form.addRow('审核表专用提交人：', self.task_result_review_submitter_edit)
        form.addRow('', self.task_result_review_monitor_checkbox)
        form.addRow('审核检查间隔：', self.task_result_review_monitor_minutes_spinbox)
        form.addRow('', self.task_result_submission_sheet_checkbox)
        form.addRow('任务表格链接：', self.task_result_submission_sheet_url_edit)
        form.addRow('任务表专用制作人：', self.task_result_submission_creator_edit)
        form.addRow('每日数量表格：', self.daily_quantity_sheet_url_edit)
        form.addRow('', self.daily_quantity_auto_write_checkbox)
        form.addRow('文件名制作人标记：', self.task_result_creator_marker_edit)

        note = WrappedHint(
            '“整理任务结果”使用主界面所选日期。网盘账号在「任务交付 → Google 账号」或每日数量窗口的「网盘账号…」选择，凭据由程序统一管理。',
            scroll_content,
        )
        note.setWordWrap(True)
        note.setStyleSheet('color: #666;')
        form.addRow(note)

        scroll.setWidget(scroll_content)
        tab_layout.addWidget(scroll)
        self.settingTabWidget.addTab(self.task_result_tab, '整理任务结果')

        self.task_result_run_upload_checkbox.toggled.connect(self._update_task_result_enabled_state)
        self.task_result_detection_checkbox.toggled.connect(self._update_task_result_enabled_state)
        self.task_result_compress_checkbox.toggled.connect(self._update_task_result_enabled_state)
        self.task_result_review_sheet_checkbox.toggled.connect(self._update_task_result_enabled_state)
        self.task_result_review_monitor_checkbox.toggled.connect(
            self._update_task_result_enabled_state
        )
        self.task_result_submission_sheet_checkbox.toggled.connect(self._update_task_result_enabled_state)
        self.task_result_upload_history_checkbox.toggled.connect(
            self._update_task_result_enabled_state
        )

    def _build_task_schema_tab(self):
        self.task_schema_tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(self.task_schema_tab)

        title = self._section_label('任务表格结构', self.task_schema_tab)
        layout.addWidget(title)

        description = WrappedHint(
            '配置本地任务登记 ODS 的表头别名、缺失字段默认值，以及“整理任务结果”'
            '回写 Google 任务表格时使用的字段。表格以后改列名或移动列，只需在这里调整。',
            self.task_schema_tab,
        )
        description.setWordWrap(True)
        layout.addWidget(description)

        self.task_schema_status_label = WrappedHint(self.task_schema_tab)
        self.task_schema_status_label.setWordWrap(True)
        self.task_schema_status_label.setStyleSheet('color:#555;')
        layout.addWidget(self.task_schema_status_label)

        self.edit_task_schema_button = QtWidgets.QPushButton(
            '打开任务表格结构设置…',
            self.task_schema_tab,
        )
        self.edit_task_schema_button.setMinimumHeight(36)
        self.edit_task_schema_button.clicked.connect(self.edit_task_table_schema)
        layout.addWidget(self.edit_task_schema_button)

        self.edit_task_schema_nodes_button = QtWidgets.QPushButton(
            '节点式编辑结构…', self.task_schema_tab,
        )
        self.edit_task_schema_nodes_button.setMinimumHeight(36)
        self.edit_task_schema_nodes_button.clicked.connect(
            lambda checked=False: self.edit_task_table_schema(node_editor=True)
        )
        layout.addWidget(self.edit_task_schema_nodes_button)

        note = WrappedHint(
            '高级配置保存在程序根目录 config.json 的 task_table_schema 中。通常直接使用上面的图形界面即可。',
            self.task_schema_tab,
        )
        note.setWordWrap(True)
        note.setStyleSheet('color:#777;')
        layout.addWidget(note)
        drop_group = QtWidgets.QGroupBox('任务列表 · 拖入压缩包', self.task_schema_tab)
        drop_layout = QtWidgets.QVBoxLayout(drop_group)
        self.task_drop_keep_archive_folders_checkbox = QtWidgets.QCheckBox('保留压缩包的文件夹结构', drop_group)
        drop_layout.addWidget(self.task_drop_keep_archive_folders_checkbox)
        drop_hint = WrappedHint(
            '默认不勾选：文件直接解到目标任务目录，不带包名和包内文件夹。'
            '勾选后则解到与压缩包同名的子目录，并保留里面的文件夹。', drop_group,
        )
        drop_hint.setWordWrap(True)
        drop_layout.addWidget(drop_hint)
        layout.addWidget(drop_group)
        layout.addStretch()

        self.settingTabWidget.addTab(self.task_schema_tab, '任务表格')
        self._refresh_task_schema_status()

    def _current_task_ods_path(self):
        parent = self.parent()
        if parent is None or not hasattr(parent, 'task_path_edit'):
            return None
        root = Path(parent.task_path_edit.text().strip())
        task_date = parent.dateEdit.date().toString('MMdd')
        config = load_task_result_config()
        if data_file(CONFIG_PATH).exists():
            try:
                with data_io.open(CONFIG_PATH, 'r', encoding='utf-8') as handle:
                    config = load_task_result_config(json.load(handle))
            except (OSError, ValueError):
                pass
        table_file_name = task_result_config_str(
            config,
            'task_table_file_name',
            'tasks.ods',
        )
        path = root / task_date / table_file_name
        return path if path.exists() else None

    def _refresh_task_schema_status(self):
        try:
            schema = load_task_table_schema()
            local_aliases = sum(
                len(schema['fields'][name]['aliases']) for name in FIELD_ORDER
            )
            submission_aliases = sum(
                len(schema['submission_sheet']['fields'][name]['aliases'])
                for name in SUBMISSION_FIELD_ORDER
            )
            current_ods = self._current_task_ods_path()
            current_text = (
                '；当前日期的 ODS 可用于检测'
                if current_ods is not None
                else '；当前日期尚未找到 ODS，仍可先编辑结构'
            )
            self.task_schema_status_label.setText(
                '已配置本地字段 {} 个（{} 个别名），Google 回写字段 {} 个（{} 个别名）{}'.format(
                    len(FIELD_ORDER),
                    local_aliases,
                    len(SUBMISSION_FIELD_ORDER),
                    submission_aliases,
                    current_text,
                )
            )
            self.task_schema_status_label.setStyleSheet('color:#555;')
        except (OSError, TaskTableSchemaError) as error:
            self.task_schema_status_label.setText('结构配置异常：{}'.format(error))
            self.task_schema_status_label.setStyleSheet('color:#B3261E;font-weight:bold;')

    def edit_task_table_schema(self, checked=False, *, node_editor=False):
        try:
            schema = load_task_table_schema()
        except (OSError, TaskTableSchemaError) as error:
            QMessageBox.critical(self, '任务表格结构', str(error))
            return
        editor = TaskTableSchemaDialog
        if node_editor:
            from PYUI.task_schema_node_pyui import TaskTableSchemaNodeDialog
            editor = TaskTableSchemaNodeDialog
        new_schema = editor.get_schema(
            schema,
            self._current_task_ods_path(),
            self,
        )
        if new_schema is None:
            return
        try:
            save_task_table_schema(new_schema)
        except OSError as error:
            QMessageBox.critical(self, '任务表格结构', '结构配置保存失败：{}'.format(error))
            return
        self._refresh_task_schema_status()
        parent = self.parent()
        if parent is not None and hasattr(parent, 'applyTaskTableLabels'):
            parent.applyTaskTableLabels()
        QMessageBox.information(
            self,
            '任务表格结构',
            '结构配置已保存，下一次加载任务或整理结果时自动生效。',
        )

    def _set_combo_data(self, combo, value):
        index = combo.findData(value)
        combo.setCurrentIndex(index if index >= 0 else 0)

    @staticmethod
    def _split_config_lines(value):
        parts = str(value or '').replace('；', ';').replace('，', ',').splitlines()
        result = []
        for line in parts:
            for item in line.replace(',', ';').split(';'):
                item = item.strip()
                if item and item not in result:
                    result.append(item)
        return result

    def _load_task_result_config(self, config):
        config = migrate_task_identity(config)
        self.default_task_creator_edit.setText(task_result_config_str(config, DEFAULT_CREATOR_KEY))
        self.task_result_run_export_checkbox.setChecked(task_result_config_bool(config, 'run_export', True))
        self.task_result_run_upload_checkbox.setChecked(task_result_config_bool(config, 'run_upload', True))
        self.task_result_only_changed_checkbox.setChecked(task_result_config_bool(config, 'upload_only_changed_files', True))
        self.task_result_open_dir_checkbox.setChecked(task_result_config_bool(config, 'open_result_dir', True))
        self.task_result_wsp_checkbox.setChecked(task_result_config_bool(config, 'wsp_export', False))
        try:
            filename_max_length = int(config.get(
                'task_output_filename_max_length',
                DEFAULT_OUTPUT_FILENAME_MAX_LENGTH,
            ))
        except (TypeError, ValueError):
            filename_max_length = DEFAULT_OUTPUT_FILENAME_MAX_LENGTH
        self.task_result_filename_max_length_spinbox.setValue(
            max(0, min(255, filename_max_length))
        )
        self.task_result_detection_checkbox.setChecked(task_result_config_bool(config, 'enable_video_review_detection', True))
        self._set_combo_data(self.task_result_detection_mode_combo, task_result_config_str(config, 'video_detection_mode', 'ask').lower())
        try:
            confidence = float(config.get('review_min_confidence', 0.4))
        except (TypeError, ValueError):
            confidence = 0.4
        self.task_result_review_confidence_spinbox.setValue(confidence)
        self.task_result_failure_review_checkbox.setChecked(task_result_config_bool(config, 'detection_failure_goes_to_review', True))
        self.task_result_review_folder_edit.setText(task_result_config_str(config, 'review_folder_name'))
        target_name = task_result_config_str(config, 'video_detection_target_name', '目标元素') or '目标元素'
        self.task_result_target_name_edit.setText(target_name)
        self.task_result_target_description_edit.setPlainText(task_result_config_str(config, 'video_detection_target_description'))
        self.task_result_detection_rules_edit.setPlainText('\n'.join(task_result_config_list(config, 'video_detection_rules')))
        self.task_result_positive_keywords_edit.setText('; '.join(task_result_config_list(config, 'video_detection_positive_keywords')))
        self.task_result_negative_keywords_edit.setText('; '.join(task_result_config_list(config, 'video_detection_negative_keywords')))
        self.task_result_ambiguous_keywords_edit.setText('; '.join(task_result_config_list(config, 'video_detection_ambiguous_keywords')))
        self.task_result_report_name_edit.setText(task_result_config_str(config, 'video_detection_report_name', '视频检测报告.json'))
        self.task_result_detection_checkbox.setText(f'检测视频中的{target_name}并分流')
        skip_index = self.task_result_detection_mode_combo.findData('skip')
        if skip_index >= 0:
            self.task_result_detection_mode_combo.setItemText(skip_index, f'不检测，全部按无{target_name}处理')
        self.task_result_gemini_model_edit.setText(task_result_config_str(config, 'gemini_model', 'gemini-2.5-flash-lite'))
        self.task_result_compress_checkbox.setChecked(task_result_config_bool(config, 'compress_enabled', True))
        self.task_result_compress_keywords_edit.setText('; '.join(task_result_config_list(config, 'compress_name_keywords')))
        self.task_result_shana_ffmpeg_edit.setText(task_result_config_str(config, 'shana_ffmpeg_path'))
        self.task_result_shana_preset_edit.setText(task_result_config_str(config, 'shana_preset_path'))
        self.task_result_drive_folder_edit.setText(task_result_config_str(config, 'drive_parent_folder_id'))
        self.task_result_upload_date_edit.setText(task_result_config_str(config, 'upload_date_override'))
        self._set_combo_data(self.task_result_upload_slot_combo, task_result_config_str(config, 'upload_slot_override'))
        self.task_result_upload_workers_spin.setValue(upload_workers(config))
        self.task_result_upload_history_checkbox.setChecked(
            task_result_config_bool(config, 'video_upload_history_enabled', True)
        )
        try:
            history_days = int(config.get('video_upload_history_retention_days', 31))
        except (TypeError, ValueError):
            history_days = 31
        self.task_result_upload_history_days_spinbox.setValue(
            max(7, min(365, history_days))
        )
        self.task_result_replace_old_checkbox.setChecked(
            task_result_config_bool(config, 'video_upload_replace_old_enabled', True)
        )
        self.task_result_review_sheet_checkbox.setChecked(config.get('review_sheet_auto_write') is True)
        self.task_result_review_sheet_url_edit.setText(task_result_config_str(config, 'review_sheet_url'))
        self.task_result_review_submitter_edit.setText(task_result_config_str(config, 'review_sheet_submitter'))
        self.task_result_review_monitor_checkbox.setChecked(
            task_result_config_bool(config, 'review_status_monitor_enabled', True)
        )
        try:
            review_poll_seconds = int(
                config.get('review_status_monitor_poll_seconds', 300)
            )
        except (TypeError, ValueError):
            review_poll_seconds = 300
        self.task_result_review_monitor_minutes_spinbox.setValue(
            max(1, round(review_poll_seconds / 60))
        )
        self.task_result_submission_sheet_checkbox.setChecked(task_result_config_bool(config, 'task_submission_sheet_enabled', True))
        self.task_result_submission_sheet_url_edit.setText(task_result_config_str(config, 'task_submission_sheet_url'))
        self.task_result_submission_creator_edit.setText(task_result_config_str(config, 'task_submission_creator'))
        self.daily_quantity_sheet_url_edit.setText(task_result_config_str(config, 'daily_quantity_sheet_url'))
        self.daily_quantity_auto_write_checkbox.setChecked(config.get('daily_quantity_auto_write') is True)
        self.task_result_creator_marker_edit.setText(task_result_config_str(config, 'task_submission_creator_marker'))
        self._update_task_result_enabled_state()

    def _update_task_result_enabled_state(self):
        upload_enabled = self.task_result_run_upload_checkbox.isChecked()
        detection_enabled = upload_enabled and self.task_result_detection_checkbox.isChecked()
        compression_enabled = upload_enabled and self.task_result_compress_checkbox.isChecked()
        for widget in (
            self.task_result_only_changed_checkbox,
            self.task_result_drive_folder_edit,
            self.task_result_upload_date_edit,
            self.task_result_upload_slot_combo,
            self.task_result_detection_checkbox,
            self.task_result_compress_checkbox,
            self.task_result_review_sheet_checkbox,
            self.task_result_submission_sheet_checkbox,
        ):
            widget.setEnabled(upload_enabled)
        for widget in (
            self.task_result_detection_mode_combo,
            self.task_result_review_confidence_spinbox,
            self.task_result_failure_review_checkbox,
            self.task_result_review_folder_edit,
            self.task_result_target_name_edit,
            self.task_result_target_description_edit,
            self.task_result_detection_rules_edit,
            self.task_result_positive_keywords_edit,
            self.task_result_negative_keywords_edit,
            self.task_result_ambiguous_keywords_edit,
            self.task_result_report_name_edit,
            self.task_result_gemini_model_edit,
        ):
            widget.setEnabled(detection_enabled)
        for widget in (
            self.task_result_compress_keywords_edit,
            self.task_result_shana_ffmpeg_edit,
            self.task_result_shana_preset_edit,
        ):
            widget.setEnabled(compression_enabled)
        self.task_result_review_sheet_url_edit.setEnabled(True)
        self.task_result_review_submitter_edit.setEnabled(True)
        monitor_available = self.task_result_review_sheet_checkbox.isChecked()
        self.task_result_review_monitor_checkbox.setEnabled(monitor_available)
        self.task_result_review_monitor_minutes_spinbox.setEnabled(
            monitor_available
            and self.task_result_review_monitor_checkbox.isChecked()
        )
        submission_enabled = upload_enabled and self.task_result_submission_sheet_checkbox.isChecked()
        self.task_result_submission_sheet_url_edit.setEnabled(submission_enabled)
        self.task_result_submission_creator_edit.setEnabled(submission_enabled)
        self.task_result_creator_marker_edit.setEnabled(submission_enabled)
        history_enabled = (
            upload_enabled and self.task_result_upload_history_checkbox.isChecked()
        )
        self.task_result_upload_history_days_spinbox.setEnabled(history_enabled)
        self.task_result_replace_old_checkbox.setEnabled(history_enabled)

    def _get_task_result_config(self):
        return {
            'run_export': self.task_result_run_export_checkbox.isChecked(),
            'run_upload': self.task_result_run_upload_checkbox.isChecked(),
            'upload_only_changed_files': self.task_result_only_changed_checkbox.isChecked(),
            'open_result_dir': self.task_result_open_dir_checkbox.isChecked(),
            'wsp_export': self.task_result_wsp_checkbox.isChecked(),
            'task_output_filename_max_length': (
                self.task_result_filename_max_length_spinbox.value()
            ),
            'enable_video_review_detection': self.task_result_detection_checkbox.isChecked(),
            'video_detection_mode': self.task_result_detection_mode_combo.currentData(),
            'review_min_confidence': self.task_result_review_confidence_spinbox.value(),
            'detection_failure_goes_to_review': self.task_result_failure_review_checkbox.isChecked(),
            'review_folder_name': self.task_result_review_folder_edit.text().strip(),
            'video_detection_target_name': self.task_result_target_name_edit.text().strip(),
            'video_detection_target_description': self.task_result_target_description_edit.toPlainText().strip(),
            'video_detection_rules': self._split_config_lines(self.task_result_detection_rules_edit.toPlainText()),
            'video_detection_positive_keywords': self._split_config_lines(self.task_result_positive_keywords_edit.text()),
            'video_detection_negative_keywords': self._split_config_lines(self.task_result_negative_keywords_edit.text()),
            'video_detection_ambiguous_keywords': self._split_config_lines(self.task_result_ambiguous_keywords_edit.text()),
            'video_detection_report_name': self.task_result_report_name_edit.text().strip(),
            'gemini_model': self.task_result_gemini_model_edit.text().strip(),
            'compress_enabled': self.task_result_compress_checkbox.isChecked(),
            'compress_name_keywords': task_result_config_list({'value': self.task_result_compress_keywords_edit.text()}, 'value'),
            'shana_ffmpeg_path': self.task_result_shana_ffmpeg_edit.text().strip(),
            'shana_preset_path': self.task_result_shana_preset_edit.text().strip(),
            'drive_parent_folder_id': self.task_result_drive_folder_edit.text().strip(),
            'upload_date_override': self.task_result_upload_date_edit.text().strip(),
            'upload_slot_override': self.task_result_upload_slot_combo.currentData(),
            UPLOAD_WORKERS_KEY: self.task_result_upload_workers_spin.value(),
            'video_upload_history_enabled': self.task_result_upload_history_checkbox.isChecked(),
            'video_upload_history_retention_days': self.task_result_upload_history_days_spinbox.value(),
            'video_upload_replace_old_enabled': self.task_result_replace_old_checkbox.isChecked(),
            'review_sheet_auto_write': self.task_result_review_sheet_checkbox.isChecked(),
            'review_sheet_url': self.task_result_review_sheet_url_edit.text().strip(),
            'review_sheet_submitter': self.task_result_review_submitter_edit.text().strip(),
            'review_status_monitor_enabled': self.task_result_review_monitor_checkbox.isChecked(),
            'review_status_monitor_poll_seconds': (
                self.task_result_review_monitor_minutes_spinbox.value() * 60
            ),
            'task_submission_sheet_enabled': self.task_result_submission_sheet_checkbox.isChecked(),
            'task_submission_sheet_url': self.task_result_submission_sheet_url_edit.text().strip(),
            'task_submission_creator': self.task_result_submission_creator_edit.text().strip(),
            'daily_quantity_sheet_url': self.daily_quantity_sheet_url_edit.text().strip(),
            'daily_quantity_auto_write': self.daily_quantity_auto_write_checkbox.isChecked(),
            'task_submission_creator_marker': self.task_result_creator_marker_edit.text().strip(),
            'video_filename_creator_marker': self.task_result_creator_marker_edit.text().strip(),
        }

    @staticmethod
    def _masked_api_key(api_key):
        if len(api_key) <= 10:
            return '*' * len(api_key)
        return f"{api_key[:6]}...{api_key[-4:]}"

    def _append_api_key(self, api_key):
        """添加一个 Key；真实值保存在 UserRole 中，列表仅显示掩码。"""
        api_key = api_key.strip()
        if not api_key or api_key in self.get_api_keys():
            return False

        item = QtWidgets.QListWidgetItem()
        item.setData(QtCore.Qt.UserRole, api_key)
        self.elevenlabs_api_key_list.addItem(item)
        self._refresh_api_key_item(item)
        return True

    def _refresh_api_key_item(self, item):
        from model.ElevenLabsPermissions import describe_permissions, probe_description
        from PYUI.elevenlabs_key_row import ElevenLabsKeyRow
        api_key = item.data(QtCore.Qt.UserRole)
        status_text = describe_api_key_status(self.api_key_statuses, api_key)
        state = self.api_key_statuses.get(api_key_id(api_key), {})
        if not isinstance(state, dict):
            state = {}
        preferences = self._api_key_preferences.get(api_key_id(api_key), {})
        role = '付费备用' if preferences.get('paid') is True else '普通 Key'
        item.setText(f"{preferences.get('label', '')} {self._masked_api_key(api_key)} [{role}｜{status_text}]\n{describe_permissions(state)}")
        item.setToolTip(describe_permissions(state) + '\n' + probe_description(state))
        row = self.elevenlabs_api_key_list.itemWidget(item)
        if row is None:
            row = ElevenLabsKeyRow(self.elevenlabs_api_key_list)
            row.paidChanged.connect(lambda checked, key=api_key: self._edit_api_preference(key, 'paid', checked))
            row.labelEdited.connect(lambda text, key=api_key: self._edit_api_preference(key, 'label', text))
            self.elevenlabs_api_key_list.setItemWidget(item, row)
        used, limit = state.get('permission_quota_used'), state.get('permission_quota_limit')
        quota = ''
        if type(used) in (int, float) and type(limit) in (int, float):
            quota = f'上次查询额度 {used:g}／{limit:g}'
        row.refresh(self._masked_api_key(api_key), preferences, status_text, describe_permissions(state), quota)
        row.set_selected(item.isSelected())
        item.setSizeHint(QtCore.QSize(300, max(94, row.sizeHint().height())))

    def _edit_api_preference(self, api_key, name, value):
        if name not in {'label', 'paid'}:
            return
        state = self._api_key_preferences.setdefault(api_key_id(api_key), {})
        state[name] = value
        for index in range(self.elevenlabs_api_key_list.count()):
            item = self.elevenlabs_api_key_list.item(index)
            if item.data(QtCore.Qt.UserRole) == api_key:
                self._refresh_api_key_item(item)
                break

    def _api_key_selection_changed(self):
        for index in range(self.elevenlabs_api_key_list.count()):
            item = self.elevenlabs_api_key_list.item(index)
            row = self.elevenlabs_api_key_list.itemWidget(item)
            if row is not None:
                row.set_selected(item.isSelected())

    def add_api_key(self):
        api_key = self.elevenlabs_api_key_edit.text().strip()
        if not api_key:
            return

        if not self._append_api_key(api_key):
            QMessageBox.information(self, "提示", "这个 API Key 已在列表中。")
        else:
            self.elevenlabs_key_probe.enqueue([api_key])
        self.elevenlabs_api_key_edit.clear()
        self._refresh_alignment_keys()

    def remove_selected_api_keys(self):
        for item in self.elevenlabs_api_key_list.selectedItems():
            identifier = api_key_id(item.data(QtCore.Qt.UserRole))
            self._api_key_preferences.pop(identifier, None)
            self.elevenlabs_key_probe.invalidate([identifier])
            self._api_permission_updates.pop(identifier, None)
            self.elevenlabs_api_key_list.takeItem(
                self.elevenlabs_api_key_list.row(item)
            )
        self._refresh_alignment_keys()

    def reset_selected_api_key_statuses(self):
        """清除选中 Key 的状态，使它在下一次生成时重新测试。"""
        for item in self.elevenlabs_api_key_list.selectedItems():
            api_key = item.data(QtCore.Qt.UserRole)
            key_id = api_key_id(api_key)
            self.elevenlabs_key_probe.invalidate([key_id])
            self._api_permission_updates.pop(key_id, None)
            self._reset_api_key_ids.add(key_id)
            self.api_key_statuses.pop(key_id, None)
            self._refresh_api_key_item(item)

    def get_api_keys(self):
        return [
            self.elevenlabs_api_key_list.item(index).data(QtCore.Qt.UserRole)
            for index in range(self.elevenlabs_api_key_list.count())
        ]
    
    def get_config(self):
        """获取界面中的配置"""
        config = {
            DEFAULT_CREATOR_KEY: self.default_task_creator_edit.text().strip(),
            'elevenlabs_api_keys': self.get_api_keys(),
            PREFERENCES: normalize_preferences(self._api_key_preferences, self.get_api_keys()),
            'elevenlabs_alignment_key_id': getattr(self, '_legacy_alignment_key_id', ''),
            'audio_settings': copy.deepcopy(self.audio_settings),
            TASK_RESULT_HOTKEY_CONFIG_KEY: normalize_hotkey_sequence(
                self.task_result_hotkey_edit.keySequence().toString(
                    QtGui.QKeySequence.PortableText
                )
            ),
            LOAD_TASK_HOTKEY_CONFIG_KEY: normalize_hotkey_sequence(
                self.load_task_hotkey_edit.keySequence().toString(
                    QtGui.QKeySequence.PortableText
                )
            ),
            FLOW_GUARD_CONFIG_KEY: self._get_flow_guard_settings(),
            UI_THEME_CONFIG_KEY: normalize_ui_theme(
                self.ui_theme_combo.currentData()
            ),
            'config_hot_reload': {'enabled': self.config_hot_reload_checkbox.isChecked()},
            BACKGROUND_TASKS_CONFIG_KEY: self.background_task_settings.settings(),
            FILE_TRANSFER_CONFIG_KEY: self.background_task_settings.transfer_settings(),
            KEEP_ARCHIVE_FOLDERS_KEY: self.task_drop_keep_archive_folders_checkbox.isChecked(),
            OFFLINE_CONFIG_KEY: self.offline_mode_checkbox.isChecked(),
            RESOURCE_DIRECTORY_KEY: self.external_resource_edit.text().strip(),
        }
        if self._audio_managed_by_plugin:
            config.pop('audio_settings', None)
        if not self._chrome_managed_by_plugin:
            config[CHROME_NEXT_HOTKEY_CONFIG_KEY] = normalize_hotkey_sequence(
                self.chrome_hotkey_edit.keySequence().toString(
                    QtGui.QKeySequence.PortableText
                )
            )
        config.update(self._get_task_result_config())
        config.update(self.gemini_keys_editor.get_config())
        self.ai_service_keys.update_config(config)
        if self.plugin_host is not None:
            self.plugin_host.update_settings_config(config)
        return config

    def _build_gemini_tab(self):
        self.gemini_keys_editor = GeminiKeysEditor(parent=self.settingTabWidget)
        self.settingTabWidget.addTab(self.gemini_keys_editor, 'AI 密钥')

    def _build_elevenlabs_alignment_settings(self):
        from PYUI.elevenlabs_key_probe import KeyProbeController
        from PYUI.elevenlabs_key_row import KeyRowDelegate
        self._api_key_preferences = {}
        self.elevenlabs_api_key_list.setItemDelegate(KeyRowDelegate(self.elevenlabs_api_key_list))
        self.elevenlabs_api_key_list.itemSelectionChanged.connect(self._api_key_selection_changed)
        self.elevenlabs_api_key_list.setSpacing(4)
        self.elevenlabs_api_key_list.setAlternatingRowColors(True)
        self._api_permission_updates = {}
        self._accept_after_probe = False
        self._legacy_alignment_key_id = ''
        self.elevenlabs_key_probe = KeyProbeController(self)
        self.elevenlabs_key_probe.result.connect(self._api_probe_result)
        self.elevenlabs_key_probe.busyChanged.connect(self._api_probe_busy)
        group = QtWidgets.QGroupBox('一份 Key 清单 · 按权限自动分配', self.tab_4)
        form = QtWidgets.QFormLayout(group)
        self.elevenlabs_probe_button = QtWidgets.QPushButton('只读检测选中 Key（未选则全部）', group)
        self.elevenlabs_probe_button.clicked.connect(self._probe_selected_api_keys)
        form.addRow(self.elevenlabs_probe_button)
        self.elevenlabs_probe_note = WrappedHint('添加后自动进行只读检测；语音和逐词对齐共用上方清单，无需指定对齐 Key。', group)
        self.elevenlabs_probe_note.setWordWrap(True)
        form.addRow(self.elevenlabs_probe_note)
        note = WrappedHint('普通 Key 的生成／对齐权限无法通过只读接口一次查全，未确认的标为“待确认”；实际使用后自动记录并跳过缺权限的 Key。'
            '\n检测不会生成样本或上传音频。新 ELE 音频自带时间戳，不额外调用对齐；现有音频对齐需上传并消耗额度。'
            '动态字幕另存，原 SRT 保持不变。', group)
        note.setWordWrap(True); form.addRow(note)
        layout = self.tab_4.layout()
        for index in reversed(range(layout.count())):
            if layout.itemAt(index).spacerItem() is not None:
                layout.takeAt(index)
        layout.addWidget(group)
        layout.setStretch(layout.indexOf(self.elevenlabs_api_key_list), 1)
        self.help_label.setText('每行可填写备注并勾选“付费备用”，保存后生效。普通 Key 优先；只有明确权限／订阅或声音模型访问受限时才尝试付费备用，额度不足／限流／网络失败不会启用。'
            '在 ElevenLabs 后台修改权限或充值后，可选中 Key 并点击“重置选中状态”，让下次使用重新确认。'
            '<a href="https://elevenlabs.io/app/settings/api-keys">管理 ElevenLabs Key</a>')
        self._refresh_alignment_keys('')

    def _refresh_alignment_keys(self, wanted=None):
        if wanted is not None:
            self._legacy_alignment_key_id = str(wanted or '')

    def _probe_selected_api_keys(self):
        selected = [item.data(QtCore.Qt.UserRole) for item in self.elevenlabs_api_key_list.selectedItems()]
        self.elevenlabs_key_probe.enqueue(selected or self.get_api_keys())

    def _api_probe_result(self, identifier, updates):
        if identifier not in {api_key_id(key) for key in self.get_api_keys()}:
            return
        state = self.api_key_statuses.setdefault(identifier, {})
        if not isinstance(state, dict):
            state = self.api_key_statuses[identifier] = {}
        state.update(updates)
        self._api_permission_updates.setdefault(identifier, {}).update(updates)
        for index in range(self.elevenlabs_api_key_list.count()):
            item = self.elevenlabs_api_key_list.item(index)
            if api_key_id(item.data(QtCore.Qt.UserRole)) == identifier:
                self._refresh_api_key_item(item)

    def _api_probe_busy(self, busy):
        self.elevenlabs_probe_note.setText('正在后台只读检测，界面可继续操作；不会生成音频或消耗生成额度。' if busy else
            '检测结束：已确认的按权限使用；未能查询的仍为待确认，不会误标成全部可用。')
        if not busy and self._accept_after_probe:
            self._accept_after_probe = False
            QtCore.QTimer.singleShot(0, self.accept)

    def _build_network_tab(self):
        self.network_tab = QtWidgets.QWidget(self.settingTabWidget)
        layout = QtWidgets.QVBoxLayout(self.network_tab)
        state = '离线安全模式' if is_offline() else '在线模式'
        layout.addWidget(QtWidgets.QLabel('当前运行状态：' + state, self.network_tab))
        self.offline_mode_checkbox = QtWidgets.QCheckBox(
            '下次启动使用离线安全模式', self.network_tab,
        )
        layout.addWidget(self.offline_mode_checkbox)
        note = WrappedHint(
            '保存后重启生效，不会在任务中途切断连接。\n\n'
            '离线模式拦截 Python 网络连接与 DNS、常用 Qt 联网调用、云端 API '
            '以及外部浏览器启动；暂停审核监视、表格监视和网盘同步。\n'
            '本地任务、剪辑、已缓存模型、本地垃圾日历与提醒仍可使用。'
            '缺少模型时不会自动下载，密钥、原有监视设置和业务记录不会删除。\n\n'
            '这是应用级离线模式，不是防火墙或恶意插件沙箱。'
            '原生 DLL、任意外部程序及已经打开的浏览器不受完整隔离保障。\n'
            '也可以用“启动离线模式.cmd”，或以 --offline 参数启动，仅本次离线。',
            self.network_tab,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch(1)
        self.settingTabWidget.addTab(self.network_tab, '网络与安全')

    def _build_background_tasks_tab(self):
        from PYUI.background_task_settings_pyui import BackgroundTaskSettingsPage
        self.background_task_settings=BackgroundTaskSettingsPage(self.settingTabWidget)
        self.settingTabWidget.addTab(self.background_task_settings,'后台任务与并发')

    def _build_resource_storage_tab(self):
        self.resource_storage_tab = QtWidgets.QWidget(self.settingTabWidget)
        layout = QtWidgets.QVBoxLayout(self.resource_storage_tab)
        form = QtWidgets.QFormLayout()
        row = QtWidgets.QHBoxLayout()
        self.external_resource_edit = QtWidgets.QLineEdit(self.resource_storage_tab)
        self.external_resource_edit.setPlaceholderText(str(default_resource_root()))
        row.addWidget(self.external_resource_edit, 1)
        browse = QtWidgets.QPushButton("选择目录…", self.resource_storage_tab)
        browse.clicked.connect(self._browse_resource_storage)
        row.addWidget(browse)
        reset = QtWidgets.QPushButton("使用默认", self.resource_storage_tab)
        reset.clicked.connect(self.external_resource_edit.clear)
        row.addWidget(reset)
        form.addRow("卷外资源目录：", row)
        layout.addLayout(form)
        note = WrappedHint(
            "留空使用默认位置：" + str(default_resource_root())
            + "\n\n只保存可重新下载的公开模型等资源。密钥、项目、素材和抠像结果不随此设置移动。"
              "\n保存后重启生效；目录不可用时提示，不会写回密盘。", self.resource_storage_tab)
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch()
        self.settingTabWidget.addTab(self.resource_storage_tab, "存储与资源")

    def _browse_resource_storage(self):
        initial = self.external_resource_edit.text().strip() or str(default_resource_root())
        chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "选择卷外资源目录", initial)
        if chosen:
            self.external_resource_edit.setText(chosen)

    def _validate_resource_storage(self):
        chosen = self.external_resource_edit.text().strip()
        if chosen == self._config_form_baseline.get(RESOURCE_DIRECTORY_KEY, ""):
            return True
        try:
            validate_resource_root(chosen)
        except (OSError, ValueError) as error:
            self.settingTabWidget.setCurrentWidget(self.resource_storage_tab)
            self.external_resource_edit.setFocus()
            QMessageBox.warning(self, "卷外资源目录不可用", str(error))
            return False
        return True

    def _build_google_accounts_tab(self):
        from PYUI.google_accounts_pyui import GoogleAccountsPage
        tasks = getattr(self.plugin_host, 'background_tasks', None)
        if tasks is None:
            tasks = getattr(self.parent(), 'background_tasks', None)
        self.google_accounts_page = GoogleAccountsPage(self.settingTabWidget, tasks=tasks,
            registry=getattr(self.plugin_host, 'google_authorizations', None))
        self.settingTabWidget.addTab(self.google_accounts_page, 'Google 账号')

    def _build_appearance_tab(self):
        self.appearance_tab = QtWidgets.QWidget(self.settingTabWidget)
        layout = QtWidgets.QVBoxLayout(self.appearance_tab)
        form = QtWidgets.QFormLayout()
        self.ui_theme_combo = QtWidgets.QComboBox(self.appearance_tab)
        for label, value in THEME_CHOICES:
            self.ui_theme_combo.addItem(label, value)
        form.addRow("界面主题：", self.ui_theme_combo)
        self.config_hot_reload_checkbox = QtWidgets.QCheckBox('自动检测外部配置变更（安全项实时生效）')
        self.config_hot_reload_checkbox.setToolTip('不会强制重载 AI 模型或重启正在工作的线程；其他设置提示重启。')
        form.addRow('配置热更新：', self.config_hot_reload_checkbox)
        layout.addLayout(form)
        note = WrappedHint(
            "浅色模式是默认值，可避免 Windows 深色外观与旧界面颜色混用。"
            "更改后点击“确定”即可立即应用。",
            self.appearance_tab,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch(1)
        self.settingTabWidget.addTab(self.appearance_tab, "外观")
    
    def save_config(self):
        """保存配置到文件"""
        try:
            config_path = Path(CONFIG_PATH)
            # 读取现有配置
            if config_path.exists():
                with data_io.open(config_path,"r", encoding="utf-8") as f:
                    config = json.load(f)
            else:
                config = {}
            
            config = migrate_task_identity(config)

            # 更新API key
            new_config = self.get_config()
            local_statuses = prune_api_key_statuses(
                self.api_key_statuses,
                new_config['elevenlabs_api_keys'],
            )
            # These records belong to the worker transaction, not generic
            # form merging. Otherwise an explicit reset conflicts with a
            # concurrent probe or is resurrected by the latest-status merge.
            memory_base = dict(getattr(self, '_config_form_baseline', {}))
            disk_base = dict(getattr(self, '_config_disk_baseline', {}))
            for snapshot in (memory_base, disk_base, config, new_config):
                snapshot.pop(API_KEY_STATUSES_CONFIG_KEY, None)
            config, conflicts = merge_runtime_changes(
                memory_base, new_config, disk_base, config,
            )
            if conflicts:
                QMessageBox.warning(self, '配置同时被修改',
                    '未覆盖任何配置。请重新打开设置再修改这些字段：' + '、'.join(conflicts))
                return False
            config.pop('elevenlabs_api_key', None)
            config[API_KEY_STATUSES_CONFIG_KEY] = local_statuses
            
            # 即使某个设置页以后出现回归，也能从最近十次保存中恢复。
            _write_config_with_rolling_backups(config_path, config,
                reset_api_key_ids=getattr(self, '_reset_api_key_ids', ()),
                permission_updates=self._api_permission_updates)
            self._reset_api_key_ids.clear()
            self._api_permission_updates.clear()
            
            return True
        except Exception as e:
            QMessageBox.critical(self, "错误", f"保存配置失败: {e}")
            return False
    
    def accept(self):
        """确定按钮点击事件"""
        if not self._validate_resource_storage():
            return
        delivery_form = self._get_task_result_config()
        delivery_baseline = self._config_form_baseline

        def delivery_fields_changed(*keys):
            return any(delivery_form.get(key) != delivery_baseline.get(key) for key in keys)

        if (
            delivery_fields_changed('run_upload', 'drive_parent_folder_id')
            and self.task_result_run_upload_checkbox.isChecked()
            and not self.task_result_drive_folder_edit.text().strip()
        ):
            self.settingTabWidget.setCurrentWidget(self.task_result_tab)
            self.task_result_drive_folder_edit.setFocus()
            QMessageBox.warning(self, '缺少上传目录', '启用 Google Drive 上传时，必须填写父目录链接或 ID。')
            return
        if (
            delivery_fields_changed('run_upload', 'enable_video_review_detection', 'review_folder_name')
            and self.task_result_run_upload_checkbox.isChecked()
            and self.task_result_detection_checkbox.isChecked()
            and not self.task_result_review_folder_edit.text().strip()
        ):
            self.settingTabWidget.setCurrentWidget(self.task_result_tab)
            self.task_result_review_folder_edit.setFocus()
            QMessageBox.warning(self, '缺少目录名称', '启用视频检测时，必须填写人工检查目录名称。')
            return
        if (
            delivery_fields_changed('run_upload', 'task_submission_sheet_enabled',
                                    'task_submission_creator_marker')
            and self.task_result_run_upload_checkbox.isChecked()
            and self.task_result_submission_sheet_checkbox.isChecked()
            and not self.task_result_creator_marker_edit.text().strip()
        ):
            self.settingTabWidget.setCurrentWidget(self.task_result_tab)
            self.task_result_creator_marker_edit.setFocus()
            QMessageBox.warning(self, '缺少文件名标记', '启用任务表回写时，必须填写文件名制作人标记。')
            return
        has_override_date = bool(self.task_result_upload_date_edit.text().strip())
        has_override_slot = bool(self.task_result_upload_slot_combo.currentData())
        if (delivery_fields_changed('upload_date_override', 'upload_slot_override')
                and has_override_date != has_override_slot):
            self.settingTabWidget.setCurrentWidget(self.task_result_tab)
            QMessageBox.warning(self, '上传批次不完整', '指定上传批次时，日期和批次必须同时设置；否则两项都留空使用自动判断。')
            return
        hotkey_fields = (
            ('整理任务结果', self.task_result_hotkey_edit, self.hotkey_tab),
            ('加载当前任务', self.load_task_hotkey_edit, self.hotkey_tab),
        )
        if not self._chrome_managed_by_plugin:
            hotkey_fields = (
                ('启动下一个浏览器', self.chrome_hotkey_edit, self.hotkey_tab),
            ) + hotkey_fields
        if self.plugin_host is not None:
            hotkey_fields += tuple(self.plugin_host.settings_hotkey_fields())
        normalized_hotkeys = []
        for label, editor, page_widget in hotkey_fields:
            try:
                normalized = normalize_hotkey_sequence(
                    editor.keySequence().toString(QtGui.QKeySequence.PortableText)
                )
            except ValueError as error:
                self.settingTabWidget.setCurrentWidget(page_widget)
                editor.setFocus()
                QMessageBox.warning(self, '快捷键无效', f'{label}：{error}')
                return
            normalized_hotkeys.append((label, normalized, editor, page_widget))
        duplicate_keys = {}
        for label, normalized, editor, page_widget in normalized_hotkeys:
            duplicate_keys.setdefault(normalized.casefold(), []).append(
                (label, editor, page_widget)
            )
        conflict = next((items for items in duplicate_keys.values() if len(items) > 1), None)
        if conflict:
            self.settingTabWidget.setCurrentWidget(conflict[0][2])
            conflict[0][1].setFocus()
            QMessageBox.warning(
                self,
                '快捷键冲突',
                '以下功能不能使用同一个快捷键：' + '、'.join(item[0] for item in conflict),
            )
            return

        if self.plugin_host is not None:
            plugin_error = self.plugin_host.validate_settings_pages()
            if plugin_error is not None:
                _plugin_id, _page_id, widget, message = plugin_error
                if widget is not None:
                    self.settingTabWidget.setCurrentWidget(widget)
                QMessageBox.warning(self, '插件设置无效', message)
                return

        # 用户输入后直接点“确定”时，也自动加入列表。
        pending_api_key = self.elevenlabs_api_key_edit.text().strip()
        if pending_api_key:
            if self._append_api_key(pending_api_key):
                self.elevenlabs_key_probe.enqueue([pending_api_key])
            self.elevenlabs_api_key_edit.clear()
        if self.elevenlabs_key_probe.busy:
            self._accept_after_probe = True
            self.elevenlabs_probe_note.setText('正在完成后台只读检测，结束后自动保存；也可以取消关闭。')
            return
        if self.save_config():
            super().accept()

    def reject(self):
        self._accept_after_probe = False
        self.elevenlabs_key_probe.stop()
        super().reject()
    
    def focus_ai_service_keys(self, provider):
        self.ai_service_keys.select_provider(provider)
        self.settingTabWidget.setCurrentWidget(self.ai_service_keys)

    @staticmethod
    def get_settings(parent=None, plugin_host=None, focus_daily_quantity=False, focus_offline=False,
                     focus_ai_provider=None):
        """静态方法：显示设置对话框并返回配置"""
        dialog = MainSettingDialog(parent, plugin_host=plugin_host)
        if focus_offline:
            dialog.settingTabWidget.setCurrentWidget(dialog.network_tab)
        if focus_ai_provider is not None:
            dialog.focus_ai_service_keys(focus_ai_provider)
        if focus_daily_quantity:
            dialog.settingTabWidget.setCurrentWidget(dialog.task_result_tab)
            dialog.daily_quantity_sheet_url_edit.setFocus()
            QtCore.QTimer.singleShot(
                0,
                lambda: dialog.task_result_scroll.ensureWidgetVisible(
                    dialog.daily_quantity_sheet_url_edit, 16, 48
                ),
            )
        result = dialog.exec()
        
        if result == QtWidgets.QDialog.Accepted:
            return dialog.get_config()
        return None
