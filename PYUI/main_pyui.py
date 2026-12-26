from model.AppDataStorage import data_io, data_file, data_directory
from model.QtThreadLifecycle import connect_thread_finished, thread_is_active
from contextlib import contextmanager
import json
import logging
import os
import pathlib
import random
import shutil
import sys
import traceback
from model.SensitiveData import redact_sensitive_text

from qt_compat import QtWidgets, QtCore, QtGui
from qt_compat import QDate, pyqtSignal
from qt_compat import QMessageBox, QHeaderView

from app_plugins import PluginHost
from app_plugins.host import plugin_owned_property
from app_plugins.builtin.sheet_monitor.plugin import SheetMonitorPlugin
from app_plugins.builtin.video_sorter.plugin import VideoSorterPlugin
from app_plugins.builtin import (
    AIAgentAssistantPlugin,
    AudioSplitterPlugin,
    AIModelClientPlugin,
    ImageRemixPlugin,
    BatchTextVideoPlugin,
    VideoStitchPlugin,
    FlowAssistantPlugin,
    CodexAccountSwitcherPlugin,
    AntigravityAccountSwitcherPlugin,
    DailyTasksPlugin,
    FacebookContactSheetPlugin,
    DaVinciRemotePlugin,
    InventoryPlugin,
    MusicDuckerPlugin,
    SmartVideoEditorPlugin,
    SmartSearchPlugin,
    VideoPromptAssistantPlugin,
    ScriptSegmenterPlugin,
    DocumentFormatterPlugin,
    GoogleDriveBrowserPlugin,
    TaskAudioSubtitlePlugin,
    TaskDeliveryPlugin,
    WasteReminderPlugin,
    TemporaryTotpPlugin,
    QRToolsPlugin,
    QuickWorkbenchPlugin,
    PacketVideoPlugin,
)
from PYUI.main_setting_pyui import MainSettingDialog
from PYUI.main_workspace_layout import MainWorkspaceLayout, PluginPanelScrollArea
from PYUI.task_language_tooltip import TASK_HOVER_TEXT_ROLE, task_hover_text, tooltip_html
from PYUI.task_color_marks import TaskColorMarks
from PYUI.gemini_keys_pyui import GeminiKeysDialog
from model.GeminiKeyManager import (
    GeminiKeyManager, KEYS_CONFIG_KEY, STATUSES_CONFIG_KEY,
    key_id, merge_statuses, normalize_keys,
)
from model.GeminiKeyRecovery import preserve_unedited_keys
from model.AIProviderKeys import KEYS_CONFIG_KEY as AI_PROVIDER_KEYS_CONFIG_KEY
from model.AppTheme import UI_THEME_CONFIG_KEY, apply_ui_theme
from model.ConfigHotReload import ConfigHotReload
from model.BackgroundTaskSettings import CONFIG_KEY as BACKGROUND_TASKS_CONFIG_KEY
from model.ConfigTransactions import config_file_lock, merge_latest_api_statuses
from model.OfflineMode import OFFLINE_CONFIG_KEY, is_offline, offline_setting
from PYUI.utility_managers_pyui import (
    AboutDialog,
    GoogleSheetMonitorDialog,
)
from QTUI.main_ui import Ui_MainDialog
# Compatibility exports preserve existing callers and worker patch points.
from PYUI.task_submission_audit_pyui import TaskSubmissionAuditDialog, TaskSubmissionAuditThread
from PYUI.oral_duration_check_pyui import OralDurationCheckResultDialog, OralDurationCheckThread
from app_paths import APP_ROOT, DATA_ROOT
from globalValue import globalValue
from model.AppLogger import configure_application_logging
from model.AudioHelper import CreateTTSAudio, CreateAudio, CreateAudio3, CreateAudioLatest
from model.ClipboardHelper import set_internal_clipboard_text
from model.ProjectInitializer import (
    create_task_directories, initialize_project_directory, task_table_template_candidates,
)
from model.ApiKeyHelper import (
    API_KEY_STATUSES_CONFIG_KEY,
    format_unix_time,
    normalize_api_keys,
    select_api_keys_for_attempt,
)
from model.DailyLinkHistory import (
    DAILY_LINK_HISTORY_CONFIG_KEY,
    normalize_daily_link_history,
)
from model.FlowParameterGuard import (
    FLOW_GUARD_CONFIG_KEY,
    FlowParameterGuardThread,
    format_flow_guard_targets,
    normalize_flow_guard_settings,
)
from model.GlobalHotkey import (
    DEFAULT_LOAD_TASK_HOTKEY,
    DEFAULT_TASK_RESULT_HOTKEY,
    GlobalHotkeyManager,
    LOAD_TASK_HOTKEY_CONFIG_KEY,
    LOAD_TASK_HOTKEY_ID,
    TASK_RESULT_HOTKEY_CONFIG_KEY,
    TASK_RESULT_HOTKEY_ID,
    hotkey_setting_changed,
    normalize_hotkey_sequence,
)
from model.GoogleSheetMonitor import (
    GoogleSheetMonitorThread,
    normalize_monitor_settings,
    reset_monitor_baseline,
)
from model.OdsHelper import ReadTaskOds2, TaskData, format_task_table_report
from model.ReviewStatusMonitor import normalize_review_status_settings
from model.SubtitleHelper import generate_srt_whisper_only, get_text_language
from model.TaskResultOrganizer import (
    load_effective_config as load_task_result_config,
    migrate_legacy_task_result_config,
)
from model.TaskReferenceDownloader import (
    TaskReferenceDownloadThread,
    build_task_reference_jobs,
    partition_cached_reference_jobs,
    task_directory_for,
)
from model.TaskTableSchema import (
    field_label,
    load_task_table_schema,
)
from model.TaskFileDrop import KEEP_ARCHIVE_FOLDERS_KEY
from model.UiInterval import IntervalPrompt
from model.VideoHelper import FeatureMatcher
from PYUI.task_loading import TaskLoadController
from PYUI.task_file_drop import TaskFileDropController


def _missing_task_table_message(today_dir, file_name):
    directory = pathlib.Path(today_dir).resolve()
    message = (
        "没有找到当前目标日期的任务登记表。\n\n"
        f"程序查找的完整路径：\n{directory / file_name}\n\n"
        f"请放在这个文件夹：\n{directory}\n"
        f"文件名必须为：{file_name}\n\n"
        "查找规则：任务路径 → 目标日期目录（MMDD）→ 登记表；"
        "不会在任务根目录或其他子目录中自动搜索。\n"
        "已有登记表：放入上面的文件夹，检查文件名、扩展名和目标日期。\n"
        "还没有登记表：点击“创建任务文件夹”初始化项目目录并复制模板，不会覆盖已有表格。"
    )
    if directory.parent.name == directory.name:
        message += (
            f"\n\n当前任务路径可能已选到了日期文件夹 {directory.name}，"
            f"导致日期重复。任务路径应选择它的上一级：\n{directory.parent.parent}"
        )
    return message


# Backward-compatible worker import; implementation belongs to the plugin.
from app_plugins.builtin.video_sorter.worker import VideoAssignmentThread


class MainDialog(QtWidgets.QDialog, Ui_MainDialog):
    config_name = 'config.json' if DATA_ROOT == APP_ROOT else str(DATA_ROOT / 'config.json')
    # Legacy state names delegate to plugin owners, never separate live copies.
    google_sheet_monitor_settings = plugin_owned_property('sheet_monitor_plugin', 'google_sheet_monitor_settings')
    google_sheet_monitor_thread = plugin_owned_property('sheet_monitor_plugin', 'google_sheet_monitor_thread')
    google_sheet_monitor_status = plugin_owned_property('sheet_monitor_plugin', 'google_sheet_monitor_status')
    google_sheet_monitor_pending = plugin_owned_property('sheet_monitor_plugin', 'google_sheet_monitor_pending')
    google_sheet_monitor_unread = plugin_owned_property('sheet_monitor_plugin', 'google_sheet_monitor_unread')
    assign_video_thread = plugin_owned_property('video_sorter_plugin', 'assign_video_thread')
    _assign_video_button_text = plugin_owned_property('video_sorter_plugin', '_assign_video_button_text')
    _last_video_assign_result = plugin_owned_property('video_sorter_plugin', '_last_video_assign_result')
    log_max_blocks = 200

    # 斯洛伐克语不着色；其他语言按首次出现顺序分配不同的浅色。
    task_language_colors = (
        "#FFD6D6",  # 浅红
        "#D9E9FF",  # 浅蓝
        "#FFE7B3",  # 浅橙
        "#E5D9FF",  # 浅紫
        "#D5F2E3",  # 浅绿
        "#FFD9EF",  # 浅粉
        "#D7F0F0",  # 浅青
        "#E8E0D5",  # 浅棕灰
        "#FFF3A8",  # 浅黄
        "#DCE5C2",  # 浅橄榄
    )
    task_language_names = {
        "sk": "斯洛伐克语",
        "ar": "阿拉伯语",
        "pl": "波兰语",
        "cs": "捷克语",
        "sl": "斯洛文尼亚语",
        "hr": "克罗地亚语",
        "sr": "塞尔维亚语",
        "bg": "保加利亚语",
        "ru": "俄语",
        "uk": "乌克兰语",
        "ro": "罗马尼亚语",
        "hu": "匈牙利语",
        "de": "德语",
        "en": "英语",
        "es": "西班牙语",
        "fr": "法语",
        "it": "意大利语",
        "pt": "葡萄牙语",
        "tr": "土耳其语",
        "fa": "波斯语",
        "he": "希伯来语",
        "zh-cn": "简体中文",
        "zh-tw": "繁体中文",
        "ja": "日语",
        "ko": "韩语",
        "unknown": "无法识别",
    }

    printSignal = pyqtSignal(str,str)
    logUiSignal = pyqtSignal(str)
    notificationUiSignal = pyqtSignal(str, str, bool)


    def __init__(self, parent=None):
        super(MainDialog, self).__init__(parent)
        self.setWindowFlag(QtCore.Qt.WindowContextHelpButtonHint, False)
        self.setWindowFlag(QtCore.Qt.WindowMinimizeButtonHint, True)
        self.setWindowFlag(QtCore.Qt.WindowMaximizeButtonHint, True)
        self.app_logger, self.app_log_file = configure_application_logging()
        self.setupUi(self)
        self.workspace_layout = MainWorkspaceLayout(self)
        self.setupTaskPathPicker()
        self.setupProjectInitializer()
        self.setupTaskTableShortcut()
        self.logUiSignal.connect(self._appendLogUi)
        self.notificationUiSignal.connect(self._showDesktopNotificationUi)
        self.log_text_edit.setReadOnly(True)
        self.log_text_edit.setUndoRedoEnabled(False)
        self.log_text_edit.document().setMaximumBlockCount(self.log_max_blocks)
        self.log_text_edit.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.log_text_edit.customContextMenuRequested.connect(
            self.showLogContextMenu
        )
        self._elevenlabs_api_key_index = 0
        self._aux_click_count = 0
        self._aux_click_reset_timer = QtCore.QTimer(self)
        self._aux_click_reset_timer.setSingleShot(True)
        self._aux_click_reset_timer.setInterval(5000)
        self._aux_click_reset_timer.timeout.connect(self._resetAuxClicks)
        self._task_language_by_row = {}
        self._task_language_color_by_code = {}
        self.task_result_global_hotkey = DEFAULT_TASK_RESULT_HOTKEY
        self.load_task_global_hotkey = DEFAULT_LOAD_TASK_HOTKEY
        self.task_result_hotkey_manager = None
        self.load_task_hotkey_manager = None
        self.task_result_thread = None
        self.task_reference_download_thread = None
        self.task_reference_download_root = None
        self._task_result_button_text = ''
        self.loaded_project_dir = None
        self.task_loader = None
        self.google_sheet_monitor_settings = normalize_monitor_settings({})
        self.google_sheet_monitor_thread = None
        self.google_sheet_monitor_status = "未启动"
        self.google_sheet_monitor_pending = 0
        self.google_sheet_monitor_unread = 0
        self.daily_link_history = normalize_daily_link_history({})
        self.notification_tray_icon = None
        self.oral_duration_check_thread = None
        self.task_submission_audit_thread = None
        self.assign_video_thread = None
        self._assign_video_button_text = ""
        self._last_video_assign_result = None
        self.flow_guard_settings = normalize_flow_guard_settings({})
        self.flow_guard_thread = None
        self.flow_guard_status = "未启动"
        self.review_status_settings = normalize_review_status_settings({})
        self.review_status_config = load_task_result_config({})
        self.review_status_thread = None
        self.review_status_state = "未启动"

        self.init()
        self.gemini_keys = GeminiKeyManager(self.load_config(), self)
        self.gemini_save_timer = QtCore.QTimer(self)
        self.gemini_save_timer.setSingleShot(True)
        self.gemini_save_timer.setInterval(3000)
        self.gemini_save_timer.timeout.connect(self.flushGeminiKeyStatus)
        self.gemini_keys.changed.connect(self.scheduleGeminiKeySave, QtCore.Qt.ConnectionType.QueuedConnection)
        self.setupToolsMenu()
        self.setupOfflineModeIndicator()
        self.setupNotificationTray()
        self.plugin_host = PluginHost(self)
        from app_paths import APP_ROOT
        self.background_task_history_path = DATA_ROOT / 'logs' / 'background_tasks.sqlite3'
        self.background_tasks = self.plugin_host.background_tasks
        self._background_exit_pending = False
        self.background_tasks.idle.connect(self.onBackgroundTasksIdle)
        self.inventory_plugin = self.plugin_host.install(InventoryPlugin())
        # Compatibility aliases only. These tools are now owned and stopped by
        # inventory, not registered as independent plugins with the host.
        self.image_classifier_plugin = self.inventory_plugin.material_tools.classifier
        self.material_organizer_plugin = self.inventory_plugin.material_tools.organizer
        self.smart_search_plugin = self.plugin_host.install(SmartSearchPlugin())
        # One host plugin owns the tabs; original config keys and indexes remain.
        self.smart_image_search_plugin = self.smart_search_plugin.image
        self.smart_music_search_plugin = self.smart_search_plugin.music
        self.waste_reminder_plugin = self.plugin_host.install(WasteReminderPlugin())
        # Backward-compatible reference for existing settings handlers. Cooking
        # now lives inside the single Life Assistant plugin and keeps its data.
        self.cooking_assistant_plugin = self.waste_reminder_plugin.cooking
        self.ai_model_client_plugin = self.plugin_host.install(AIModelClientPlugin())
        self.image_remix_plugin = self.plugin_host.install(ImageRemixPlugin())
        self.video_prompt_assistant_plugin = self.plugin_host.install(
            VideoPromptAssistantPlugin()
        )
        self.script_segmenter_plugin = self.plugin_host.install(ScriptSegmenterPlugin())
        self.document_formatter_plugin = self.plugin_host.install(DocumentFormatterPlugin())
        self.quick_workbench_plugin = self.plugin_host.install(QuickWorkbenchPlugin())
        # QR tools and temporary TOTP now live inside Quick Workbench.
        self.temporary_totp_plugin = self.quick_workbench_plugin
        self.qr_tools_plugin = self.quick_workbench_plugin
        self.packet_video_plugin = self.plugin_host.install(PacketVideoPlugin())
        self.ai_agent_assistant_plugin = self.plugin_host.install(AIAgentAssistantPlugin())
        self.google_drive_browser_plugin = self.plugin_host.install(GoogleDriveBrowserPlugin())
        self.sheet_monitor_plugin = self.plugin_host.install(SheetMonitorPlugin())
        self.video_sorter_plugin = self.plugin_host.install(VideoSorterPlugin())
        self.batch_text_video_plugin = self.plugin_host.install(BatchTextVideoPlugin())
        self.video_stitch_plugin = self.plugin_host.install(VideoStitchPlugin())
        self.facebook_contact_sheet_plugin = None
        if FacebookContactSheetPlugin is not None:
            try:
                self.facebook_contact_sheet_plugin = self.plugin_host.install(
                    FacebookContactSheetPlugin()
                )
            except Exception:
                self.appendLog("Facebook 分镜插件加载失败，已跳过。", level=logging.ERROR)
                logging.exception("Facebook 分镜插件加载失败")
        self.task_delivery_plugin = self.plugin_host.install(TaskDeliveryPlugin())
        self.flow_assistant_plugin = self.plugin_host.install(FlowAssistantPlugin())
        # One host plugin owns Chrome profiles/hotkey and Flow; keep the old
        # controller alias for launch, connection setup and existing callers.
        self.chrome_plugin = self.flow_assistant_plugin.browser_launcher
        self.codex_account_switcher_plugin = self.plugin_host.install(
            CodexAccountSwitcherPlugin()
        )
        self.antigravity_account_switcher_plugin = (
            self.plugin_host.install(AntigravityAccountSwitcherPlugin())
            if AntigravityAccountSwitcherPlugin is not None else None
        )
        if AntigravityAccountSwitcherPlugin is None:
            self.appendLog(
                "[插件/antigravity_account_switcher] Antigravity 多账号切换插件源码缺失，"
                "加载失败；这不是设置中禁用。请恢复 app_plugins/builtin/"
                "antigravity_account_switcher 的完整源码。账号资料未删除。",
                level=logging.ERROR,
            )
        self.music_ducker_plugin = self.plugin_host.install(MusicDuckerPlugin())
        self.audio_splitter_plugin = self.plugin_host.install(AudioSplitterPlugin())
        self.task_audio_subtitle_plugin = self.plugin_host.install(
            TaskAudioSubtitlePlugin()
        )
        self.smart_video_editor_plugin = self.plugin_host.install(
            SmartVideoEditorPlugin()
        )
        self.daily_tasks_plugin = self.plugin_host.install(DailyTasksPlugin())
        self.davinci_remote_plugin = self.plugin_host.install(
            DaVinciRemotePlugin()
        )
        self.plugin_host.attach_tab_area(self.tabWidget, self.tab_2)
        from PYUI.background_tasks_pyui import BackgroundTasksWidget
        from model.CompletionShutdown import CompletionShutdown
        self.completion_shutdown = CompletionShutdown(self.background_tasks, self.requestCompletionShutdown, self,
            ready_check=lambda: '请先关闭当前模态对话框。' if QtWidgets.QApplication.activeModalWidget() is not None else '')
        self.background_tasks_page = BackgroundTasksWidget(self.background_tasks, self.tabWidget,
            shutdown_controller=self.completion_shutdown)
        self.tabWidget.insertTab(self.tabWidget.indexOf(self.tab_2) + 1, self.background_tasks_page, '后台任务')
        self.background_tasks.changed.connect(self.updateBackgroundTasksTab)
        self.updateBackgroundTasksTab()
        self.plugin_host.attach_main_menu(self.main_menu_bar)
        self.plugin_host.attach_tools_menu(self.tools_menu)
        from PYUI.node_workspace import NodeWindowController
        self.node_workspace = NodeWindowController(self)
        self.setupUtilityManagerButtons()
        self.plugin_host.start_all()

        self.load_task_hotkey_manager = GlobalHotkeyManager(
            self,
            hotkey_id=LOAD_TASK_HOTKEY_ID,
        )
        self.load_task_hotkey_manager.activated.connect(self.triggerLoadTaskFromHotkey)
        self.load_btn.clicked.connect(lambda clicked:self.loadTask())
        self.task_table_widget.cellDoubleClicked.connect(
            self.openTaskDirectoryForRow
        )
        self.task_table_widget.setSelectionMode(
            QtWidgets.QAbstractItemView.ExtendedSelection
        )
        self.task_table_widget.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.task_table_widget.customContextMenuRequested.connect(
            self.showTaskContextMenu
        )
        self.task_directory_toggle_btn.toggled.connect(
            self.toggleTaskDirectory
        )
        self.toggleTaskDirectory(False)
        self._task_result_button_text = self.tidy_task_result_btn.text()
        self.setting_btn.clicked.connect(lambda clicked:self.openSettings())
        self.about_btn.clicked.connect(lambda clicked: self.openAbout())
        self.about_btn.installEventFilter(self)
        self.printSignal.connect(self.print)
        # 快捷键冲突不能阻止主窗口启动；启动阶段只记录日志。
        self.registerLoadTaskGlobalHotkey(
            self.load_task_global_hotkey,
            show_error=False,
        )
        self.updateActionShortcutTooltips()

        self.task_list = [] #type:list[TaskData]
        self.task_color_marks = TaskColorMarks(self.task_table_widget)
        self.task_file_drop = TaskFileDropController(self, self.task_table_widget)
        self.task_pages.page_changed.connect(self.task_file_drop.clear)

        self.task_table_widget.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)

        self.task_path_edit.textChanged.connect(self.clearLoadedProject)
        self.dateEdit.dateChanged.connect(self.clearLoadedProject)

        self.startFlowParameterGuard()

        self.audio_settings = self._load_audio_settings()

        self.config_reload = ConfigHotReload(
            self.config_name, self.dump, self.applyExternalConfig, self.appendLog, self,
        )
        self.reload_config_action = self.tools_menu.addAction('重新读取配置文件')
        self.reload_config_action.setToolTip('安全设置实时应用；AI 模型、后台服务和项目路径不强制热切换')
        self.reload_config_action.triggered.connect(lambda: self.config_reload.poll(force=True))

        if self.app_log_file is not None:
            log_hint = (
                f"本地日志：{self.app_log_file}\n"
                "右键日志框可打开目录；自动轮转，最多保留约 10 MB；"
                "Python 致命错误另存于同一目录。"
            )
            self.log_text_edit.setToolTip(log_hint)
            self.appendLog(f"[日志] {log_hint.replace(chr(10), ' ')}", end="")

    def setupToolsMenu(self):
        self.main_menu_bar = QtWidgets.QMenuBar(self)
        self.main_menu_bar.setObjectName('main_menu_bar')
        self.tools_menu = self.main_menu_bar.addMenu('工具')
        self.feature_search_action = self.tools_menu.addAction('查找功能…')
        self.feature_search_action.setShortcut(QtGui.QKeySequence("Ctrl+K"))
        self.feature_search_action.triggered.connect(self.openFeatureSearch)
        self.tools_menu.addSeparator()
        self._feature_navigation = []
        for title, keywords, callback in (
            ("后台任务", "队列 进度 失败 导出 结果", lambda: self.tabWidget.setCurrentWidget(self.background_tasks_page)),
            ("程序设置", "偏好 配置", self.openSettings),
            ("插件管理", "启用 禁用", lambda: self.plugin_host.open_manager()),
        ):
            action = QtGui.QAction(title, self)
            action.triggered.connect(lambda _checked=False, run=callback: run())
            self._feature_navigation.append((action, keywords))
        self.gemini_keys_action = self.tools_menu.addAction('AI 密钥管理 · Gemini…')
        self.gemini_keys_action.setToolTip('所有插件共用的 Gemini Key、可用状态与冷却时间')
        self.gemini_keys_action.triggered.connect(self.openGeminiKeyManager)
        self.task_submission_audit_action = self.tools_menu.addAction('任务提交表自查')
        self.task_submission_audit_action.setToolTip(
            '按上传历史检查所有任务类型：列出未填写、视频类型为空和重复登记的条目，'
            '并可按类型筛选后一键补填缺失项'
        )
        self.task_submission_audit_action.triggered.connect(
            self.startTaskSubmissionAudit
        )
        self.oral_duration_check_action = self.tools_menu.addAction('口播长度检测')
        self.oral_duration_check_action.setToolTip(
            '检查任务提交表格中属于当前制作人的 1 分钟以内口播视频，'
            '超过 60 秒时自动修改视频类型'
        )
        self.oral_duration_check_action.triggered.connect(
            self.startOralDurationCheck
        )
        self.tools_menu.addSeparator()
        self.flow_guard_action = self.tools_menu.addAction("Flow 参数守卫")
        self.flow_guard_action.setCheckable(True)
        self.flow_guard_action.setChecked(self.flow_guard_settings["enabled"])
        self.flow_guard_action.setToolTip(
            "统一检查所有 Chrome 中的 Google Flow，并守住程序设置里的视频参数"
        )
        self.flow_guard_action.toggled.connect(self.toggleFlowParameterGuard)
        self.gridLayout.setMenuBar(self.main_menu_bar)

    def openFeatureSearch(self):
        from PYUI.feature_search import FeatureSearchDialog

        dialog = FeatureSearchDialog(self, [
            *self._feature_navigation,
            (self.offline_mode_action, "网络"),
            (self.gemini_keys_action, "API Key"),
        ])
        try:
            if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
                dialog.trigger_chosen()
        finally:
            dialog.deleteLater()

    def setupOfflineModeIndicator(self):
        self.network_mode_label = QtWidgets.QLabel(self.main_menu_bar)
        self.network_mode_label.setContentsMargins(8, 0, 8, 0)
        self.main_menu_bar.setCornerWidget(self.network_mode_label)
        self.offline_mode_action = self.tools_menu.addAction('离线安全模式设置…')
        self.offline_mode_action.triggered.connect(
            lambda: self.openSettings(focus_offline=True)
        )
        if is_offline():
            self.setWindowTitle(self.windowTitle() + ' [离线]')
            self.appendLog('[离线模式] 已启用应用级联网拦截；联网监视暂停，配置与本地数据保留。')
        self.updateOfflineModeIndicator(self.load_config())

    def updateOfflineModeIndicator(self, config):
        label = getattr(self, 'network_mode_label', None)
        if label is None:
            return
        offline = is_offline()
        label.setText('离线安全模式' if offline else '在线模式')
        label.setStyleSheet('color:#a33a00;font-weight:600;' if offline else '')
        next_mode = '离线' if offline_setting(config.get(OFFLINE_CONFIG_KEY)) else '在线'
        label.setToolTip(
            f'当前模式在本次运行中不会变化。配置中的下次启动模式：{next_mode}。\n'
            '工具 → 离线安全模式设置；更改后重启生效。\n'
            '--offline 启动参数仅本次强制离线。此模式不是系统防火墙。'
        )

    def _set_flow_guard_action_checked(self, checked):
        action = getattr(self, "flow_guard_action", None)
        if action is None:
            return
        action.blockSignals(True)
        action.setChecked(bool(checked))
        action.blockSignals(False)

    def updateFlowParameterGuardAction(self):
        action = getattr(self, "flow_guard_action", None)
        if action is None:
            return
        settings = self.flow_guard_settings
        action.setText("Flow 参数守卫")
        action.setToolTip(
            "状态：{}\n目标：{}\n可在“程序设置 → Flow 守卫”中调整。".format(
                self.flow_guard_status,
                format_flow_guard_targets(settings),
            )
        )

    def startFlowParameterGuard(self):
        if is_offline():
            self.flow_guard_status = '离线暂停'
            self.updateFlowParameterGuardAction()
            return
        if not self.flow_guard_settings.get("enabled"):
            self.flow_guard_status = "未启用"
            self.updateFlowParameterGuardAction()
            return
        if self.flow_guard_thread is not None:
            return
        thread = FlowParameterGuardThread(self.flow_guard_settings, self)
        thread.status.connect(self.onFlowParameterGuardStatus)
        thread.corrected.connect(self.onFlowParameterGuardCorrected)
        thread.error.connect(self.onFlowParameterGuardError)
        connect_thread_finished(thread, self, 'flow_guard_thread', self.onFlowParameterGuardFinished, pass_thread=True)
        self.flow_guard_thread = thread
        self.flow_guard_status = "正在启动…"
        self.updateFlowParameterGuardAction()
        thread.start()

    def stopFlowParameterGuard(self, wait_ms=5000):
        thread = self.flow_guard_thread
        if thread is None:
            return True
        if thread_is_active(thread):
            thread.stop()
            if not thread.wait(wait_ms):
                return False
        if self.flow_guard_thread is thread:
            self.flow_guard_thread = None
        thread.deleteLater()
        return True

    def restartFlowParameterGuard(self):
        if not self.stopFlowParameterGuard():
            QMessageBox.warning(self, "Flow 参数守卫", "后台检查仍在停止，请稍后再试。")
            return False
        self.flow_guard_status = "未启用"
        self.startFlowParameterGuard()
        return True

    def toggleFlowParameterGuard(self, enabled):
        previous_settings = dict(self.flow_guard_settings)
        self.flow_guard_settings["enabled"] = bool(enabled)
        if not self.stopFlowParameterGuard():
            self.flow_guard_settings = previous_settings
            self._set_flow_guard_action_checked(previous_settings["enabled"])
            QMessageBox.warning(self, "Flow 参数守卫", "后台检查仍在停止，请稍后再试。")
            return
        if not self.saveCurrentConfig():
            self.flow_guard_settings = previous_settings
            self._set_flow_guard_action_checked(previous_settings["enabled"])
            self.startFlowParameterGuard()
            return
        self.flow_guard_status = "正在启动…" if enabled else "未启用"
        self.startFlowParameterGuard()
        self.updateFlowParameterGuardAction()
        self.appendLog(
            "[Flow守卫] 已{}：{}。".format(
                "启用" if enabled else "关闭",
                format_flow_guard_targets(self.flow_guard_settings),
            ),
            end="",
        )

    def onFlowParameterGuardStatus(self, status):
        self.flow_guard_status = str(status)
        self.updateFlowParameterGuardAction()
        self.appendLog(f"[Flow守卫] {self.flow_guard_status}", end="")

    def onFlowParameterGuardCorrected(self, result):
        changes = result.get("changes", [])
        summary = "；".join(
            "{}：{} → {}".format(
                item.get("parameter", "参数"),
                item.get("from", "未知"),
                item.get("to", ""),
            )
            for item in changes
        )
        if not summary:
            return
        self.appendLog(f"[Flow守卫] 已自动修正 {summary}", end="")
        self.showDesktopNotification("Flow 参数已自动修正", summary)

    def onFlowParameterGuardError(self, message):
        self.flow_guard_status = "异常"
        self.updateFlowParameterGuardAction()
        self.appendLog(f"[Flow守卫错误] {message}", end="", level=logging.ERROR)
        self.showDesktopNotification("Flow 参数守卫异常", str(message), critical=True)

    def onFlowParameterGuardFinished(self, thread=None):
        thread = thread if thread is not None else self.sender()
        if self.flow_guard_thread is not thread:
            return
        if self.flow_guard_thread is thread:
            self.flow_guard_thread = None
        if self.flow_guard_settings.get("enabled") and self.flow_guard_status != "异常":
            self.flow_guard_status = "已停止"
        self.updateFlowParameterGuardAction()

    def setupClipboardMonitor(self):
        """Compatibility wrapper; clipboard ownership now belongs to the plugin."""
        return None

    def toggleClipboardMonitor(self, enabled):
        """Compatibility wrapper; use the inventory plugin command for new code."""
        return self.inventory_plugin.set_clipboard_monitor(enabled)

    def scheduleClipboardInspection(self):
        return self.inventory_plugin.schedule_clipboard_inspection()

    def inspectClipboardForGoogleLinks(self):
        return self.inventory_plugin.inspect_clipboard()

    def startOralDurationCheck(self):
        thread = self.oral_duration_check_thread
        if thread_is_active(thread):
            QMessageBox.information(self, '口播长度检测', '检测正在进行，请稍候。')
            return

        config = self.load_config()
        self.appendLog('[口播长度] 开始检查任务提交表格……', end='')
        self.oral_duration_check_action.setEnabled(False)
        thread = OralDurationCheckThread(config, self)
        thread.log.connect(
            lambda message: self.appendLog(f'[口播长度] {message}', end='')
        )
        thread.succeeded.connect(self.onOralDurationCheckSucceeded)
        thread.failed.connect(self.onOralDurationCheckFailed)
        connect_thread_finished(thread, self, 'oral_duration_check_thread', self.onOralDurationCheckFinished, pass_thread=True)
        self.oral_duration_check_thread = thread
        thread.start()

    def startTaskSubmissionAudit(self):
        thread = self.task_submission_audit_thread
        if thread_is_active(thread):
            QMessageBox.information(self, '任务提交表自查', '检查正在进行，请稍候。')
            return

        config = load_task_result_config(self.load_config())
        self.appendLog('[任务表自查] 开始对照上传历史和任务提交表格……', end='')
        self.task_submission_audit_action.setEnabled(False)
        thread = TaskSubmissionAuditThread(config, parent=self)
        thread.log.connect(
            lambda message: self.appendLog(f'[任务表自查] {message}', end='')
        )
        thread.succeeded.connect(self.onTaskSubmissionAuditSucceeded)
        thread.failed.connect(self.onTaskSubmissionAuditFailed)
        connect_thread_finished(thread, self, 'task_submission_audit_thread', self.onTaskSubmissionAuditFinished, pass_thread=True)
        self.task_submission_audit_thread = thread
        thread.start()

    def onTaskSubmissionAuditSucceeded(self, result):
        self.appendLog(
            '[任务表自查] 未填写 {} 个，视频类型为空 {} 个，重复登记 {} 个，'
            '历史补填日期有误 {} 个。'.format(
                len(result.get('missing', [])),
                len(result.get('blank_type', [])),
                len(result.get('duplicates', [])),
                len(result.get('wrong_date', [])),
            ),
            end='',
        )
        config = load_task_result_config(self.load_config())
        TaskSubmissionAuditDialog(result, config, self).exec()

    def onTaskSubmissionAuditFailed(self, message, traceback_text):
        self.appendLog(
            f'[任务表自查] 检查失败：{message}\n{traceback_text}',
            end='',
            level=logging.ERROR,
        )
        QMessageBox.critical(
            self,
            '任务提交表自查失败',
            f'{message}\n\n详细信息已写入程序日志。',
        )

    def onTaskSubmissionAuditFinished(self, thread=None):
        thread = thread if thread is not None else self.sender()
        if self.task_submission_audit_thread is not thread:
            return
        if self.task_submission_audit_thread is thread:
            self.task_submission_audit_thread = None
        self.task_submission_audit_action.setEnabled(True)
        thread.deleteLater()

    def onOralDurationCheckSucceeded(self, result):
        updated_rows = result.get('updated_rows', [])
        if updated_rows:
            rows_text = '、'.join(str(item.get('row')) for item in updated_rows)
            self.appendLog(
                f'[口播长度] 已修改 {len(updated_rows)} 行：{rows_text}',
                end='',
            )
        else:
            self.appendLog('[口播长度] 检测完成，没有需要修改的行。', end='')
        OralDurationCheckResultDialog(result, self).exec()

    def onOralDurationCheckFailed(self, message, traceback_text):
        self.appendLog(
            f'[口播长度] 检测失败：{message}\n{traceback_text}',
            end='',
            level=logging.ERROR,
        )
        QMessageBox.critical(
            self,
            '口播长度检测失败',
            f'{message}\n\n详细信息已写入程序日志。',
        )

    def onOralDurationCheckFinished(self, thread=None):
        thread = thread if thread is not None else self.sender()
        if self.oral_duration_check_thread is not thread:
            return
        if self.oral_duration_check_thread is thread:
            self.oral_duration_check_thread = None
        self.oral_duration_check_action.setEnabled(True)
        thread.deleteLater()


    def init(self):
        self.dateEdit.setDate(QDate.currentDate())
        self.tabWidget.setCurrentIndex(0)

        try:
            migrate_legacy_task_result_config(self.config_name)
        except (OSError, ValueError, json.JSONDecodeError) as error:
            print(f"迁移整理任务结果配置失败：{error}")

        if data_file(self.config_name).exists():
            with data_io.open(self.config_name, "r", encoding="utf-8") as rf:
                config = json.load(rf)
                self.load(config)
        self.applyTaskTableLabels()

    def applyTaskTableLabels(self):
        try:
            schema = load_task_table_schema()
        except Exception:
            return
        fields = ("task_id", "admin", "task_type", "task_date", "task_audio_type")
        for column, field_name in enumerate(fields):
            item = self.task_table_widget.horizontalHeaderItem(column)
            if item is not None:
                item.setText(field_label(schema, field_name))

    def setupUtilityManagerButtons(self):
        insert_index = self.verticalLayout.indexOf(self.audio_generation_layout)

        def remove_legacy_layout(layout):
            self.verticalLayout.removeItem(layout)
            while layout.count():
                item = layout.takeAt(0)
                child_layout = item.layout()
                if child_layout is not None:
                    while child_layout.count():
                        child = child_layout.takeAt(0)
                        if child.widget() is not None:
                            child.widget().hide()
                            child.widget().deleteLater()
                    child_layout.deleteLater()
                widget = item.widget()
                if widget is not None:
                    widget.hide()
                    widget.deleteLater()
            layout.deleteLater()

        for legacy_layout in (
            self.audio_generation_layout,
            self.subtitle_generation_action_layout,
            self.subtitle_word_options_layout,
            self.subtitle_gap_options_layout,
            self.chrome_buttons_layout,
            self.music_ducker_layout,
        ):
            remove_legacy_layout(legacy_layout)

        legacy_tidy_button = self.tidy_task_result_btn
        self.verticalLayout.removeWidget(legacy_tidy_button)
        legacy_tidy_button.hide()
        legacy_tidy_button.deleteLater()

        self.plugin_main_frame = QtWidgets.QFrame(self.common_tools)
        self.plugin_main_frame.setObjectName("plugin_main_frame")
        self.plugin_main_frame.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.plugin_main_layout = QtWidgets.QVBoxLayout(self.plugin_main_frame)
        self.plugin_main_layout.setContentsMargins(0, 0, 0, 0)
        self.plugin_main_layout.setSpacing(8)
        self.plugin_main_layout.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        self.plugin_main_scroll = PluginPanelScrollArea(self.common_tools)
        self.plugin_main_scroll.setObjectName("plugin_main_scroll")
        self.workspace_layout.bind_plugin_scroll(self.plugin_main_scroll)
        self.plugin_main_scroll.setWidget(self.plugin_main_frame)
        self.verticalLayout.insertWidget(insert_index, self.plugin_main_scroll, 1)
        self.plugin_host.attach_main_widget_area(
            self.plugin_main_frame,
            self.plugin_main_layout,
            compatibility_ids=(
                "task_audio_subtitle.quick_actions", "flow_assistant.quick_actions",
                "music_ducker.quick_actions", "task_delivery.quick_actions",
            ),
        )
        self.plugin_main_scroll._sync_content_width()

        media_actions = self.task_audio_subtitle_plugin.quick_actions
        chrome_actions = self.chrome_plugin.quick_actions
        music_actions = self.music_ducker_plugin.quick_actions
        quick_actions = self.task_delivery_plugin.quick_actions
        if any(item is None for item in (
            media_actions, chrome_actions, music_actions, quick_actions
        )):
            raise RuntimeError("插件没有创建完整的主界面快捷控件。")

        self.gen_audio_btn = media_actions.audio_button
        self.audio_use_task_name_checkbox = (
            media_actions.use_task_name_checkbox
        )
        self.gen_vtt_btn = media_actions.subtitle_button
        self.subtitle_line_break_checkbox = media_actions.line_break_checkbox
        self.subtitle_max_words_spinbox = media_actions.max_words_spinbox
        self.subtitle_gap_ms_spinbox = media_actions.gap_ms_spinbox
        self.open_chrome_btn = chrome_actions.open_button
        self.launch_next_chrome_btn = chrome_actions.next_button
        self.music_ducker_checkbox = music_actions.checkbox
        self.music_ducker_settings_btn = music_actions.settings_button
        # Compatibility aliases keep existing host tests and external helpers
        # working while ownership of the buttons moves to the plugin.
        self.tidy_task_result_btn = quick_actions.organize_button
        self.daily_links_btn = quick_actions.daily_links_button
        self.review_status_btn = quick_actions.review_status_button
        if not self.plugin_host.is_enabled("task_audio_subtitle"):
            # Shared subtitle readers still use these legacy aliases; initialize
            # them from disk without starting the audio plugin or any model.
            self.load(self.load_config())

        # Removed from the fixed tools area: both features now use plugin menus.
        self.verticalLayout.removeWidget(self.assign_video_btn)
        self.assign_video_btn.hide()
        self.updateDailyLinksButton()
        self.updateReviewStatusButton()

        setting_index = self.verticalLayout.indexOf(self.setting_btn)
        self.verticalLayout.removeWidget(self.setting_btn)
        self.footer_buttons_layout = QtWidgets.QHBoxLayout()
        self.footer_buttons_layout.setObjectName("footer_buttons_layout")
        self.about_btn = QtWidgets.QPushButton("关于", self.common_tools)
        self.about_btn.setObjectName("about_btn")
        self.about_btn.setToolTip("查看程序说明和已确认的维护复盘")
        self.footer_buttons_layout.addWidget(self.setting_btn, 1)
        self.footer_buttons_layout.addWidget(self.about_btn)
        self.verticalLayout.insertLayout(setting_index, self.footer_buttons_layout)
        self.workspace_layout._update_tools_width()

    def openAbout(self):
        AboutDialog(self).exec()

    def _resetAuxClicks(self):
        self._aux_click_count = 0

    def _showAuxNotice(self):
        IntervalPrompt(self).exec()

    def eventFilter(self, watched, event):
        if watched is getattr(self, 'about_btn', None) and event.type() in {
            QtCore.QEvent.MouseButtonPress,
            QtCore.QEvent.MouseButtonDblClick,
        }:
            if event.button() == QtCore.Qt.RightButton:
                self._aux_click_count += 1
                self._aux_click_reset_timer.start()
                if self._aux_click_count >= 10:
                    self._resetAuxClicks()
                    self._aux_click_reset_timer.stop()
                    QtCore.QTimer.singleShot(0, self._showAuxNotice)
                return True
            self._resetAuxClicks()
            self._aux_click_reset_timer.stop()
        return super().eventFilter(watched, event)

    # Compatibility entry points retained for scripts that call the old host API.
    def updateDailyLinksButton(self):
        return self.task_delivery_plugin.controller.update_daily_links_button()

    def openDailyLinks(self):
        return self.task_delivery_plugin.open_daily_links()

    def updateReviewStatusButton(self, snapshot=None):
        return self.task_delivery_plugin.controller.update_review_status_button(snapshot)

    def openReviewStatus(self):
        return self.task_delivery_plugin.open_review_status()

    def startReviewStatusMonitor(self):
        if not self.plugin_host.is_enabled("task_delivery"):
            return True
        return self.task_delivery_plugin.controller.start_review_status_monitor()

    def stopReviewStatusMonitor(self, wait_ms=10000):
        return self.task_delivery_plugin.controller.stop_review_status_monitor(wait_ms)

    def restartReviewStatusMonitor(self):
        return self.task_delivery_plugin.controller.restart_review_status_monitor()

    def requestReviewStatusCheck(self):
        return self.task_delivery_plugin.controller.request_review_status_check()

    def recordTaskResultHistory(self, result):
        return self.task_delivery_plugin.controller.record_task_result_history(result)
    def setupNotificationTray(self):
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = self.windowIcon()
        if icon.isNull():
            icon = self.style().standardIcon(QtWidgets.QStyle.SP_MessageBoxInformation)
        self.notification_tray_icon = QtWidgets.QSystemTrayIcon(icon, self)
        self.notification_tray_icon.setToolTip("辅助小工具提醒")
        self.notification_tray_icon.show()

    def showDesktopNotification(self, title, message, critical=False):
        if QtCore.QThread.currentThread() != self.thread():
            self.notificationUiSignal.emit(str(title), str(message), bool(critical))
            return
        self._showDesktopNotificationUi(str(title), str(message), bool(critical))

    @QtCore.pyqtSlot(str, str, bool)
    def _showDesktopNotificationUi(self, title, message, critical):
        QtWidgets.QApplication.beep()
        if self.notification_tray_icon is not None:
            icon = (
                QtWidgets.QSystemTrayIcon.Critical
                if critical
                else QtWidgets.QSystemTrayIcon.Information
            )
            self.notification_tray_icon.showMessage(title, message, icon, 10_000)

    def clearLoadedProject(self, _value=None):
        loader = getattr(self, 'task_loader', None)
        if loader is not None:
            loader.cancel('任务路径或日期已改变，旧读取已取消。')
        self.loaded_project_dir = None
        if hasattr(self, 'task_color_marks'):
            self.task_color_marks.bind_project(None)
        if hasattr(self, 'task_file_drop'):
            self.task_file_drop.clear()
        if hasattr(self, 'plugin_host'): self.plugin_host.notify_project_changed(None)

    def updateGoogleSheetDownloadTarget(self):
        if hasattr(self, 'task_color_marks'):
            self.task_color_marks.bind_project(self.loaded_project_dir)
        self.plugin_host.notify_project_changed(self.loaded_project_dir, validated=True)

    def startGoogleSheetMonitor(self):
        if is_offline():
            self.google_sheet_monitor_status = '离线暂停'
            self.updateGoogleSheetMonitorButton()
            return
        plugin = self.__dict__.get('sheet_monitor_plugin')
        if plugin is None: return SheetMonitorPlugin.startGoogleSheetMonitor(self)
        if self.plugin_host.is_enabled('sheet_monitor'): return plugin.startGoogleSheetMonitor()
        return True

    def stopGoogleSheetMonitor(self, wait_ms=5000):
        return self.sheet_monitor_plugin.stopGoogleSheetMonitor(wait_ms)

    def restartGoogleSheetMonitor(self):
        return self.sheet_monitor_plugin.restartGoogleSheetMonitor()

    def onGoogleSheetMonitorFinished(self, *args, **kwargs):
        return self.sheet_monitor_plugin.onGoogleSheetMonitorFinished(*args, **kwargs)

    def onGoogleSheetMonitorStatus(self, *args, **kwargs):
        return self.sheet_monitor_plugin.onGoogleSheetMonitorStatus(*args, **kwargs)

    def onGoogleSheetQueueChanged(self, *args, **kwargs):
        return self.sheet_monitor_plugin.onGoogleSheetQueueChanged(*args, **kwargs)

    def onGoogleSheetLinksDetected(self, *args, **kwargs):
        return self.sheet_monitor_plugin.onGoogleSheetLinksDetected(*args, **kwargs)

    def onGoogleSheetDownloadResult(self, *args, **kwargs):
        return self.sheet_monitor_plugin.onGoogleSheetDownloadResult(*args, **kwargs)

    def updateGoogleSheetMonitorButton(self, *args, **kwargs):
        return self.sheet_monitor_plugin.updateGoogleSheetMonitorButton(*args, **kwargs)

    def openGoogleSheetMonitor(self, *args, **kwargs):
        return self.sheet_monitor_plugin.openGoogleSheetMonitor(*args, **kwargs)

    def openInventoryManager(self, material_sources=None, source_label="剪贴板"):
        """Compatibility entry point for callers that predate the plugin API."""
        return self.inventory_plugin.open_manager(
            material_sources=material_sources,
            source_label=source_label,
        )

    def refreshInventoryStatus(self):
        """Compatibility entry point for the extracted inventory plugin."""
        return self.inventory_plugin.refresh_status()

    def toggleTaskDirectory(self, expanded):
        self.file_explorer_tree_view.setVisible(expanded)
        if expanded:
            self.workspace_layout.restore_directory()
            if self.loaded_project_dir is not None:
                self.file_explorer_tree_view.load_directory(self.loaded_project_dir, validated=True)
        self.task_directory_toggle_btn.setArrowType(
            QtCore.Qt.DownArrow if expanded else QtCore.Qt.RightArrow
        )

    def getTodayDir(self):
        root = self.task_path_edit.text().strip()
        task_dir = pathlib.Path(root)
        if not root or not task_dir.is_dir():
            self.Critical(
                f"任务根目录不存在或不是文件夹：\n{root or '（未填写）'}\n\n"
                "请点击任务路径右侧的“…”选择包含每日日期文件夹的根目录，"
                "例如选择“任务”，而不是它里面的“1005”。"
            )
            return None

        task_date = self.dateEdit.date().toString("MMdd")
        today_dir = task_dir.joinpath(task_date)
        return today_dir

    def setupTaskPathPicker(self):
        self.open_task_path_btn.setToolTip(
            "选择任务根目录（包含 1005 等每日日期文件夹），不是单个日期目录；选择后点击“加载”。"
        )
        self.open_task_path_btn.clicked.connect(self.chooseTaskPath)

    def chooseTaskPath(self, _checked=False):
        try:
            current = self.task_path_edit.text().strip()
            initial = pathlib.Path(current) if current else pathlib.Path.home()
            if not initial.is_dir():
                initial = initial.parent if initial.parent.is_dir() else pathlib.Path.home()
            selected = QtWidgets.QFileDialog.getExistingDirectory(
                self, "选择任务根目录（包含每日日期文件夹）", str(initial),
            )
            if selected:
                self.task_path_edit.setText(QtCore.QDir.toNativeSeparators(selected))
        except Exception as error:
            logging.exception("选择任务根目录失败")
            self.appendLog(f"选择任务根目录失败：{error}", level=logging.ERROR)
            self.Critical(f"无法选择任务根目录：{error}")

    def setupTaskTableShortcut(self):
        self.open_today_table_btn = QtWidgets.QPushButton("打开今日表格", self)
        self.open_today_table_btn.setObjectName("open_today_table_btn")
        self.open_today_table_btn.setToolTip(
            "打开当前目标日期目录里的本地任务登记表；修改目标日期可打开其他天的表格。"
        )
        self.open_today_table_btn.clicked.connect(
            lambda _checked=False: self.openTodayTaskTable()
        )
        self.task_list_header_layout.insertWidget(1, self.open_today_table_btn)

    def openTodayTaskTable(self):
        try:
            today_dir = self.getTodayDir()
            if today_dir is None:
                return False
            file_name = str(self.load_config().get("task_table_file_name") or "tasks.ods").strip()
            if (file_name in {"", ".", ".."}
                    or pathlib.Path(file_name).name != file_name):
                QMessageBox.warning(self, "打开今日表格", "任务表格文件名无效，请检查程序设置。")
                return False
            table_path = today_dir / file_name
            if not table_path.is_file():
                QMessageBox.warning(
                    self, "打开今日表格",
                    _missing_task_table_message(today_dir, file_name),
                )
                return False
            if not QtGui.QDesktopServices.openUrl(
                QtCore.QUrl.fromLocalFile(str(table_path.resolve()))
            ):
                raise OSError("系统无法打开表格，请安装或关联支持 ODS 的表格软件。")
        except Exception as error:
            logging.exception("打开任务登记表失败")
            self.appendLog(f"打开任务登记表失败：{error}", level=logging.ERROR)
            QMessageBox.warning(self, "打开今日表格", str(error))
            return False
        self.appendLog(f"已打开任务登记表：{table_path}")
        return True

    def initializeProjectDirectory(self):
        """Create the selected project directory and seed its task workbook once."""
        today_dir = self.getTodayDir()
        if today_dir is None:
            return None
        config = self.load_config()
        table_file_name = str(config.get("task_table_file_name") or "tasks.ods").strip()
        if not table_file_name or pathlib.Path(table_file_name).name != table_file_name:
            self.Critical("任务表格文件名无效，请在程序设置中检查。")
            return None

        try:
            configured_template = str(
                config.get("task_table_template_path") or ""
            ).strip()
            template_candidates = task_table_template_candidates(
                APP_ROOT, configured_template, getattr(sys, "_MEIPASS", None),
            )
            result = initialize_project_directory(
                today_dir,
                table_file_name,
                template_candidates,
                add_daily_stat_headers=True,
                task_schema=load_task_table_schema(),
            )
            if result.get("missing_template"):
                self.Critical(
                    f"日期目录已创建：\n{today_dir.resolve()}\n\n"
                    "但没有找到任务表格模板，尚未生成登记表。\n"
                    "已检查这些模板位置：\n"
                    + "\n".join(str(path.resolve()) for path in template_candidates)
                    + f"\n\n请把模板放到：\n{APP_ROOT / '任务登记表格.ods'}\n"
                    "然后再次点击“创建任务文件夹”。",
                )
                return today_dir
            if result["copied"]:
                self.appendLog(f"已复制任务表格模板：{result['table_path']}")
            else:
                self.appendLog(
                    f"项目目录已存在，保留原任务表格：{result['table_path']}"
                )
            self.file_explorer_tree_view.load_directory(today_dir)
            self.appendLog(f"项目目录初始化完成：{today_dir}")
            QMessageBox.information(
                self, "任务目录已准备好",
                f"目标日期：{self.dateEdit.date().toString('yyyy-MM-dd')}\n"
                f"目录：{today_dir.resolve()}\n登记表：{result['table_path'].resolve()}\n\n"
                + ("已复制模板。" if result["copied"] else "已有登记表，已保留原内容。")
                + "现在可以点击“加载”。",
            )
            return today_dir
        except Exception as error:
            logging.exception("初始化项目目录失败")
            self.Critical(f"初始化项目目录失败：{error}")
            self.appendLog(f"初始化项目目录失败：{error}", level=logging.ERROR)
            return None

    def setupProjectInitializer(self):
        self.create_id_folder_btn.setToolTip(
            "按当前目标日期创建 MMDD 文件夹并复制任务登记表模板；已有登记表不会覆盖。"
        )
        self.create_id_folder_btn.clicked.connect(
            lambda _checked=False: self.initializeProjectDirectory()
        )

    def Critical(self,text):
        QMessageBox.critical(self, "错误", text)

    def _ensureTaskLoader(self):
        if getattr(self, 'task_loader', None) is None:
            self.task_loader = TaskLoadController(self, reader=ReadTaskOds2,
                schema_loader=load_task_table_schema, missing_message=_missing_task_table_message)
        return self.task_loader

    def loadTask(self):
        # Capture only widget values here. Config, directory checks, ODS and
        # language detection all run outside the GUI thread.
        return self._ensureTaskLoader().request(self.task_path_edit.text(),
            self.dateEdit.date().toString('MMdd'), self.config_name)

    @contextmanager
    def batchTaskTableUpdate(self):
        """Suspend ResizeToContents and repaints so bulk updates stay O(N) instead of O(N^2)."""
        depth = getattr(self, '_task_table_batch_depth', 0)
        self._task_table_batch_depth = depth + 1
        if depth > 0:
            try:
                yield
            finally:
                self._task_table_batch_depth -= 1
            return
        table = self.task_table_widget
        header = table.horizontalHeader()
        updates = table.updatesEnabled()
        prev_modes = [header.sectionResizeMode(col) for col in range(table.columnCount())]
        table_blocker = QtCore.QSignalBlocker(table)
        table.setUpdatesEnabled(False)
        try:
            interactive = getattr(QHeaderView, 'Interactive', QHeaderView.ResizeMode.Interactive)
            header.setSectionResizeMode(interactive)
            yield
        finally:
            self._task_table_batch_depth -= 1
            del table_blocker
            for col, mode in enumerate(prev_modes):
                if col < table.columnCount():
                    header.setSectionResizeMode(col, mode)
            table.resizeColumnsToContents()
            table.setUpdatesEnabled(updates)
            table.viewport().update()

    def _populateTaskRow(self, row, task, language_code):
        table = self.task_table_widget
        data_col = [task.task_id, task.admin, task.task_type, task.task_date, task.task_audio_type]
        language_name = self.getTaskLanguageName(language_code)
        hover_text = task_hover_text(task, language_name, language_code)
        tooltip = tooltip_html((hover_text,))
        background = None
        if language_code != "sk":
            background = QtGui.QBrush(QtGui.QColor(self.getTaskLanguageColor(language_code)))
        dark_fg = QtGui.QBrush(QtGui.QColor("#202124")) if background is not None else None
        for c_i, c_a in enumerate(data_col):
            item = QtWidgets.QTableWidgetItem(str(c_a or ""))
            item.setFlags(item.flags() & ~QtCore.Qt.ItemIsEditable)
            item.setToolTip(tooltip)
            if c_i == 0:
                item.setData(TASK_HOVER_TEXT_ROLE, hover_text)
            if background is not None:
                item.setBackground(background)
                item.setForeground(dark_fg)
            table.setItem(row, c_i, item)

    def refreshTaskWidget(self, languages=None, *, refresh_badges=True):
        with self.batchTaskTableUpdate():
            self._fillTaskWidget(languages, refresh_badges=refresh_badges)

    def _fillTaskWidget(self, languages=None, *, refresh_badges=True):
        if languages is not None and len(languages) != len(self.task_list):
            raise ValueError('语言检测结果与当前任务不一致，未应用旧结果。')
        self.task_table_widget.clearSelection()
        self.task_table_widget.setRowCount(len(self.task_list))
        self._task_language_by_row = {}
        self._task_language_color_by_code = {}
        for index, task in enumerate(self.task_list):
            language_code = languages[index] if languages is not None else self.detectTaskLanguage(task)
            self._task_language_by_row[index] = language_code
            self._populateTaskRow(index, task, language_code)

        if hasattr(self, 'task_pages'):
            self.task_pages.set_tasks(self.task_list)
        if refresh_badges and hasattr(self, 'plugin_host'):
            self.plugin_host.refresh_task_badges()

    def openTaskDirectoryForRow(self, row, _column):
        if row < 0 or row >= len(self.task_list):
            return
        today_dir = self.getTodayDir()
        if today_dir is None:
            return

        task = self.task_list[row]
        try:
            task_dir = task_directory_for(
                today_dir, task.task_type, task.task_id
            )
            data_directory(task_dir).ensure(parents=True, exist_ok=True)
            os.startfile(str(task_dir))
        except (OSError, ValueError) as error:
            self.Critical(
                "无法打开任务 {} 的目录：{}".format(task.task_id, error)
            )

    def selectedTaskRows(self):
        selection_model = self.task_table_widget.selectionModel()
        if selection_model is None:
            return []
        return sorted({index.row() for index in selection_model.selectedRows()
                       if not self.task_table_widget.isRowHidden(index.row())})

    def visibleTaskRows(self):
        table = self.task_table_widget
        return [row for row in range(min(table.rowCount(), len(self.task_list))) if not table.isRowHidden(row)]

    def showTaskContextMenu(self, position):
        index = self.task_table_widget.indexAt(position)
        if not index.isValid():
            return
        if index.row() not in self.selectedTaskRows():
            self.task_table_widget.clearSelection()
            self.task_table_widget.selectRow(index.row())
        rows = self.selectedTaskRows()
        if not rows:
            return

        menu = QtWidgets.QMenu(self.task_table_widget)
        plugin_actions = self.plugin_host.populate_task_context_menu(menu, rows)
        self.node_workspace.populate_task_menu(menu, rows)
        menu.addSeparator()
        reload_row_action = menu.addAction(
            "重载当前任务条目"
            if len(rows) == 1
            else f"重载所选 {len(rows)} 个任务条目"
        )
        if hasattr(self, 'task_color_marks'):
            self.task_color_marks.add_menu(menu, rows)
        open_action = menu.addAction(
            "打开任务目录"
            if len(rows) == 1
            else f"打开所选 {len(rows)} 个任务目录"
        )
        create_action = menu.addAction(
            "创建任务文件夹" if len(rows) == 1 else f"创建所选 {len(rows)} 个任务文件夹"
        )
        copy_path_action = menu.addAction("复制任务目录路径")
        menu.addSeparator()
        copy_id_action = menu.addAction("复制任务编号")
        copy_name_action = menu.addAction("复制任务名称")
        copy_text_action = menu.addAction("复制语音文案")

        selected = menu.exec(
            self.task_table_widget.viewport().mapToGlobal(position)
        )
        if selected in plugin_actions:
            return
        if selected == reload_row_action:
            self.reloadSelectedTaskRows(rows)
        elif selected == open_action:
            self.openSelectedTaskDirectories(rows)
        elif selected == create_action:
            self.createSelectedTaskDirectories(rows)
        elif selected == copy_path_action:
            self.copySelectedTaskDirectoryPaths(rows)
        elif selected == copy_id_action:
            self.copySelectedTaskValues(rows, "task_id", "任务编号")
        elif selected == copy_name_action:
            self.copySelectedTaskValues(rows, "task_name", "任务名称")
        elif selected == copy_text_action:
            self.copySelectedTaskValues(rows, "task_audio_text", "语音文案")

    def reloadSelectedTaskRows(self, rows):
        valid_rows = [row for row in rows if 0 <= row < len(self.task_list)]
        if not valid_rows:
            return False
        if self.loaded_project_dir is None:
            return self.loadTask()
        targets = [
            (row, self.task_list[row].task_type, self.task_list[row].task_id, self.task_list[row].source_row)
            for row in valid_rows
        ]
        return self._ensureTaskLoader().request_rows(
            self.task_path_edit.text(),
            self.dateEdit.date().toString('MMdd'),
            self.config_name,
            targets,
        )

    def applyReloadedTaskRows(self, result, targets):
        by_exact = {}
        by_type_id = {}
        by_source_row = {}
        for idx, task in enumerate(result.tasks):
            lang = result.languages[idx] if idx < len(result.languages) else 'unknown'
            pair = (task, lang)
            by_exact[(task.task_type, task.task_id, task.source_row)] = pair
            by_type_id.setdefault((task.task_type, task.task_id), []).append(pair)
            if task.source_row is not None:
                by_source_row.setdefault(task.source_row, pair)

        updated_rows = []
        updated_tasks = []
        missing_count = 0
        with self.batchTaskTableUpdate():
            for row, old_type, old_id, old_source_row in targets:
                if not (0 <= row < len(self.task_list)):
                    missing_count += 1
                    continue
                matched = by_exact.get((old_type, old_id, old_source_row))
                if matched is None:
                    candidates = by_type_id.get((old_type, old_id))
                    if candidates:
                        if len(candidates) == 1 or old_source_row is None:
                            matched = candidates[0]
                        else:
                            matched = min(
                                candidates,
                                key=lambda pair: abs((pair[0].source_row or 0) - old_source_row),
                            )
                if matched is None and old_source_row is not None:
                    matched = by_source_row.get(old_source_row)
                if matched is None:
                    missing_count += 1
                    continue
                new_task, new_lang = matched
                self.task_list[row] = new_task
                if not hasattr(self, '_task_language_by_row'):
                    self._task_language_by_row = {}
                self._task_language_by_row[row] = new_lang
                self._populateTaskRow(row, new_task, new_lang)
                updated_rows.append(row)
                updated_tasks.append(new_task)

            if updated_rows:
                if hasattr(self, 'task_pages'):
                    self.task_pages.set_tasks(self.task_list)
                if hasattr(self, 'task_color_marks'):
                    self.task_color_marks.bind_project(self.loaded_project_dir)
                if hasattr(self, 'plugin_host'):
                    controller = getattr(self.plugin_host, '_task_badge_controller', None)
                    if controller is not None:
                        controller.update_rows(self.loaded_project_dir, updated_rows)

        if updated_tasks and self.loaded_project_dir is not None:
            if any(getattr(task, 'task_reference_link', '') for task in updated_tasks):
                try:
                    self.startTaskReferenceDownloads(self.loaded_project_dir, tasks_override=updated_tasks)
                except Exception as error:
                    self.appendLog('[任务加载] 条目已重载，附加参考文件核对失败：{}'.format(error), level=logging.WARNING)
        return updated_rows, missing_count

    def taskTargetsForRows(self, rows, require_loaded=True):
        if require_loaded and self.loaded_project_dir is None:
            QMessageBox.information(
                self,
                "请先加载任务",
                "任务路径或日期可能已经变化，请先点击“加载”确认当前任务目录。",
            )
            return []
        root_dir = (
            pathlib.Path(self.loaded_project_dir)
            if self.loaded_project_dir is not None
            else self.getTodayDir()
        )
        if root_dir is None:
            return []
        targets = []
        errors = []
        for row in rows:
            if row < 0 or row >= len(self.task_list):
                continue
            task = self.task_list[row]
            try:
                target_dir = task_directory_for(
                    root_dir,
                    task.task_type,
                    task.task_id,
                )
            except ValueError as error:
                errors.append(f"第 {row + 1} 行：{error}")
                continue
            task_name = str(getattr(task, "task_name", "") or "").strip()
            label = str(task.task_id)
            if task_name:
                label += f" | {task_name}"
            targets.append({
                "row": row,
                "task": task,
                "label": label,
                "target_dir": str(target_dir),
            })
        if errors:
            QMessageBox.warning(
                self,
                "部分任务目录无效",
                "以下任务无法确定安全的目录，本次操作已取消：\n"
                + "\n".join(errors),
            )
            return []
        return targets

    def assignMaterialImagesToTasks(self, rows=None):
        """Compatibility entry point for the extracted inventory plugin."""
        return self.inventory_plugin.assign_images_to_tasks(rows)

    def openSelectedTaskDirectories(self, rows=None):
        rows = self.selectedTaskRows() if rows is None else list(rows)
        targets = self.taskTargetsForRows(rows)
        if not targets:
            return
        if len(targets) > 5:
            answer = QMessageBox.question(
                self,
                "打开多个目录",
                f"将同时打开 {len(targets)} 个任务目录，继续吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        failures = []
        for target in targets:
            task_dir = pathlib.Path(target["target_dir"])
            try:
                data_directory(task_dir).ensure(parents=True, exist_ok=True)
                os.startfile(str(task_dir))
            except OSError as error:
                failures.append(f"{target['label']}：{error}")
        if failures:
            QMessageBox.warning(
                self,
                "部分目录打开失败",
                "\n".join(failures),
            )

    def copySelectedTaskDirectoryPaths(self, rows=None):
        rows = self.selectedTaskRows() if rows is None else list(rows)
        targets = self.taskTargetsForRows(rows)
        if not targets:
            return
        text = "\n".join(target["target_dir"] for target in targets)
        set_internal_clipboard_text(text)
        self.appendLog(f"已复制 {len(targets)} 个任务目录路径。", end="")

    def createSelectedTaskDirectories(self, rows=None):
        targets = self.taskTargetsForRows(self.selectedTaskRows() if rows is None else rows)
        if not targets:
            return
        created, existing, failures = create_task_directories(targets)
        message = f"创建任务文件夹：新建 {created} 个，已存在 {existing} 个，失败 {len(failures)} 个。"
        self.appendLog(message + ("\n" + "\n".join(failures) if failures else ""))
        if failures:
            details = "\n".join(failures[:12])
            if len(failures) > 12:
                details += f"\n另有 {len(failures) - 12} 条，请查看日志。"
            QMessageBox.warning(self, "部分任务文件夹未创建", message + "\n\n" + details)

    def copySelectedTaskValues(self, rows, attribute, label):
        values = []
        for row in rows:
            if row < 0 or row >= len(self.task_list):
                continue
            value = str(getattr(self.task_list[row], attribute, "") or "").strip()
            if value:
                values.append(value)
        if not values:
            QMessageBox.information(self, f"复制{label}", f"所选任务没有{label}。")
            return
        set_internal_clipboard_text("\n".join(values))
        self.appendLog(f"已复制 {len(values)} 条{label}。", end="")

    def startTaskReferenceDownloads(self, today_dir, *, tasks_override=None):
        if is_offline():
            self.appendLog('[离线模式] 参考文件自动下载已暂停，本地缓存保留。')
            return
        if (
            self.task_reference_download_thread is not None
            and thread_is_active(self.task_reference_download_thread)
        ):
            self._pending_task_reference_project = pathlib.Path(today_dir)
            self.appendLog("参考文件仍在后台处理，当前项目已排队核对，不重复启动下载。")
            return

        target_tasks = self.task_list if tasks_override is None else list(tasks_override)
        thread = TaskReferenceDownloadThread([], self, tasks=target_tasks, root_dir=today_dir,
                                             config_path=getattr(self, 'config_name', None))
        thread.log.connect(self.onTaskReferenceDownloadLog)
        thread.completed.connect(self.onTaskReferenceDownloadCompleted)
        connect_thread_finished(thread, self, 'task_reference_download_thread', self.onTaskReferenceDownloadFinished)
        self.task_reference_download_thread = thread
        self.task_reference_download_root = pathlib.Path(today_dir)
        self.appendLog("正在后台核对参考文件和本地下载索引；不阻塞任务列表。")
        thread.start()

    def onTaskReferenceDownloadLog(self, text):
        self.appendLog(text)

    def onTaskReferenceDownloadCompleted(self, result):
        self.appendLog(
            "参考文件处理完成：下载 {downloaded}，修正乱码名 {repaired}，"
            "本地索引 {cached}，联网确认已有 {skipped}，失败 {failed}。".format(
                **result
            )
        )
        if (self.task_reference_download_root is not None
                and self.loaded_project_dir == self.task_reference_download_root
                and self.file_explorer_tree_view.isVisible()):
            self.file_explorer_tree_view.load_directory(
                self.task_reference_download_root, validated=True
            )

    def onTaskReferenceDownloadFinished(self):
        thread = self.task_reference_download_thread
        self.task_reference_download_thread = None
        self.task_reference_download_root = None
        if thread is not None:
            thread.deleteLater()
        pending = getattr(self, '_pending_task_reference_project', None)
        self._pending_task_reference_project = None
        if pending is not None and self.loaded_project_dir == pending:
            self.startTaskReferenceDownloads(pending)

    def detectTaskLanguage(self, task):
        try:
            loader = getattr(self, 'task_loader', None)
            if loader is not None:
                return loader.engine.language(task.task_audio_text or '')[0]
            return get_text_language(task.task_audio_text or "") or "unknown"
        except Exception as error:
            print(f"语言检测失败（任务 {task.task_id}）: {error}")
            return "unknown"

    def getTaskLanguageColor(self, language_code):
        if language_code not in self._task_language_color_by_code:
            color_index = len(self._task_language_color_by_code) % len(self.task_language_colors)
            self._task_language_color_by_code[language_code] = self.task_language_colors[color_index]
        return self._task_language_color_by_code[language_code]

    def getTaskLanguageName(self, language_code):
        return self.task_language_names.get(language_code, language_code)

    def markTaskLanguages(self, languages=None):
        """检测任务语音语言并给非斯洛伐克语任务整行着色。"""
        self._task_language_by_row = {}
        self._task_language_color_by_code = {}
        language_counts = {}

        if languages is not None and len(languages) != len(self.task_list):
            raise ValueError('语言检测结果与当前任务不一致，未应用旧结果。')
        for row, task in enumerate(self.task_list):
            language_code = languages[row] if languages is not None else self.detectTaskLanguage(task)
            self._task_language_by_row[row] = language_code
            language_counts[language_code] = language_counts.get(language_code, 0) + 1

            language_name = self.getTaskLanguageName(language_code)
            hover_text = task_hover_text(task, language_name, language_code)
            tooltip = tooltip_html((hover_text,))
            background = None
            if language_code != "sk":
                background = QtGui.QBrush(QtGui.QColor(
                    self.getTaskLanguageColor(language_code)
                ))

            for column in range(self.task_table_widget.columnCount()):
                item = self.task_table_widget.item(row, column)
                if item is None:
                    continue
                item.setToolTip(tooltip)
                if column == 0:
                    item.setData(TASK_HOVER_TEXT_ROLE, hover_text)
                if background is None:
                    item.setBackground(QtGui.QBrush())
                else:
                    item.setBackground(background)
                    item.setForeground(QtGui.QBrush(QtGui.QColor("#202124")))

        return language_counts


    def appendLog(self, text, end="", level=logging.INFO):
        content = redact_sensitive_text(f"{text}{end}").rstrip("\r\n")
        if not content:
            return
        self.app_logger.log(level, content)
        if QtCore.QThread.currentThread() != self.thread():
            self.logUiSignal.emit(content)
            return
        self._appendLogUi(content)

    @QtCore.pyqtSlot(str)
    def _appendLogUi(self, content):
        cursor = self.log_text_edit.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        if not self.log_text_edit.document().isEmpty():
            cursor.insertBlock()
        cursor.insertText(content)
        self.log_text_edit.setTextCursor(cursor)
        self.log_text_edit.ensureCursorVisible()

    def showLogContextMenu(self, position):
        menu = self.log_text_edit.createStandardContextMenu()
        if self.app_log_file is not None:
            menu.addSeparator()
            open_logs_action = menu.addAction("打开本地日志目录")
            open_logs_action.triggered.connect(self.openLocalLogDirectory)
        menu.exec(self.log_text_edit.mapToGlobal(position))

    def openLocalLogDirectory(self):
        if self.app_log_file is None:
            return
        log_dir = pathlib.Path(self.app_log_file).parent
        opened = QtGui.QDesktopServices.openUrl(
            QtCore.QUrl.fromLocalFile(str(log_dir.resolve()))
        )
        if not opened:
            QMessageBox.warning(self, "打开日志目录", f"无法打开：\n{log_dir}")

    def _audioProgress(self, message, level=logging.INFO):
        self.appendLog(f"[音频] {message}", end="", level=level)
        app = QtWidgets.QApplication.instance()
        if app is not None:
            app.processEvents(QtCore.QEventLoop.ExcludeUserInputEvents)


    def tidyTaskResult(self):
        return self.task_delivery_plugin.organize_results()

    def onTaskResultLog(self, text):
        return self.task_delivery_plugin.controller.on_task_result_log(text)

    def onTaskResultDetectionChoiceRequested(self, updated_files):
        return self.task_delivery_plugin.controller.on_detection_choice_requested(
            updated_files
        )

    def onTaskResultCompleted(self, result):
        return self.task_delivery_plugin.controller.on_task_result_completed(result)

    def onTaskResultFailed(self, message):
        return self.task_delivery_plugin.controller.on_task_result_failed(message)

    def onTaskResultFinished(self):
        return self.task_delivery_plugin.controller.on_task_result_finished()
    def assignVideo(self):
        plugin = self.__dict__.get('video_sorter_plugin')
        # Lightweight legacy callers can still exercise the original controller.
        return VideoSorterPlugin.assignVideo(plugin or self, worker_factory=VideoAssignmentThread)

    def onAssignVideoCompleted(self, *args, **kwargs):
        return VideoSorterPlugin.onAssignVideoCompleted(self.__dict__.get('video_sorter_plugin', self), *args, **kwargs)

    def onAssignVideoFailed(self, *args, **kwargs):
        return VideoSorterPlugin.onAssignVideoFailed(self.__dict__.get('video_sorter_plugin', self), *args, **kwargs)

    def onAssignVideoFinished(self, *args, **kwargs):
        return VideoSorterPlugin.onAssignVideoFinished(self.__dict__.get('video_sorter_plugin', self), *args, **kwargs)

    def chromeRunner(self):
        """Compatibility entry point; Chrome lifecycle belongs to its plugin."""
        return self.chrome_plugin.open_launcher()

    def launchNextChromeProfile(self):
        """Compatibility entry point for the retained main-window button."""
        return self.chrome_plugin.launch_next_profile()

    def registerGlobalHotkey(
        self,
        manager,
        shortcut,
        label,
        setting_attr,
        show_error=True,
    ):
        try:
            shortcut = normalize_hotkey_sequence(shortcut)
        except ValueError as error:
            self.appendLog(f'[{label}] 全局快捷键无效：{error}', end='')
            if show_error:
                QMessageBox.warning(self, '全局快捷键无效', f'{label}：{error}')
            return False

        if manager.register(shortcut):
            setattr(self, setting_attr, shortcut)
            self.appendLog(
                f'[{label}] 全局快捷键已启用：{shortcut}',
                end='',
            )
            return True

        message = (
            f'{shortcut} 无法注册，可能已被其他程序占用。'
            f' {manager.last_error}'
        )
        self.appendLog(f'[{label}] 全局快捷键未启用：{message}', end='')
        if show_error:
            QMessageBox.warning(
                self,
                '全局快捷键注册失败',
                message,
            )
        return False

    def activateForGlobalAction(self):
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()

    def triggerTaskResultFromHotkey(self):
        if hasattr(self, "task_delivery_plugin"):
            return self.task_delivery_plugin.controller.trigger_global_hotkey()
        self.activateForGlobalAction()
        self.tidyTaskResult()

    def triggerLoadTaskFromHotkey(self):
        self.activateForGlobalAction()
        self.loadTask()

    def updateActionShortcutTooltips(self):
        if hasattr(self, "task_delivery_plugin"):
            self.task_delivery_plugin.controller.update_shortcut_tooltip()
        else:
            self.tidy_task_result_btn.setToolTip(
                f'整理并上传当前任务结果。系统全局快捷键：'
                f'{self.task_result_global_hotkey}'
            )
        self.load_btn.setToolTip(
            f'按当前任务路径和目标日期加载任务。系统全局快捷键：'
            f'{self.load_task_global_hotkey}'
        )

    def registerTaskResultGlobalHotkey(self, shortcut, show_error=True):
        if hasattr(self, "task_delivery_plugin"):
            return self.task_delivery_plugin.controller.register_hotkey(
                shortcut,
                show_error=show_error,
            )
        return self.registerGlobalHotkey(
            self.task_result_hotkey_manager,
            shortcut,
            '整理任务结果',
            'task_result_global_hotkey',
            show_error=show_error,
        )

    def registerLoadTaskGlobalHotkey(self, shortcut, show_error=True):
        return self.registerGlobalHotkey(
            self.load_task_hotkey_manager,
            shortcut,
            '加载当前任务',
            'load_task_global_hotkey',
            show_error=show_error,
        )

    def applyExternalConfig(self, previous, current):
        """Apply a small safe subset, never restart workers/models on file changes."""
        changed = {key for key in set(previous) | set(current)
                   if previous.get(key) != current.get(key)}
        if not changed:
            return set()
        if changed & {'task_table_schema', 'task_table_file_name'}:
            loader = getattr(self, 'task_loader', None)
            if loader is not None:
                loader.cancel('任务表格配置已改变，请重新加载。')
        if OFFLINE_CONFIG_KEY in changed:
            self.updateOfflineModeIndicator(current)
        applied, retry = set(), set()
        if BACKGROUND_TASKS_CONFIG_KEY in changed:
            self.plugin_host.apply_background_task_settings(current)
            applied.add(BACKGROUND_TASKS_CONFIG_KEY)
        gemini_fields = {KEYS_CONFIG_KEY, STATUSES_CONFIG_KEY}
        if changed & gemini_fields:
            self.gemini_keys.apply_config(current)
            applied.update(changed & gemini_fields)
        if 'cooking_assistant' in changed and self.plugin_host.is_enabled("waste_reminder"):
            self.cooking_assistant_plugin.apply_settings(current)
            applied.add('cooking_assistant')
        if UI_THEME_CONFIG_KEY in changed:
            apply_ui_theme(QtWidgets.QApplication.instance(), current.get(UI_THEME_CONFIG_KEY))
            applied.add(UI_THEME_CONFIG_KEY)
        audio_keys = {'audio_settings', 'task_audio_subtitle', 'audio_use_task_name',
                      'subtitle_include_line_breaks', 'subtitle_max_words_per_block', 'subtitle_block_gap_ms'}
        if changed & audio_keys and self.plugin_host.is_enabled("task_audio_subtitle"):
            if self.task_audio_subtitle_plugin.is_running():
                retry.update(changed & audio_keys)
            else:
                self.task_audio_subtitle_plugin.apply_settings(current)
                self.audio_settings = self._load_audio_settings()
                applied.update(changed & audio_keys)
        if 'waste_reminder' in changed and self.plugin_host.is_enabled("waste_reminder"):
            if self.waste_reminder_plugin.is_updating():
                retry.add('waste_reminder')
            else:
                self.waste_reminder_plugin.apply_settings(current)
                applied.add('waste_reminder')
        if 'config_hot_reload' in changed:
            applied.add('config_hot_reload')
        # These are already read directly from disk when a new operation starts.
        from model.TransferConcurrency import FILE_TRANSFER_CONFIG_KEY, LEGACY_UPLOAD_WORKERS_KEY
        dynamic = {FILE_TRANSFER_CONFIG_KEY, LEGACY_UPLOAD_WORKERS_KEY, 'daily_quantity_sheet_url', 'daily_quantity_auto_write', 'task_submission_sheet_url', 'elevenlabs_api_keys', 'elevenlabs_alignment_key_id', 'elevenlabs_key_preferences',
                   'elevenlabs_api_key_statuses', 'task_table_schema', KEEP_ARCHIVE_FOLDERS_KEY}
        applied.update(changed & dynamic)
        deferred = changed - applied - retry
        parts = []
        if applied:
            parts.append('已安全更新：' + '、'.join(sorted(applied)))
        if retry:
            parts.append('任务完成后自动应用：' + '、'.join(sorted(retry)))
        if deferred:
            parts.append('其他配置已保留在文件中，请重启后生效：' + '、'.join(sorted(deferred)))
        note = '；'.join(parts)
        if note != getattr(self, '_config_reload_last_note', None):
            self._config_reload_last_note = note
            self.appendLog('[配置热更新] ' + note)
            self.showDesktopNotification('检测到配置文件更新', note)
        return retry

    def openSettings(self, focus_daily_quantity=False, focus_offline=False, *, focus_ai_provider=None):
        """打开设置对话框"""
        previous_config = self.load_config()
        loaded_whisper_model = globalValue.loaded_whisper_model_name()
        settings = MainSettingDialog.get_settings(
            self, plugin_host=self.plugin_host,
            focus_daily_quantity=focus_daily_quantity,
            **({'focus_offline': True} if focus_offline else {}),
            **({'focus_ai_provider': focus_ai_provider} if focus_ai_provider is not None else {}),
        )
        if settings:
            if isinstance(getattr(self, 'config_reload', None), ConfigHotReload):
                QtCore.QTimer.singleShot(0, self.config_reload.note_written)
            current_config = self.load_config()
            self.gemini_keys.apply_config(current_config)
            changed_fields = {k for k in set(previous_config) | set(current_config)
                              if previous_config.get(k) != current_config.get(k)}
            from model.TransferConcurrency import FILE_TRANSFER_CONFIG_KEY, LEGACY_UPLOAD_WORKERS_KEY
            transfer_keys = {FILE_TRANSFER_CONFIG_KEY, LEGACY_UPLOAD_WORKERS_KEY}
            if changed_fields & transfer_keys:
                self.appendLog('[文件传输] 全局上传／下载线程数已保存，下次新任务生效；不会打断当前传输。')
                if changed_fields <= transfer_keys:
                    return
            if BACKGROUND_TASKS_CONFIG_KEY in changed_fields:
                limits=self.plugin_host.apply_background_task_settings(current_config)
                self.appendLog(f'[后台任务] 并发设置已生效：总{limits["max_parallel"]}、'
                    f'媒体{limits["kind_limits"]["media"]}、联网{limits["kind_limits"]["network"]}；保留资源和模型锁。')
                if changed_fields <= ({BACKGROUND_TASKS_CONFIG_KEY} | transfer_keys):
                    return
            if OFFLINE_CONFIG_KEY in changed_fields:
                self.updateOfflineModeIndicator(current_config)
                self.appendLog('[离线模式] 启动模式已保存，请重启程序后生效；当前模式不变。')
                if changed_fields == {OFFLINE_CONFIG_KEY}:
                    return
            if changed_fields and changed_fields <= {KEYS_CONFIG_KEY, STATUSES_CONFIG_KEY}:
                self.appendLog('[AI 密钥] Gemini 配置已更新，无需重启插件或模型。')
                return
            if changed_fields == {AI_PROVIDER_KEYS_CONFIG_KEY}:
                self.appendLog('[AI 服务密钥] 已保存，下次请求生效；已有批次仍按原 Key 收取。')
                return
            if changed_fields and changed_fields <= {
                'elevenlabs_api_keys', 'elevenlabs_api_key', 'elevenlabs_key_preferences', API_KEY_STATUSES_CONFIG_KEY,
            }:
                # Audio workers read keys from config for each new generation.
                # Adding a key must not restart unrelated monitors/models.
                self.appendLog('[AI 密钥] ElevenLabs Key 已保存，从下一次生成生效；后台服务未重启。')
                return
            if changed_fields and changed_fields <= {'cooking_assistant'}:
                if self.plugin_host.is_enabled("waste_reminder"):
                    self.cooking_assistant_plugin.apply_settings(current_config)
                self.appendLog('[做饭小助手] 设置已更新；新模型从下一次生成开始使用。')
                return
            previous_other = dict(previous_config)
            current_other = dict(current_config)
            previous_url = previous_other.pop("daily_quantity_sheet_url", "")
            current_url = current_other.pop("daily_quantity_sheet_url", "")
            previous_write=previous_other.pop('daily_quantity_auto_write',False)
            current_write=current_other.pop('daily_quantity_auto_write',False)
            mode_key_added=('daily_quantity_auto_write' in previous_config)!=('daily_quantity_auto_write' in current_config)
            if ((previous_url,previous_write)!=(current_url,current_write) or mode_key_added) and previous_other == current_other:
                # Updating the statistics target needs no hotkey, guard or
                # plugin restart. Reapplying every setting here can tear down
                # active Qt workers while this modal dialog is closing.
                return
            if previous_config.get(UI_THEME_CONFIG_KEY) != settings.get(UI_THEME_CONFIG_KEY):
                # Avoid unnecessary restyling during QDialog.exec() teardown.
                # Apply a genuine theme change on the next event-loop turn.
                QtCore.QTimer.singleShot(
                    0,
                    lambda theme=settings.get(UI_THEME_CONFIG_KEY): apply_ui_theme(
                        QtWidgets.QApplication.instance(), theme,
                    ),
                )
            self.audio_settings = self._load_audio_settings()
            previous_flow_guard_settings = dict(self.flow_guard_settings)
            self.flow_guard_settings = normalize_flow_guard_settings(
                settings.get(FLOW_GUARD_CONFIG_KEY)
            )
            flow_guard_restarted = True
            if self.flow_guard_settings != previous_flow_guard_settings:
                self._set_flow_guard_action_checked(
                    self.flow_guard_settings["enabled"]
                )
                flow_guard_restarted = self.restartFlowParameterGuard()
            if not flow_guard_restarted:
                self.flow_guard_settings = previous_flow_guard_settings
                self._set_flow_guard_action_checked(
                    previous_flow_guard_settings["enabled"]
                )
            load_shortcut = settings.get(
                LOAD_TASK_HOTKEY_CONFIG_KEY, self.load_task_global_hotkey,
            )
            load_hotkey_ok = (
                self.registerLoadTaskGlobalHotkey(load_shortcut, show_error=False)
                if hotkey_setting_changed(load_shortcut, self.load_task_global_hotkey)
                else True
            )
            registration_results = (load_hotkey_ok,)
            # The dialog returns only editable fields. Passing that partial
            # mapping can erase runtime defaults and needlessly restart monitors.
            plugin_registration_results = self.plugin_host.apply_settings(current_config)
            registration_results += tuple(
                result for _plugin_id, result in plugin_registration_results
            )
            self.updateActionShortcutTooltips()
            if (
                all(registration_results)
                and flow_guard_restarted
            ):
                def hotkey_label(label, shortcut, manager):
                    active = manager is None or bool(getattr(manager, 'is_registered', True))
                    return f"{label}：{shortcut}" + ("（未启用，快捷键被占用）" if not active else "")

                selected_whisper_model = str(
                    (settings.get("smart_video_editor") or {}).get(
                        "whisper_model_size"
                    ) or "base"
                )
                restart_note = (
                    f"\n智能剪辑模型已选择 {selected_whisper_model}；"
                    f"请重启程序后生效（当前仍为 {loaded_whisper_model}）。"
                    if loaded_whisper_model
                    and selected_whisper_model != loaded_whisper_model
                    else ""
                )
                message = (
                    '设置已保存。 '
                    + hotkey_label('启动下一个浏览器', self.chrome_plugin.global_hotkey,
                                   self.chrome_plugin.hotkey_manager) + '；'
                    + hotkey_label('整理任务结果', self.task_delivery_plugin.global_hotkey,
                                   self.task_delivery_plugin.controller.hotkey_manager) + '；'
                    + hotkey_label('加载当前任务', self.load_task_global_hotkey,
                                   self.load_task_hotkey_manager) + '；'
                    + hotkey_label('库存与素材管理器', self.inventory_plugin.global_hotkey,
                                   self.inventory_plugin.hotkey_manager) + '；'
                    'Flow 参数守卫：{}（{}）{}'.format(
                        '已启用' if self.flow_guard_settings['enabled'] else '已关闭',
                        format_flow_guard_targets(self.flow_guard_settings),
                        restart_note,
                    )
                )
                self.appendLog('[设置] ' + message)
            else:
                # 设置窗口先写入配置；注册失败时用仍然生效的旧值覆盖回来。
                self.saveCurrentConfig()
                failed = [plugin_id for plugin_id, ok in plugin_registration_results if not ok]
                if not load_hotkey_ok:
                    failed.insert(0, '加载当前任务快捷键')
                if not flow_guard_restarted:
                    failed.append('Flow 参数守卫')
                message = '部分设置未能生效：' + '、'.join(failed or ['请查看程序日志'])
                self.appendLog('[设置] ' + message, level=logging.ERROR)
                self.showDesktopNotification('设置未完全生效', message, critical=True)

    def updateBackgroundTasksTab(self, _task_id=None):
        active = len(self.background_tasks.active_progress())
        index = self.tabWidget.indexOf(self.background_tasks_page)
        title = f'后台任务（{active}）' if active else '后台任务'
        if index >= 0 and self.tabWidget.tabText(index) != title:
            self.tabWidget.setTabText(index, title)

    def onBackgroundTasksIdle(self):
        if self._background_exit_pending:
            self._background_exit_pending = False
            # Keep the exit gate closed until delayed analysis callbacks finish.
            # Otherwise they can open a new review dialog just before closing.
            QtCore.QTimer.singleShot(0, self.close)

    def requestCompletionShutdown(self):
        if not self.close():
            return False
        # Plugins accepted normal close and finished stopping. A leftover
        # harmless top-level help window must not keep app.exec() alive.
        QtWidgets.QApplication.instance().quit()
        return True

    def closeEvent(self, event):
        if self.background_tasks.is_busy():
            event.ignore()
            if self._background_exit_pending:
                return
            box = QMessageBox(self)
            box.setWindowTitle('后台任务仍在运行')
            box.setText('关闭插件窗口不会停止任务。退出整个软件前，请选择如何处理后台任务。')
            wait_button = box.addButton('完成后退出', QMessageBox.ButtonRole.AcceptRole)
            cancel_button = box.addButton('安全取消后退出', QMessageBox.ButtonRole.DestructiveRole)
            box.addButton('继续使用', QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() in (wait_button, cancel_button):
                self._background_exit_pending = True
                self.background_tasks.stop_accepting()
                if box.clickedButton() == cancel_button:
                    self.background_tasks.cancel_all()
                if not self.background_tasks.is_busy():
                    self.onBackgroundTasksIdle()
            return
        if not self.background_tasks.is_accepting():
            # If another foreground service blocks this close, normal use must
            # still be possible. Deferred background callbacks ran before here.
            self.background_tasks.resume_accepting()
        plugins_can_close, plugin_message = self.plugin_host.can_close_all()
        if not plugins_can_close:
            event.ignore()
            QMessageBox.warning(
                self,
                '插件仍在处理任务',
                plugin_message,
            )
            return
        if hasattr(self, 'node_workspace') and not self.node_workspace.can_close():
            event.ignore()
            return
        oral_thread = self.oral_duration_check_thread
        if thread_is_active(oral_thread):
            event.ignore()
            QMessageBox.warning(
                self,
                '口播长度检测仍在进行',
                '正在读取并更新任务提交表格，请等待完成后再关闭程序。',
            )
            return
        audit_thread = self.task_submission_audit_thread
        if thread_is_active(audit_thread):
            event.ignore()
            QMessageBox.warning(
                self,
                '任务提交表自查仍在进行',
                '正在读取任务提交表格，请等待完成后再关闭程序。',
            )
            return
        reference_thread = self.task_reference_download_thread
        if thread_is_active(reference_thread):
            self._pending_task_reference_project = None
            reference_thread.requestInterruption()
            event.ignore()
            QMessageBox.warning(
                self,
                '参考文件仍在下载',
                '已请求停止后台下载。当前文件处理结束后即可关闭程序。',
            )
            return
        if thread_is_active(self.task_result_thread):
            event.ignore()
            QMessageBox.warning(
                self,
                '整理任务结果仍在运行',
                '正在整理、检测或上传文件。为避免中断上传，请等待完成后再关闭程序。',
            )
            return
        assign_thread = self.assign_video_thread
        if thread_is_active(assign_thread):
            assign_thread.requestInterruption()
            if not assign_thread.wait(2000):
                event.ignore()
                QMessageBox.warning(
                    self,
                    '视频分拣仍在运行',
                    '已请求停止视频分拣，正在等待当前文件处理完成，请稍候再关闭程序。',
                )
                return
        if not self.stopGoogleSheetMonitor():
            event.ignore()
            QMessageBox.warning(
                self,
                '表格监视器仍在停止',
                '后台网络请求尚未结束，请稍后再关闭程序。',
            )
            return
        if not self.stopFlowParameterGuard():
            self.startGoogleSheetMonitor()
            event.ignore()
            QMessageBox.warning(
                self,
                'Flow 参数守卫仍在停止',
                '后台浏览器检查尚未结束，请稍后再关闭程序。',
            )
            return
        if not self.stopReviewStatusMonitor():
            self.startGoogleSheetMonitor()
            self.startFlowParameterGuard()
            event.ignore()
            QMessageBox.warning(
                self,
                '审核提醒仍在停止',
                '后台表格请求尚未结束，请稍后再关闭程序。',
            )
            return
        if not self.saveCurrentConfig():
            self.startGoogleSheetMonitor()
            self.startFlowParameterGuard()
            self.startReviewStatusMonitor()
            event.ignore()
            return

        if self.plugin_host.stop_all() is False:
            # A timed-out native worker still owns resources. Do not destroy
            # the main window; restore services already stopped during this try.
            event.ignore()
            self.background_tasks.resume_accepting()
            self.plugin_host.start_all()
            self.startGoogleSheetMonitor()
            self.startFlowParameterGuard()
            self.startReviewStatusMonitor()
            QMessageBox.warning(
                self, '程序仍在安全停止',
                '有插件或后台任务尚未安全停止。已保留窗口和线程，请稍后再退出；详情见程序日志。',
            )
            return
        if self.load_task_hotkey_manager is not None:
            self.load_task_hotkey_manager.close()
        self.gemini_save_timer.stop()
        if hasattr(self, 'config_reload'):
            self.config_reload.timer.stop()
        if self.notification_tray_icon is not None:
            self.notification_tray_icon.hide()
        if hasattr(self, 'node_workspace'):
            self.node_workspace.hide()
        if getattr(self, 'task_loader', None) is not None:
            self.task_loader.shutdown()
              
        super().closeEvent(event)

    def openGeminiKeyManager(self):
        dialog = GeminiKeysDialog(parent=self, config=self.gemini_keys.snapshot())
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return False
        if not self.saveCurrentConfig(gemini_config=dialog.get_config()):
            return False
        self.appendLog(f'[AI 密钥] Gemini 配置已保存，共 {len(self.gemini_keys.snapshot()[KEYS_CONFIG_KEY])} 个 Key。')
        return True

    @QtCore.pyqtSlot()
    def scheduleGeminiKeySave(self):
        # Worker feedback is queued to this main-thread slot.
        if not self.gemini_save_timer.isActive():
            self.gemini_save_timer.start()

    @QtCore.pyqtSlot()
    def flushGeminiKeyStatus(self):
        if not self.gemini_keys.dirty:
            return
        if QtWidgets.QApplication.activeModalWidget() is not None:
            self.gemini_save_timer.start()
            return
        if not self.saveCurrentConfig(show_errors=False) or self.gemini_keys.dirty:
            self.gemini_save_timer.start(15000)

    def saveCurrentConfig(self, show_errors=True, gemini_config=None,
                          config_updates=None, expected_config=None):
        with config_file_lock(self.config_name):
            return self._save_current_config_locked(show_errors, gemini_config, config_updates, expected_config)

    def _save_current_config_locked(self, show_errors=True, gemini_config=None,
                                    config_updates=None, expected_config=None):
        temp_path = f'{self.config_name}.main.tmp'
        try:
            gemini_revision = self.gemini_keys.revision
            config = self.dump()
            if gemini_config is not None:
                config[KEYS_CONFIG_KEY] = gemini_config[KEYS_CONFIG_KEY]
                config[STATUSES_CONFIG_KEY] = merge_statuses(config.get(STATUSES_CONFIG_KEY),
                                                            gemini_config.get(STATUSES_CONFIG_KEY))
            local_statuses = config.get(STATUSES_CONFIG_KEY, {})
            if hasattr(self, 'config_reload'):
                config, conflicts = self.config_reload.merge_for_save(config)
                config[STATUSES_CONFIG_KEY] = merge_statuses(config.get(STATUSES_CONFIG_KEY), local_statuses)
                conflicts = [field for field in conflicts if not field.startswith(STATUSES_CONFIG_KEY + '.')
                             and field != STATUSES_CONFIG_KEY]
                if conflicts:
                    self.appendLog('[配置] 同时修改的字段：' + '、'.join(conflicts), level=logging.WARNING)
                    if show_errors:
                        QMessageBox.warning(self, '配置存在并发修改',
                            '外部程序和当前窗口同时修改了同一设置，未覆盖任何配置。\n'
                            '请重新读取配置后再修改：' + '、'.join(conflicts))
                    return False
            if gemini_config is None and os.path.exists(self.config_name):
                with data_io.open(self.config_name, 'r', encoding='utf-8-sig') as disk_file:
                    disk_config = json.load(disk_file)
                if preserve_unedited_keys(config, disk_config):
                    self.appendLog('[AI 密钥] 已阻止自动保存清空 Gemini Key，保留磁盘中的配置。', level=logging.WARNING)
            if config_updates is not None:
                if not isinstance(config_updates, dict) or not isinstance(expected_config, dict):
                    raise ValueError('补全配置需要原始配置快照，请重新打开填写窗口。')
                # The filling dialog may have stayed open while an external
                # editor changed a field. Do not silently replace that edit.
                latest = self.load_config()
                for field, value in config_updates.items():
                    if latest.get(field) not in (expected_config.get(field), value):
                        raise ValueError('填写期间配置已被其他操作修改，请重新打开填写窗口。')
                config.update(config_updates)
            config[KEYS_CONFIG_KEY] = normalize_keys(config.get(KEYS_CONFIG_KEY, []))
            configured_ids = {key_id(key) for key in config[KEYS_CONFIG_KEY]}
            config[STATUSES_CONFIG_KEY] = {k: v for k, v in config.get(STATUSES_CONFIG_KEY, {}).items()
                                           if k in configured_ids}
            config = merge_latest_api_statuses(self.config_name, config)
            from model.PrivateDataPaths import private_config
            stored_config = private_config(config,portable=True)
            with data_io.open(temp_path, 'w', encoding='utf-8') as config_file:
                config_file.write(json.dumps(stored_config, indent=4, ensure_ascii=False))
            if hasattr(self, 'config_reload'):
                self.config_reload.check_before_commit()
            data_io.replace(temp_path, self.config_name)
            self.gemini_keys.apply_config(config)
            self.gemini_keys.mark_saved(gemini_revision)
            if hasattr(self, 'config_reload'):
                self.config_reload.note_written()
            return True
        except (OSError, ValueError, TypeError) as error:
            try:
                if os.path.exists(temp_path):
                    data_io.remove(temp_path)
            except OSError:
                pass
            self.appendLog(f'[配置] 保存失败：{type(error).__name__}: {error}', level=logging.ERROR)
            if show_errors:
                QMessageBox.critical(self, '配置保存失败', str(error))
            return False

    def dump(self):
        from model.AppDataStorage import application_storage
        storage = application_storage()
        if storage.protected: storage.check()
        # 先读取现有配置
        if os.path.exists(self.config_name):
            with data_io.open(self.config_name, "r", encoding="utf-8") as rf:
                existing_config = json.load(rf)
        else:
            existing_config = {}
        
        # 更新任务路径，保留其他配置（如API key）
        existing_config["task_path"] = self.task_path_edit.text()
        self.workspace_layout.update_config(existing_config)
        if self.plugin_host.is_enabled("task_audio_subtitle"):
            existing_config["audio_use_task_name"] = self.audio_use_task_name_checkbox.isChecked()
            existing_config["subtitle_include_line_breaks"] = self.subtitle_line_break_checkbox.isChecked()
            existing_config["subtitle_max_words_per_block"] = self.subtitle_max_words_spinbox.value()
            existing_config["subtitle_block_gap_ms"] = self.subtitle_gap_ms_spinbox.value()
        existing_config[LOAD_TASK_HOTKEY_CONFIG_KEY] = self.load_task_global_hotkey
        existing_config[FLOW_GUARD_CONFIG_KEY] = normalize_flow_guard_settings(
            self.flow_guard_settings
        )
        self.plugin_host.update_runtime_config(existing_config)
        self.gemini_keys.update_config(existing_config)
        
        from model.PrivateDataPaths import private_config
        return private_config(existing_config)

    def load(self,dic):
        signature = json.dumps({key: dic.get(key) for key in ('task_table_schema', 'task_table_file_name')},
                               sort_keys=True, ensure_ascii=False)
        previous = getattr(self, '_task_table_settings_signature', signature)
        self._task_table_settings_signature = signature
        if previous != signature and getattr(self, 'task_loader', None) is not None:
            self.task_loader.cancel('任务表格配置已改变，请重新加载。')
        self.workspace_layout.load(dic)
        task_path =dic.get("task_path")
        if task_path is not None:
            self.task_path_edit.setText(task_path)
        self.audio_use_task_name_checkbox.setChecked(
            bool(dic.get("audio_use_task_name", False))
        )
        self.subtitle_line_break_checkbox.setChecked(
            bool(dic.get("subtitle_include_line_breaks", False))
        )
        try:
            max_words_per_block = int(dic.get("subtitle_max_words_per_block", 0))
        except (TypeError, ValueError):
            max_words_per_block = 0
        try:
            block_gap_ms = int(dic.get("subtitle_block_gap_ms", -1))
        except (TypeError, ValueError):
            block_gap_ms = -1
        self.subtitle_max_words_spinbox.setValue(max_words_per_block)
        self.subtitle_gap_ms_spinbox.setValue(block_gap_ms)
        self.flow_guard_settings = normalize_flow_guard_settings(
            dic.get(FLOW_GUARD_CONFIG_KEY)
        )
        try:
            self.load_task_global_hotkey = normalize_hotkey_sequence(
                dic.get(
                    LOAD_TASK_HOTKEY_CONFIG_KEY,
                    DEFAULT_LOAD_TASK_HOTKEY,
                )
            )
        except ValueError:
            self.load_task_global_hotkey = DEFAULT_LOAD_TASK_HOTKEY
    
    def load_config(self):
        from model.AppDataStorage import application_storage
        storage = application_storage()
        if storage.protected: storage.check()
        """加载配置文件"""
        if os.path.exists(self.config_name):
            with data_io.open(self.config_name, "r", encoding="utf-8") as rf:
                from model.PrivateDataPaths import private_config
                return private_config(json.load(rf))
        return {}

    def _load_audio_settings(self):
        settings = self.load_config().get("audio_settings", {})
        if not isinstance(settings, dict):
            print("config.json 中的 audio_settings 必须是对象，已忽略。")
            return {}
        return {
            str(name): dict(value)
            for name, value in settings.items()
            if str(name).strip() and isinstance(value, dict)
        }
    
    def get_elevenlabs_api_keys(self, progress_callback=None):
        """按持久化状态筛选 Key，并轮换可用 Key。"""
        def emit(message):
            if progress_callback is None:
                print(message)
            else:
                progress_callback(message)

        config = self.load_config()
        api_keys = config.get('elevenlabs_api_keys')
        if api_keys is None:
            # 兼容升级前的单 Key 配置。
            api_keys = config.get('elevenlabs_api_key', '')

        api_keys = normalize_api_keys(api_keys)
        if not api_keys:
            return []

        from model.ElevenLabsKeyPolicy import select_tts_candidates, PREFERENCES
        selected_keys, next_index, selection = select_tts_candidates(
            api_keys,
            config.get(API_KEY_STATUSES_CONFIG_KEY, {}),
            self._elevenlabs_api_key_index,
            preferences=config.get(PREFERENCES),
        )
        self._elevenlabs_api_key_index = next_index

        if selected_keys:
            return selected_keys

        mode = selection.get('mode')
        if mode == 'paid_reserved':
            emit('只有付费备用 Key，普通任务不会自动使用；请添加普通 Key，或明确取消某个 Key 的备用标记。')
        if mode == 'waiting_exhausted':
            emit(
                f"所有 ElevenLabs API Key 的额度都已用完。"
                f"距离刷新最近的 Key 将在 "
                f"{format_unix_time(selection.get('next_retry_unix'))} 后测试。"
            )
        elif mode == 'waiting_cooldown':
            emit(
                f"所有 ElevenLabs API Key 都在冷却中，最早将在 "
                f"{format_unix_time(selection.get('next_retry_unix'))} 后重试。"
            )
        elif mode == 'no_usable_keys':
            emit("所有 ElevenLabs API Key 均已标记为无效，请在程序设置中处理。")
        elif mode == 'no_permission':
            emit('当前 Key 清单没有可用的语音生成权限，请在 ElevenLabs 开启 Text to Speech 后重新检测／重置状态。')
        return []

    def genAllTaskVtt(self):
        plugin = getattr(self, "task_audio_subtitle_plugin", None)
        if plugin is not None:
            return plugin.generate_all_subtitles()

    def genSrt(self, result_file: pathlib.Path, task: TaskData):
        # 生成ASS字幕（支持卡拉OK逐字高亮）
        subtitle_file = (str(result_file).replace('.mp3', '.srt')
                         .replace('.wav', '.srt')
                         .replace('.m4a', '.srt'))

        if not pathlib.Path(subtitle_file).exists():
            try:
                block_gap_ms = self.subtitle_gap_ms_spinbox.value()
                if block_gap_ms < 0:
                    block_gap_ms = None
                from model.ElevenLabsTimings import load_timings
                words = load_timings(result_file, task.task_audio_text)
                options = dict(include_line_breaks=self.subtitle_line_break_checkbox.isChecked(),
                    max_words_per_block=self.subtitle_max_words_spinbox.value(), block_gap_ms=block_gap_ms)
                if words is not None:
                    from model.SubtitleHelper import generate_srt_from_word_timings
                    generate_srt_from_word_timings(words, subtitle_file, **options)
                else:
                    generate_srt_whisper_only(str(result_file), task.task_audio_text, subtitle_file,
                        model=globalValue.get_whisper_model(), **options)
                self.appendLog(f"[字幕] 卡拉OK字幕已生成：{subtitle_file}", end="")
            except Exception as e:
                self.app_logger.exception("生成字幕失败：%s", subtitle_file)
                self.appendLog(
                    f"[字幕错误] {type(e).__name__}: {e}（完整错误已写入本地日志）",
                    end="",
                    level=logging.ERROR,
                )

    def _createTaskAudioFile(self, task, result_file, progress_callback=None):
        voice_id = str(getattr(task, "task_audio_voice_id", "") or "").strip()
        if voice_id:
            created = CreateAudioLatest(
                getattr(task, "task_audio_text", ""), str(result_file), voice_id=voice_id,
                api_keys=self.get_elevenlabs_api_keys(progress_callback),
                api_key_status_config=self.config_name, progress_callback=progress_callback,
            )
            return created is not False and result_file.exists()
        settings = self.audio_settings.get(task.task_audio_type)
        if settings is None:
            return False

        model = settings.get("model")
        if model == "edge":
            speed = float(settings.get("speed", 1.0))
            rate_percent = round((speed - 1.0) * 100)
            CreateTTSAudio(
                task.task_audio_text,
                settings["sex"],
                str(result_file),
                rate="{:+d}%".format(rate_percent),
                pitch=settings.get("pitch", "+0Hz"),
                progress_callback=progress_callback,
            )
            return result_file.exists()

        if model == "elevenlabs":
            voices = settings.get("voices") or []
            voice_ids = settings.get("voice_ids") or []
            speed = float(settings.get("speed", 1.0))
            if voices:
                voice = random.choice(voices)
                voice_id = voice.get("id")
                speed = float(voice.get("speed", speed))
            elif voice_ids:
                voice_id = random.choice(voice_ids)
            else:
                raise ValueError("ElevenLabs 语音配置中没有可用的 voice id")

            created = CreateAudio(
                task.task_audio_text,
                str(result_file),
                voice_id=voice_id,
                speed=speed,
                api_keys=self.get_elevenlabs_api_keys(progress_callback),
                api_key_status_config=self.config_name,
                progress_callback=progress_callback,
            )
            return created is not False and result_file.exists()

        if model == "elevenlabs3":
            voice_ids = settings.get("voice_ids") or []
            if not voice_ids:
                raise ValueError("ElevenLabs v3 语音配置中没有可用的 voice id")
            created = CreateAudio3(
                task.task_audio_text,
                str(result_file),
                voice_id=random.choice(voice_ids),
                stability=float(settings.get("stability", 0.35)),
                api_keys=self.get_elevenlabs_api_keys(progress_callback),
                api_key_status_config=self.config_name,
                progress_callback=progress_callback,
            )
            return created is not False and result_file.exists()

        raise ValueError(f"不支持的音频模型：{model or '空'}")

    def _generateTaskAudio(self, use_task_name=False):
        root_dir = self.getTodayDir()
        if root_dir is None:
            return

        task_count = len(self.task_list)
        self._audioProgress(
            f"开始处理 {task_count} 个任务；输出目录：{root_dir}"
        )

        generated = 0
        existing = 0
        skipped_incomplete = 0
        skipped_audio_type = 0
        failed = 0

        for task_index, task in enumerate(self.task_list, 1):
            task_type = str(task.task_type or "").strip()
            task_id = str(task.task_id or "").strip()
            if not task_type or not task_id:
                skipped_incomplete += 1
                continue

            audio_type = str(task.task_audio_type or "").strip()
            if (not str(getattr(task, "task_audio_voice_id", "") or "").strip()
                    and (not audio_type or audio_type not in self.audio_settings)):
                skipped_audio_type += 1
                continue

            try:
                result_dir = root_dir.joinpath(task_type, task_id)
                data_directory(result_dir).ensure(parents=True, exist_ok=True)
                if use_task_name:
                    result_name = str(task.task_name or "task_audio").strip() or "task_audio"
                else:
                    result_name = "task_audio"
                result_file = result_dir / f"{result_name}.mp3"

                if result_file.exists():
                    existing += 1
                elif self._createTaskAudioFile(
                    task,
                    result_file,
                    progress_callback=self._audioProgress,
                ):
                    generated += 1
                    self._audioProgress(f"任务 {task_id} 生成完成")
                else:
                    failed += 1
                    self._audioProgress(
                        f"任务 {task_id} 生成失败，请查看上方信息和本地错误日志。",
                        level=logging.ERROR,
                    )
                    continue

                if not use_task_name:
                    self.genSrt(result_file, task)
            except Exception as error:
                failed += 1
                self.app_logger.exception("生成音频失败：任务 %s", task_id)
                self._audioProgress(
                    f"任务 {task_id} 失败：{type(error).__name__}: {error}"
                    "（完整 traceback 已写入本地日志）",
                    level=logging.ERROR,
                )

        summary = (
            f"音频处理完成：新生成 {generated}，已有 {existing}，失败 {failed}"
        )
        if skipped_incomplete:
            summary += f"，跳过路径信息不完整的记录 {skipped_incomplete}"
        if skipped_audio_type:
            summary += f"，跳过未配置语音类型的记录 {skipped_audio_type}"
        self._audioProgress(summary)

    def genTaskAudio(self):
        plugin = getattr(self, "task_audio_subtitle_plugin", None)
        if plugin is None:
            return self._generateTaskAudio(
                use_task_name=self.audio_use_task_name_checkbox.isChecked()
            )
        use_task_name = self.audio_use_task_name_checkbox.isChecked()
        return plugin.generate_all_audio(
            use_task_name=use_task_name,
            with_subtitles=not use_task_name,
        )

    def print(self,text,end='\n'):
        self.appendLog(text, end)

    def printEmit(self,text,end='\n'):
        self.printSignal.emit(text,end)
