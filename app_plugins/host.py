import logging
import hashlib
import sys
from pathlib import Path
from collections import OrderedDict

from qt_compat import QtCore, QtGui, QtWidgets

from app_plugins.api import (
    MAIN_MENU,
    TASK_CONTEXT_MENU,
    TOOLS_MENU,
    PluginCommand,
    PluginMainWidget,
    PluginManifest,
    PluginSettingsPage,
    PluginTabPage,
)
from app_plugins.events import PluginEventBus
from app_plugins.menu_usage import PluginMenuUsage, arrange_menu


PLUGIN_MAIN_WIDGET_ORDER_CONFIG_KEY = "plugin_main_widget_order"
PLUGIN_MAIN_WIDGET_MIME = "application/x-lzx-plugin-main-widget"
PLUGIN_ENABLED_CONFIG_KEY = "plugin_enabled"


def _menu_heat_icon(rank):
    colors = ("#eb6538", "#d69b24", "#218e78", "#517cd7")
    pixmap = QtGui.QPixmap(16, 16)
    pixmap.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(pixmap)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    painter.setPen(QtGui.QPen(QtGui.QColor(colors[rank - 1]).darker(135), 1))
    painter.setBrush(QtGui.QColor(colors[rank - 1]))
    painter.drawEllipse(QtCore.QRectF(3.5, 3.5, 9, 9))
    painter.end()
    return QtGui.QIcon(pixmap)


def developer_reload_available():
    return not getattr(sys, "frozen", False)


def plugin_owned_property(plugin_attribute, field):
    """Compatibility alias for old host callers, not a second runtime state."""
    pending = '_plugin_compat_' + field
    def get(owner):
        plugin = getattr(owner, plugin_attribute, None)
        return getattr(plugin, field) if plugin is not None else owner.__dict__.get(pending)
    def set_value(owner, value):
        plugin = getattr(owner, plugin_attribute, None)
        if plugin is not None: setattr(plugin, field, value)
        else: owner.__dict__[pending] = value
    return property(get, set_value)


def plugin_enabled_states(config):
    """Only explicit booleans change startup policy; old configs stay compatible."""
    raw = config.get(PLUGIN_ENABLED_CONFIG_KEY, {})
    if not isinstance(raw, dict):
        return {}
    states = {key: value for key, value in raw.items()
              if isinstance(key, str) and isinstance(value, bool)}
    # Search is now one plugin. If both old plugins were explicitly disabled,
    # do not silently reactivate them after upgrading. An explicit new choice wins.
    legacy = ('smart_image_search', 'smart_music_search')
    if 'smart_search' not in states and any(key in states for key in legacy):
        states['smart_search'] = any(states.get(key, True) for key in legacy)
    return states

def _card_color_indices(full_ids):
    """Generate separated hues for any registered cards, independent of drag order."""
    assigned = {}
    used = []
    for full_id in sorted(set(full_ids)):
        seed = int.from_bytes(
            hashlib.blake2s(full_id.encode("utf-8"), digest_size=2).digest(), "big"
        ) % 360
        if not used:
            hue = seed
        else:
            def distance(first, second):
                gap = abs(first - second)
                return min(gap, 360 - gap)

            hue = max(
                range(360),
                key=lambda candidate: (
                    min(distance(candidate, existing) for existing in used),
                    -distance(candidate, seed),
                    -candidate,
                ),
            )
        assigned[full_id] = hue
        used.append(hue)
    return assigned


class _PluginWidgetDragHandle(QtWidgets.QToolButton):
    def __init__(self, card):
        super().__init__(card)
        self.card = card
        self._press_position = None
        self.setText("⠿")
        self.setAutoRaise(True)
        self.setFixedWidth(24)
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        self.setToolTip("按住并拖动，可调整插件卡片顺序")

    def mousePressEvent(self, event):
        if event.button() == QtCore.Qt.MouseButton.LeftButton:
            self._press_position = event.position().toPoint()
            self.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self._press_position = None
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event):
        if (
            self._press_position is None
            or not event.buttons() & QtCore.Qt.MouseButton.LeftButton
        ):
            super().mouseMoveEvent(event)
            return
        distance = (
            event.position().toPoint() - self._press_position
        ).manhattanLength()
        if distance < QtWidgets.QApplication.startDragDistance():
            super().mouseMoveEvent(event)
            return
        mime = QtCore.QMimeData()
        mime.setData(
            PLUGIN_MAIN_WIDGET_MIME,
            QtCore.QByteArray(self.card.full_id.encode("utf-8")),
        )
        drag = QtGui.QDrag(self)
        drag.setMimeData(mime)
        pixmap = self.card.grab()
        if not pixmap.isNull():
            drag.setPixmap(pixmap)
        drag.exec(QtCore.Qt.DropAction.MoveAction)
        self._press_position = None
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)


class PluginMainWidgetFrame(QtWidgets.QFrame):
    """Host-owned draggable frame around one plugin-owned widget."""

    reorderRequested = QtCore.pyqtSignal(str, str, bool)

    def __init__(self, full_id, title, content, parent=None, color_index=0):
        super().__init__(parent)
        self.full_id = str(full_id)
        self.content = content
        self.color_index = int(color_index) % 360
        self.setObjectName("plugin_card_" + self.full_id.replace(".", "_"))
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setFrameShadow(QtWidgets.QFrame.Shadow.Plain)
        self.setAcceptDrops(True)
        self.setLineWidth(1)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(7, 5, 7, 7)
        layout.setSpacing(4)
        header = QtWidgets.QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        self.drag_handle = _PluginWidgetDragHandle(self)
        self.title_label = QtWidgets.QLabel(str(title or full_id), self)
        self.title_label.setStyleSheet("font-weight:600;")
        header.addWidget(self.drag_handle)
        header.addWidget(self.title_label)
        header.addStretch(1)
        layout.addLayout(header)
        layout.addWidget(content)

    def card_colors(self):
        window = QtWidgets.QApplication.palette().color(QtGui.QPalette.ColorRole.Window)
        if window.lightness() < 128:
            return (QtGui.QColor.fromHsv(self.color_index, 65, 74),
                    QtGui.QColor.fromHsv(self.color_index, 100, 185))
        return (QtGui.QColor.fromHsv(self.color_index, 42, 246),
                QtGui.QColor.fromHsv(self.color_index, 110, 170))

    def paintEvent(self, event):
        super().paintEvent(event)
        background, outline = self.card_colors()
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setPen(QtGui.QPen(outline, max(1, self.lineWidth())))
        painter.setBrush(background)
        painter.drawRoundedRect(
            QtCore.QRectF(self.rect()).adjusted(1, 1, -1, -1), 7, 7
        )

    def changeEvent(self, event):
        if event.type() == QtCore.QEvent.Type.PaletteChange:
            self.update()
        super().changeEvent(event)

    @staticmethod
    def _point(event):
        position = getattr(event, "position", None)
        if callable(position):
            return position().toPoint()
        return event.pos()

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(PLUGIN_MAIN_WIDGET_MIME):
            self.setLineWidth(2)
            event.setDropAction(QtCore.Qt.DropAction.MoveAction)
            event.accept()
            return
        event.ignore()

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(PLUGIN_MAIN_WIDGET_MIME):
            event.setDropAction(QtCore.Qt.DropAction.MoveAction)
            event.accept()
            return
        event.ignore()

    def dragLeaveEvent(self, event):
        self.setLineWidth(1)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.setLineWidth(1)
        try:
            source_id = bytes(
                event.mimeData().data(PLUGIN_MAIN_WIDGET_MIME)
            ).decode("utf-8")
        except (UnicodeError, ValueError):
            event.ignore()
            return
        if not source_id or source_id == self.full_id:
            event.ignore()
            return
        after = self._point(event).y() >= self.height() / 2
        self.reorderRequested.emit(source_id, self.full_id, after)
        event.setDropAction(QtCore.Qt.DropAction.MoveAction)
        event.accept()


class PluginContext:
    """Stable services offered by the main application to one plugin."""

    def __init__(self, host, plugin_id):
        self._host = host
        self.plugin_id = plugin_id

    @property
    def parent_widget(self):
        return self._host.main_window

    def register_command(self, command):
        self._host.register_command(self.plugin_id, command)

    def register_settings_page(self, page):
        self._host.register_settings_page(self.plugin_id, page)

    def register_main_widget(self, widget):
        self._host.register_main_widget(self.plugin_id, widget)

    def register_tab_page(self, page):
        self._host.register_tab_page(self.plugin_id, page)

    def register_google_authorization(self, definition):
        """Declare an OAuth purpose; no login, token reads or network during register."""
        return self._host.google_authorizations.register(self.plugin_id, definition)

    def _google_account_manager(self):
        """Freeze only this plugin's registered purpose/account for a job payload."""
        app = QtWidgets.QApplication.instance()
        if app is None or QtCore.QThread.currentThread() != app.thread():
            raise RuntimeError('Google 账号快照只能在 GUI 主线程准备。')
        if not self._host.is_enabled(self.plugin_id): raise ValueError('插件已禁用。')
        from model.GoogleAccounts import GoogleAccountManager
        return GoogleAccountManager(self._host.data_storage, registry=self._host.google_authorizations)

    def google_account_choices(self, purpose_id, *, include_unready=False):
        from model.GoogleAccounts import google_account_choices
        return google_account_choices(self.plugin_id, purpose_id, manager=self._google_account_manager(),
                                      include_unready=include_unready)

    def google_account_defaults(self, purpose_id):
        manager = self._google_account_manager()
        key = self.plugin_id + '.' + purpose_id
        entry = manager.registry.resolve(key)
        if entry is None or entry.key != key or not entry.definition.default_roles:
            return {}
        return manager.snapshot()['inline_defaults'].get(key, {}).get('roles', {})

    def prepare_google_account(self, purpose_id, *, account_id=None):
        from model.GoogleAccounts import prepare_google_account
        return prepare_google_account(self.plugin_id, purpose_id, manager=self._google_account_manager(),
                                      account_id=account_id)

    def register_node(self, definition):
        """Register a pure plan builder, not a widget or live worker resource."""
        self._host.node_registry.register(self.plugin_id, definition)

    def register_function(self, function, *, lex=None):
        """Register a trusted @node_function in this plugin's namespace."""
        self._host.node_registry.register_function(self.plugin_id, function, lex=lex)

    def register_workflow_type(self, definition):
        """Declare plugin-specific entry/output nodes and preview input factory."""
        self._host.node_registry.register_workflow_type(self.plugin_id, definition)

    @property
    def workflow_library(self):
        from model.node_workflow.library import WorkflowLibrary
        return WorkflowLibrary()

    def available_nodes(self):
        return self._host.available_nodes()

    def workflow_runtime_context(self, plugin_id):
        return self._host.workflow_runtime_context(plugin_id)

    def open_workflow_editor(self, *, workflow_id='', workflow_type=''):
        """Main-thread named-workflow editor service; no plugin UI internals."""
        self._host.background_tasks._assert_main_thread()
        controller = getattr(self._host.main_window, 'node_workspace', None)
        if controller is None:
            raise RuntimeError('主程序节点工作流面板尚未就绪。')
        return controller.open_workflow(workflow_id, workflow_type)

    @property
    def background_tasks(self):
        return self._host.background_tasks

    def submit_background_task(self, *, title, runner, payload=None, **options):
        """Submit only from the GUI thread, with submission-time input snapshots."""
        if not self._host.is_enabled(self.plugin_id):
            raise RuntimeError("插件已禁用，请在插件管理中启用并重启程序。")
        return self.background_tasks.submit(
            owner=self.plugin_id, title=title, runner=runner, payload=payload, **options
        )

    def load_config(self):
        return self._host.main_window.load_config()

    def request_ai_provider_config(self, provider=None):
        """Read a snapshot of the shared AI credential configuration for a worker."""
        from model.AIProviderKeys import provider_config_snapshot
        return provider_config_snapshot(self.load_config(), provider)

    @property
    def storage(self):
        """Relative-name data namespace; host creates files and connections."""
        return self._host.data_storage.for_plugin(self.plugin_id)

    @property
    def resources(self):
        """Managed volume-external namespace for public, replaceable resources only."""
        return self._host.resource_storage.for_plugin(self.plugin_id)

    def save_config(self):
        return self._host.main_window.saveCurrentConfig()

    def patch_config(self, updates, *, expected):
        """Save confirmed fields without reloading models or plugin services."""
        app = QtWidgets.QApplication.instance()
        if app is None or QtCore.QThread.currentThread() != app.thread():
            raise RuntimeError("配置补全只能在 GUI 主线程保存")
        return self._host.main_window.saveCurrentConfig(
            config_updates=dict(updates), expected_config=dict(expected),
        )

    @property
    def gemini_keys(self):
        """Shared, thread-safe key broker. Workers may request and report results."""
        return self._host.main_window.gemini_keys

    def open_gemini_key_manager(self):
        return self._host.main_window.openGeminiKeyManager()

    def open_ai_service_keys(self, provider, *, parent=None):
        """Focus the host key page without opening a second editor inside settings."""
        widget = parent
        while widget is not None:
            focus = getattr(widget, "focus_ai_service_keys", None)
            if callable(focus):
                focus(provider)
                return
            widget = widget.parentWidget()
        return self._host.main_window.openSettings(focus_ai_provider=provider)

    def open_google_account_manager(self, *, purpose_id=None):
        """Host-owned core account UI; plugins never own or copy Google tokens."""
        from PYUI.google_accounts_pyui import open_google_accounts
        return open_google_accounts(self.parent_widget, self.background_tasks, registry=self._host.google_authorizations,
                                    authorization_id=self.plugin_id+'.'+purpose_id if purpose_id else None)

    def open_google_authorization(self, purpose_id, *, parent, account_id=None):
        """Open just the shared OAuth wizard for a declared purpose."""
        from PYUI.google_accounts_pyui import open_google_authorization
        return open_google_authorization(parent, self.background_tasks, manager=self._google_account_manager(),
                                         authorization_id=self.plugin_id+'.'+purpose_id, account_id=account_id)

    def open_google_account_selection(self, purpose_id, *, parent):
        """Reuse the plugin's account picker for one purpose, without starting OAuth."""
        from PYUI.google_plugin_accounts_pyui import GooglePluginAccountsPage

        manager = self._google_account_manager()
        key = self.plugin_id + '.' + purpose_id
        entry = manager.registry.resolve(key)
        if entry is None or entry.key != key or entry.owner != self.plugin_id or entry.definition.select_in_plugin:
            raise ValueError('该用途没有可用的 Google 账号分配。')
        dialog = QtWidgets.QDialog(parent)
        dialog.setWindowTitle(entry.definition.title)
        dialog.resize(615, 200)
        layout = QtWidgets.QVBoxLayout(dialog)
        layout.addWidget(GooglePluginAccountsPage(
            dialog, manager=manager, tasks=self.background_tasks, entries=(entry,)))
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close, dialog)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    @property
    def ai_client(self):
        """Shared plain service; workers pass immutable config snapshots."""
        return self._host.ai_client

    @property
    def ai_workflows(self):
        """Headless host AI capability; no widgets/keys in workflow payloads."""
        return self._host.ai_workflows

    def prepare_ai_workflow(self, provider):
        return self._host.prepare_ai_workflow(provider)

    def prepare_elevenlabs(self):
        """Only an opaque credential session may enter plugin job snapshots."""
        return self._host.prepare_elevenlabs()

    def register_manifest(self, manifest):
        return self._host.register_manifest(self.plugin_id, manifest)

    def publish_event(self, topic, payload=None):
        return self._host.publish_event(self.plugin_id, topic, payload)

    def subscribe_event(self, pattern, handler):
        return self._host.subscribe_event(self.plugin_id, pattern, handler)

    def unsubscribe_event(self, subscription_id):
        return self._host.event_bus.unsubscribe(subscription_id)

    def log(self, message, level=logging.INFO):
        self._host.main_window.appendLog(
            f"[插件/{self.plugin_id}] {message}",
            end="",
            level=level,
        )

    def notify(self, title, message, critical=False):
        self._host.main_window.showDesktopNotification(
            title,
            message,
            critical=critical,
        )

    def selected_task_rows(self):
        return self._host.main_window.selectedTaskRows()

    def task_targets(self, rows, require_loaded=True):
        return self._host.main_window.taskTargetsForRows(
            rows,
            require_loaded=require_loaded,
        )

    def current_task_targets(self):
        """Read all tasks from the loaded project, without changing selection."""
        window = self._host.main_window
        if getattr(window, "loaded_project_dir", None) is None:
            return []
        return self.task_targets(range(len(window.task_list)))

    def set_task_badges(self, mapping):
        """GUI-only memory snapshot; never mutate task text, values or language colors."""
        self._host.publish_task_badges(self.plugin_id, mapping)

    def set_task_badge_filter(self, unread_only):
        self._host.set_task_badge_filter(self.plugin_id, unread_only)

    def task_badge_keys(self, rows):
        controller = self._host.task_badge_controller()
        return controller.keys(rows) if controller is not None else []

    def current_project_directory(self, *, require_loaded=True):
        """GUI-side project snapshot; workers receive an ordinary path instead."""
        root = getattr(self._host.main_window, 'loaded_project_dir', None)
        if root is None and not require_loaded:
            field = getattr(self._host.main_window, 'task_path_edit', None)
            date = getattr(self._host.main_window, 'dateEdit', None)
            # Snapshot controls only; do not scan a disk or display a dialog
            # merely because a plugin window is being opened.
            if field is not None and date is not None and field.text().strip():
                root = Path(field.text().strip()) / date.date().toString('MMdd')
        return root

    def current_task_table_path(self):
        """Use the loaded project, never a date selector changed but not loaded."""
        window = self._host.main_window
        root = getattr(window,"loaded_project_dir",None)
        if not root:
            return None
        config = window.load_config()
        name = str(config.get("task_table_file_name") or "tasks.ods").strip()
        if name in {"", ".", ".."} or Path(name).name != name:
            raise ValueError("任务表格文件名无效，请检查主程序设置。")
        return Path(root).resolve()/name

    def task_language(self, task):
        """Return the host's normalized language for one task."""
        return self._host.main_window.detectTaskLanguage(task)

    def subtitle_generation_settings(self):
        """Expose the live subtitle controls without leaking widget details."""
        window = self._host.main_window
        return {
            "srt_include_line_breaks": (
                window.subtitle_line_break_checkbox.isChecked()
            ),
            "srt_max_words_per_block": window.subtitle_max_words_spinbox.value(),
            "srt_block_gap_ms": window.subtitle_gap_ms_spinbox.value(),
        }

    def set_subtitle_generation_settings(self, settings):
        """Update the host's global subtitle controls from a plugin editor."""
        window = self._host.main_window
        values = settings if isinstance(settings, dict) else {}
        mappings = (
            (
                window.subtitle_line_break_checkbox,
                "setChecked",
                bool(values.get("srt_include_line_breaks", False)),
            ),
            (
                window.subtitle_max_words_spinbox,
                "setValue",
                int(values.get("srt_max_words_per_block", 0) or 0),
            ),
            (
                window.subtitle_gap_ms_spinbox,
                "setValue",
                int(values.get("srt_block_gap_ms", -1)),
            ),
        )
        for widget, method, value in mappings:
            getattr(widget, method)(value)

    def whisper_model(self, model_name=None):
        """Return the application's shared, lazily initialized Whisper model."""
        from globalValue import globalValue

        return globalValue.get_whisper_model(model_name)

    def loaded_whisper_model_name(self):
        from globalValue import globalValue

        return globalValue.loaded_whisper_model_name()

    def update_command(
        self,
        command_id,
        title=None,
        tooltip=None,
        enabled=None,
        checked=None,
    ):
        self._host.update_command(
            self.plugin_id,
            command_id,
            title=title,
            tooltip=tooltip,
            enabled=enabled,
            checked=checked,
        )


class PluginHost:
    """Registers built-in plugins and connects them to the host UI."""

    api_version = 2

    def __init__(self, main_window):
        self.main_window = main_window
        self._plugins = OrderedDict()
        self._contexts = {}
        self._manifests = OrderedDict()
        self.event_bus = PluginEventBus(
            logger=lambda msg: main_window.appendLog(msg, end="", level=logging.ERROR)
            if hasattr(main_window, "appendLog") else None
        )
        self._commands = OrderedDict()
        self._settings_pages = OrderedDict()
        self._settings_controllers = []
        self._main_widgets = OrderedDict()
        self._tab_pages = OrderedDict()
        self._tab_controllers = OrderedDict()
        self._main_widget_controllers = OrderedDict()
        self._main_widget_frames = OrderedDict()
        self._main_widget_order = []
        self._main_widget_layout = None
        self._main_actions = {}
        self._main_menu_layout = []
        self._main_menu_needs_ranking = False
        self._main_menu_day = None
        self._heat_icons = {}
        self._tool_actions = {}
        self._tools_separator = None
        self.menu = None
        self.tools_menu = None
        self._background_tasks = None
        self._ai_client = None
        self._ai_workflows = None
        self._elevenlabs = None
        from model.AppDataStorage import application_storage
        from model.ExternalResources import application_resources
        self.data_storage = application_storage()
        self._menu_usage = PluginMenuUsage(self.data_storage.for_plugin("plugin_menu").file("usage.json"))
        self._menu_usage_timer = QtCore.QTimer(main_window)
        self._menu_usage_timer.setSingleShot(True)
        self._menu_usage_timer.setInterval(750)
        self._menu_usage_timer.timeout.connect(self._flush_menu_usage)
        self._menu_usage_save_warned = False
        self.resource_storage = application_resources()
        from model.GoogleAuthorizationRegistry import GoogleAuthorizationRegistry
        self.google_authorizations = GoogleAuthorizationRegistry(
            lambda owner: owner == 'core' or self.is_enabled(owner))
        self.data_storage.google_authorizations = self.google_authorizations
        # Keep the running policy immutable. Config edits take effect next launch,
        # never tear down QThreads, media players or modal reminders mid-flight.
        self._enabled_states = plugin_enabled_states(main_window.load_config())
        self._started = set()
        self._start_errors = {}
        self._manager_dialog = None
        self._task_badge_controller = None
        from model.node_workflow.graph import NodeRegistry, register_core
        self.node_registry = NodeRegistry()
        register_core(self.node_registry)

    def available_nodes(self):
        return self.node_registry.subset(lambda owner: owner == "core" or self.is_enabled(owner))

    def notify_project_changed(self, project, *, validated=False):
        """GUI notification for enabled plugins; no core knowledge of consumers."""
        if self._task_badge_controller is not None: self._task_badge_controller.bind_project(project)
        for plugin_id, plugin in self._plugins.items():
            if not self.is_enabled(plugin_id): continue
            callback = getattr(plugin, 'on_project_changed', None)
            if callback is None: continue
            try: callback(project, validated=validated)
            except Exception as error: self._report_error(plugin_id, '切换项目', error)

    def task_badge_controller(self):
        app = QtWidgets.QApplication.instance()
        if app is None or QtCore.QThread.currentThread() != app.thread(): raise RuntimeError('任务标记只能在GUI主线程发布。')
        if self._task_badge_controller is None and isinstance(getattr(self.main_window, 'task_table_widget', None), QtWidgets.QTableWidget):
            from PYUI.task_badges import TaskBadgeController
            self._task_badge_controller = TaskBadgeController(self.main_window, self.is_enabled)
        return self._task_badge_controller

    def publish_task_badges(self, owner, mapping):
        if not self.is_enabled(owner): raise ValueError('插件已禁用，不能发布任务标记。')
        controller = self.task_badge_controller()
        if controller is not None: controller.publish(owner, mapping)

    def refresh_task_badges(self):
        if self._task_badge_controller is not None:
            self._task_badge_controller.bind_project(getattr(self.main_window, 'loaded_project_dir', None))

    def set_task_badge_filter(self, owner, unread_only):
        if type(unread_only) is not bool: raise ValueError('任务标记筛选必须是布尔值。')
        if not self.is_enabled(owner): raise ValueError('插件已禁用。')
        controller = self.task_badge_controller()
        if controller is not None: controller.set_filter(owner, unread_only)

    def workflow_runtime_context(self, plugin_id):
        """GUI-side provider snapshot; never persisted in the workflow graph."""
        self.background_tasks._assert_main_thread()
        plugin = self.plugin(plugin_id)
        provider = getattr(plugin,'workflow_runtime_context',None)
        if not self.is_enabled(plugin_id) or not callable(provider):
            raise ValueError('插件未提供本次节点运行数据：'+str(plugin_id))
        from model.node_workflow.tasks import _plain
        return _plain(provider())

    def is_enabled(self, plugin_id):
        return self._enabled_states.get(plugin_id, True)

    @property
    def ai_client(self):
        if self._ai_client is None:
            from model.AIProviderClient import AIProviderClient
            self._ai_client = AIProviderClient(getattr(self.main_window, "gemini_keys", None))
        return self._ai_client

    @property
    def ai_workflows(self):
        if self._ai_workflows is None:
            from model.AIWorkflowService import AIWorkflowService
            self._ai_workflows = AIWorkflowService(self.ai_client,
                self.data_storage.for_plugin('ai_model_client').directory('workflow_cache'))
        return self._ai_workflows

    def prepare_ai_workflow(self, provider):
        app = QtWidgets.QApplication.instance()
        if app is None or QtCore.QThread.currentThread() != app.thread():
            raise RuntimeError('AI 连接快照只能在 GUI 主线程准备。')
        return self.ai_workflows.bind(provider, self.main_window.load_config())

    def prepare_elevenlabs(self):
        app = QtWidgets.QApplication.instance()
        if app is None or QtCore.QThread.currentThread() != app.thread():
            raise RuntimeError('ELE 会话只能由主线程准备。')
        if self._elevenlabs is None:
            from model.ElevenLabsService import ElevenLabsService
            self._elevenlabs = ElevenLabsService()
        from app_paths import DATA_ROOT
        path = getattr(self.main_window, 'config_name', None) or DATA_ROOT / 'config.json'
        return self._elevenlabs.bind(self.main_window.load_config(), str(path))

    def plugin_entries(self):
        return [dict(plugin_id=plugin_id,
                     name=str(getattr(plugin, "display_name", "") or next(
                         (command.title for owner, command in self._commands.values()
                          if owner == plugin_id and MAIN_MENU in command.locations), plugin_id)),
                     version=str(getattr(plugin, "version", "") or "—"),
                     enabled=self.is_enabled(plugin_id),
                     error=self._start_errors.get(plugin_id, ""))
                for plugin_id, plugin in self._plugins.items()]

    def developer_reload_reason(self, plugin_id):
        if not developer_reload_available():
            return "正式 EXE 不支持源码重载。"
        from app_plugins.dev_reload import unsupported_reason
        return unsupported_reason(self, plugin_id)

    def reload_plugin_for_development(self, plugin_id):
        if not developer_reload_available():
            raise RuntimeError("正式 EXE 不支持源码重载。")
        from app_plugins.dev_reload import reload_plugin
        return reload_plugin(self, plugin_id)

    def save_plugin_states(self, updates, *, expected):
        app = QtWidgets.QApplication.instance()
        if app is None or QtCore.QThread.currentThread() != app.thread():
            raise RuntimeError("插件启停设置只能在主界面保存。")
        if any(key not in self._plugins or not isinstance(value, bool)
               for key, value in updates.items()):
            raise ValueError("插件启停设置无效，请重新打开插件管理。")
        raw = expected.get(PLUGIN_ENABLED_CONFIG_KEY, {})
        states = dict(raw) if isinstance(raw, dict) else {}
        states.update(updates)
        return self.main_window.saveCurrentConfig(
            config_updates={PLUGIN_ENABLED_CONFIG_KEY: states},
            expected_config=expected,
        )

    def open_manager(self):
        from PYUI.plugin_manager_pyui import PluginManagerDialog

        if self._manager_dialog is None:
            self._manager_dialog = PluginManagerDialog(self, self.main_window)
        self._manager_dialog.reload()
        self._manager_dialog.showNormal()
        self._manager_dialog.raise_()
        self._manager_dialog.activateWindow()
        return self._manager_dialog

    @property
    def background_tasks(self):
        if self._background_tasks is None:
            from model.BackgroundTasks import BackgroundTaskManager
            from model.BackgroundTaskSettings import CONFIG_KEY,manager_options
            try:options=manager_options(self.main_window.load_config().get(CONFIG_KEY))
            except ValueError as error:
                options=manager_options()
                self.main_window.appendLog('[后台任务] 并发设置无效，暂用安全默认值；请在程序设置中修正：'+str(error))

            self._background_tasks = BackgroundTaskManager(
                self.main_window,
                history_path=getattr(self.main_window, "background_task_history_path", None),
                logger=lambda message, level: self.main_window.appendLog(message, end="", level=level),
                **options,
            )
        return self._background_tasks

    def apply_background_task_settings(self,config):
        from model.BackgroundTaskSettings import CONFIG_KEY,normalize_settings
        settings=normalize_settings(config.get(CONFIG_KEY))
        if self._background_tasks is not None:
            self._background_tasks.apply_limits(settings)
        return settings

    def install(self, plugin):
        plugin_id = str(getattr(plugin, "plugin_id", "") or "").strip()
        if not plugin_id:
            raise ValueError("插件缺少 plugin_id。")
        if plugin_id == 'core': raise ValueError('core 是主程序保留的插件 ID。')
        if plugin_id in self._plugins:
            raise ValueError(f"插件 ID 重复：{plugin_id}")
        required_api = int(getattr(plugin, "required_api_version", 1))
        if required_api > self.api_version:
            raise RuntimeError(
                f"插件 {plugin_id} 需要接口版本 {required_api}，"
                f"当前仅支持 {self.api_version}。"
            )
        context = PluginContext(self, plugin_id)
        existing_commands = set(self._commands)
        existing_pages = set(self._settings_pages)
        existing_widgets = set(self._main_widgets)
        existing_tabs = set(self._tab_pages)
        existing_nodes = set(self.node_registry.definitions)
        existing_workflow_types = set(self.node_registry.workflow_types)
        self._plugins[plugin_id] = plugin
        self._contexts[plugin_id] = context
        try:
            declared_manifest = getattr(plugin, "manifest", None)
            if isinstance(declared_manifest, PluginManifest):
                self.register_manifest(plugin_id, declared_manifest)
            plugin.register(context)
        except Exception:
            self.event_bus.unsubscribe_owner(plugin_id)
            self._manifests.pop(plugin_id, None)
            self.google_authorizations.unregister_owner(plugin_id)
            if self._task_badge_controller is not None: self._task_badge_controller.clear(plugin_id)
            self._plugins.pop(plugin_id, None)
            self._contexts.pop(plugin_id, None)
            for command_id in set(self._commands) - existing_commands:
                self._commands.pop(command_id, None)
            for page_id in set(self._settings_pages) - existing_pages:
                self._settings_pages.pop(page_id, None)
            for widget_id in set(self._main_widgets) - existing_widgets:
                self._main_widgets.pop(widget_id, None)
            for page_id in set(self._tab_pages) - existing_tabs:
                self._tab_pages.pop(page_id, None)
            for kind in set(self.node_registry.definitions) - existing_nodes:
                self.node_registry.definitions.pop(kind, None)
                self.node_registry.owners.pop(kind, None)
            for kind in set(self.node_registry.workflow_types) - existing_workflow_types:
                self.node_registry.workflow_types.pop(kind, None)
                self.node_registry.workflow_type_owners.pop(kind, None)
            raise
        if self.menu is not None:
            self._rebuild_main_menu()
        if self.tools_menu is not None:
            self._rebuild_tools_menu()
        return plugin

    def plugin(self, plugin_id):
        return self._plugins.get(plugin_id)

    def register_manifest(self, plugin_id, manifest):
        if not isinstance(manifest, PluginManifest):
            raise TypeError("register_manifest 只接受 PluginManifest。")
        if manifest.plugin_id != plugin_id:
            raise ValueError(f"PluginManifest.plugin_id ({manifest.plugin_id}) 与插件 ID ({plugin_id}) 不一致。")
        if manifest.min_host_version > self.api_version:
            raise RuntimeError(
                f"插件 {plugin_id} 清单要求宿主接口版本 {manifest.min_host_version}，当前仅支持 {self.api_version}。"
            )
        self._manifests[plugin_id] = manifest
        return manifest

    def plugin_manifest(self, plugin_id):
        return self._manifests.get(plugin_id)

    def publish_event(self, source_plugin_id, topic, payload=None):
        if source_plugin_id != "core" and not self.is_enabled(source_plugin_id):
            raise RuntimeError("插件已禁用，不能发布事件。")
        return self.event_bus.publish(source_plugin_id, topic, payload)

    def subscribe_event(self, plugin_id, pattern, handler):
        if plugin_id != "core" and not self.is_enabled(plugin_id):
            raise RuntimeError("插件已禁用，不能订阅事件。")
        return self.event_bus.subscribe(plugin_id, pattern, handler)

    def register_command(self, plugin_id, command):
        if not isinstance(command, PluginCommand):
            raise TypeError("register_command 只接受 PluginCommand。")
        command_id = str(command.command_id or "").strip()
        if not command_id:
            raise ValueError("插件命令缺少 command_id。")
        full_id = f"{plugin_id}.{command_id}"
        if full_id in self._commands:
            raise ValueError(f"插件命令 ID 重复：{full_id}")
        invalid_locations = set(command.locations) - {
            MAIN_MENU,
            TOOLS_MENU,
            TASK_CONTEXT_MENU,
        }
        if invalid_locations:
            raise ValueError(f"插件命令位置无效：{sorted(invalid_locations)}")
        self._commands[full_id] = (plugin_id, command)

    def register_settings_page(self, plugin_id, page):
        if not isinstance(page, PluginSettingsPage):
            raise TypeError("register_settings_page 只接受 PluginSettingsPage。")
        page_id = str(page.page_id or "").strip()
        if not page_id:
            raise ValueError("插件设置页缺少 page_id。")
        full_id = f"{plugin_id}.{page_id}"
        if full_id in self._settings_pages:
            raise ValueError(f"插件设置页 ID 重复：{full_id}")
        self._settings_pages[full_id] = (plugin_id, page)

    def register_main_widget(self, plugin_id, widget):
        if not isinstance(widget, PluginMainWidget):
            raise TypeError("register_main_widget 只接受 PluginMainWidget。")
        widget_id = str(widget.widget_id or "").strip()
        if not widget_id:
            raise ValueError("插件主界面控件缺少 widget_id。")
        full_id = f"{plugin_id}.{widget_id}"
        if full_id in self._main_widgets:
            raise ValueError(f"插件主界面控件 ID 重复：{full_id}")
        self._main_widgets[full_id] = (plugin_id, widget)

    def register_tab_page(self, plugin_id, page):
        if not isinstance(page, PluginTabPage):
            raise TypeError("register_tab_page 只接受 PluginTabPage。")
        page_id = str(page.page_id or "").strip()
        if not page_id:
            raise ValueError("插件分页缺少 page_id。")
        full_id = f"{plugin_id}.{page_id}"
        if full_id in self._tab_pages:
            raise ValueError(f"插件分页 ID 重复：{full_id}")
        self._tab_pages[full_id] = (plugin_id, page)

    def attach_tab_area(self, tab_widget, placeholder=None):
        """Mount plugin pages; the first can reuse an existing placeholder tab."""
        pages = sorted(self._tab_pages.items(), key=lambda entry: (
            entry[1][1].order, entry[0],
        ))
        pages = [entry for entry in pages if self.is_enabled(entry[1][0])]
        if not pages and placeholder is not None:
            tab_widget.setTabText(tab_widget.indexOf(placeholder), "插件面板")
            tab_widget.setTabVisible(tab_widget.indexOf(placeholder), False)
        for index, (full_id, (_plugin_id, page)) in enumerate(pages):
            if full_id in self._tab_controllers:
                continue
            if index == 0 and placeholder is not None:
                container = placeholder
                tab_widget.setTabVisible(tab_widget.indexOf(container), True)
                layout = container.layout()
                if layout is None:
                    layout = QtWidgets.QVBoxLayout(container)
                while layout.count():
                    item = layout.takeAt(0)
                    if item.widget() is not None:
                        item.widget().hide()
                        item.widget().deleteLater()
                tab_widget.setTabText(tab_widget.indexOf(container), page.title)
            else:
                container = QtWidgets.QWidget(tab_widget)
                layout = QtWidgets.QVBoxLayout(container)
                tab_widget.addTab(container, page.title)
            widget = page.factory(container)
            if not isinstance(widget, QtWidgets.QWidget):
                raise TypeError(f"插件分页 {full_id} 的 factory 未返回 QWidget。")
            layout.addWidget(widget)
            self._tab_controllers[full_id] = widget
        return list(self._tab_controllers.items())

    def attach_main_menu(self, menu_bar):
        if self.menu is None:
            self.menu = menu_bar.addMenu("插件")
            self.menu.setObjectName("plugins_menu")
            self.menu.aboutToShow.connect(self._prepare_main_menu)
        self._rebuild_main_menu()
        return self.menu

    def attach_tools_menu(self, tools_menu):
        self.tools_menu = tools_menu
        self._rebuild_tools_menu()
        return self.tools_menu

    def attach_main_widget_area(self, container, layout=None, compatibility_ids=()):
        """Mount plugin widgets while keeping placement under host control."""
        if not isinstance(container, QtWidgets.QWidget):
            raise TypeError("插件主界面区域必须是 QWidget。")
        target_layout = layout or container.layout()
        if target_layout is None:
            target_layout = QtWidgets.QVBoxLayout(container)
            target_layout.setContentsMargins(0, 0, 0, 0)
        self._main_widget_layout = target_layout
        default_entries = sorted(
            self._main_widgets.items(),
            key=lambda item: (item[1][1].order, item[0]),
        )
        config = self.main_window.load_config()
        saved_order = config.get(PLUGIN_MAIN_WIDGET_ORDER_CONFIG_KEY, [])
        if not isinstance(saved_order, list):
            saved_order = []
        known_ids = {full_id for full_id, _entry in default_entries}
        if 'flow_assistant.quick_actions' in known_ids and 'chrome_launcher.quick_actions' not in known_ids:
            saved_order = list(dict.fromkeys('flow_assistant.quick_actions' if str(value) == 'chrome_launcher.quick_actions'
                else str(value) for value in saved_order))
        ordered_ids = [
            str(full_id) for full_id in saved_order
            if str(full_id) in known_ids
        ]
        ordered_ids.extend(
            full_id for full_id, _entry in default_entries
            if full_id not in ordered_ids
        )
        entries_by_id = dict(default_entries)
        entries = [(full_id, entries_by_id[full_id]) for full_id in ordered_ids]
        color_indices = _card_color_indices(ordered_ids)
        for full_id, (plugin_id, descriptor) in entries:
            if full_id in self._main_widget_controllers:
                continue
            enabled = self.is_enabled(plugin_id)
            if not enabled and full_id not in compatibility_ids:
                continue
            try:
                controller = descriptor.factory(container)
                widget = getattr(controller, "widget", controller)
                if not isinstance(widget, QtWidgets.QWidget):
                    raise TypeError(
                        "主界面控件工厂必须返回 QWidget 或含 widget 的控制器。"
                    )
                plugin = self._plugins.get(plugin_id)
                title = (
                    str(descriptor.title or "").strip()
                    or str(getattr(plugin, "display_name", "") or "").strip()
                    or plugin_id
                )
                frame = PluginMainWidgetFrame(
                    full_id, title, widget, container,
                    color_index=color_indices[full_id],
                )
                frame.reorderRequested.connect(self.move_main_widget)
                target_layout.addWidget(frame)
                self._main_widget_controllers[full_id] = controller
                self._main_widget_frames[full_id] = frame
                if not enabled:
                    # Legacy host aliases still need these controls for config
                    # serialization; they stay inert and occupy no visible space.
                    frame.setEnabled(False)
                    frame.hide()
            except Exception as error:
                self._report_error(plugin_id, descriptor.widget_id, error)
        # Disabled cards retain their saved position without mounting their UI.
        self._main_widget_order = list(ordered_ids)
        return list(self._main_widget_controllers.items())

    def main_widget_controller(self, plugin_id, widget_id):
        return self._main_widget_controllers.get(f"{plugin_id}.{widget_id}")

    def main_widget_frame(self, plugin_id, widget_id):
        return self._main_widget_frames.get(f"{plugin_id}.{widget_id}")

    def main_widget_order(self):
        return list(self._main_widget_order)

    def move_main_widget(self, source_id, target_id, after=False, persist=True):
        source_id = str(source_id or "")
        target_id = str(target_id or "")
        if (
            source_id == target_id
            or source_id not in self._main_widget_order
            or target_id not in self._main_widget_order
        ):
            return False
        order = [item for item in self._main_widget_order if item != source_id]
        target_index = order.index(target_id) + (1 if after else 0)
        order.insert(target_index, source_id)
        self._main_widget_order = order
        if self._main_widget_layout is not None:
            for full_id in order:
                frame = self._main_widget_frames.get(full_id)
                if frame is not None:
                    self._main_widget_layout.removeWidget(frame)
                    self._main_widget_layout.addWidget(frame)
        if persist:
            self.main_window.saveCurrentConfig()
        return True

    def _sorted_commands(self, location):
        entries = [
            (full_id, plugin_id, command)
            for full_id, (plugin_id, command) in self._commands.items()
            if location in command.locations and self.is_enabled(plugin_id)
        ]
        return sorted(entries, key=lambda item: (item[2].order, item[2].title, item[0]))

    def _rebuild_main_menu(self):
        if self.menu is None:
            return
        # Reuse the registered QActions so check state, updates and development
        # reload continue to address the same command regardless of position.
        for action in self.menu.actions():
            self.menu.removeAction(action)
        for obj in reversed(self._main_menu_layout):
            obj.deleteLater()
        self._main_menu_layout.clear()
        entries = self._sorted_commands(MAIN_MENU)
        valid = {full_id for full_id, _, _ in entries}
        for full_id in self._main_actions.keys() - valid:
            self._main_actions.pop(full_id).deleteLater()
        manager = self.menu.addAction("插件管理…")
        self._main_menu_layout.append(manager)
        manager.setObjectName("plugin_manager_action")
        manager.setToolTip("选择插件启用状态；保存后重启生效，保留原有配置和数据")
        manager.triggered.connect(lambda _checked=False: self.open_manager())
        self._main_menu_layout.append(self.menu.addSeparator())
        groups = {}
        for full_id, _, command in entries:
            submenu_title = str(command.submenu or "").strip()
            group = ("submenu", submenu_title) if submenu_title else ("command", full_id)
            groups.setdefault(group, []).append(full_id)
            action = self._main_actions.get(full_id)
            if action is None:
                action = QtGui.QAction(command.title, self.menu)
                action.setObjectName(full_id.replace(".", "_"))
                action.setToolTip(command.tooltip)
                action.setCheckable(bool(command.checkable))
                if command.checkable:
                    checked = command.checked() if callable(command.checked) else command.checked
                    action.setChecked(bool(checked))
                action.setIconVisibleInMenu(True)
                action.triggered.connect(
                    lambda checked=False, fid=full_id: self.invoke(fid, (), checked, menu_use=True)
                )
                self._main_actions[full_id] = action
            action.setIcon(QtGui.QIcon())
        if not groups:
            empty = self.menu.addAction("暂无可用插件")
            self._main_menu_layout.append(empty)
            empty.setEnabled(False)
        else:
            primary, secondary, hot = arrange_menu(groups, self._menu_usage)
            self._add_main_menu_groups(self.menu, groups, primary, hot)
            if secondary:
                self._main_menu_layout.append(self.menu.addSeparator())
                more = self.menu.addMenu("更多插件")
                more.setObjectName("plugin_more_commands")
                self._main_menu_layout.append(more)
                self._add_main_menu_groups(more, groups, secondary)
                all_plugins = self.menu.addMenu("全部插件")
                all_plugins.setObjectName("plugin_all_commands")
                self._main_menu_layout.append(all_plugins)
                self._add_main_menu_groups(all_plugins, groups, groups)
        self._main_menu_needs_ranking = False
        self._main_menu_day = self._menu_usage.day()

    def _add_main_menu_groups(self, target, groups, ordered, hot=None):
        for group in ordered:
            kind, name = group
            display = target
            if kind == "submenu":
                display = target.addMenu(name)
                display.setObjectName("plugin_main_submenu_" + "_".join(name.split()))
                self._main_menu_layout.append(display)
                marker = display.menuAction()
            else:
                marker = self._main_actions[name]
            if hot and group in hot:
                rank = hot[group]
                if rank not in self._heat_icons:
                    self._heat_icons[rank] = _menu_heat_icon(rank)
                marker.setIcon(self._heat_icons[rank])
            for full_id in groups[group]:
                display.addAction(self._main_actions[full_id])

    def _prepare_main_menu(self):
        if self._main_menu_needs_ranking or self._main_menu_day != self._menu_usage.day():
            self._rebuild_main_menu()

    def _record_menu_usage(self, full_id):
        if self._menu_usage.record(full_id):
            self._main_menu_needs_ranking = True
            self._menu_usage_timer.start()

    def _flush_menu_usage(self):
        try:
            self._menu_usage.flush()
        except (OSError, RuntimeError, ValueError):
            if not self._menu_usage_save_warned:
                self._menu_usage_save_warned = True
                self.main_window.appendLog("[插件菜单] 本次使用排行未能保存；插件仍可使用。", end="")

    def _rebuild_tools_menu(self):
        if self.tools_menu is None:
            return
        for action in self._tool_actions.values():
            self.tools_menu.removeAction(action)
            action.deleteLater()
        self._tool_actions.clear()
        if self._tools_separator is not None:
            self.tools_menu.removeAction(self._tools_separator)
            self._tools_separator.deleteLater()
            self._tools_separator = None

        entries = self._sorted_commands(TOOLS_MENU)
        if not entries:
            return
        if self.tools_menu.actions():
            self._tools_separator = self.tools_menu.addSeparator()
        for full_id, _plugin_id, command in entries:
            action = self.tools_menu.addAction(command.title)
            action.setObjectName(full_id.replace(".", "_"))
            action.setToolTip(command.tooltip)
            action.setCheckable(bool(command.checkable))
            if command.checkable:
                checked = command.checked() if callable(command.checked) else command.checked
                action.setChecked(bool(checked))
            action.triggered.connect(
                lambda checked=False, fid=full_id: self.invoke(fid, (), checked, menu_use=True)
            )
            self._tool_actions[full_id] = action

    def feature_search_actions(self):
        """Expose the live menu actions so search respects their enabled state."""
        self._menu_usage.load()
        today = self._menu_usage.day()
        seen = set()
        for location, menu_name, actions in (
            (MAIN_MENU, "插件", self._main_actions),
            (TOOLS_MENU, "工具", self._tool_actions),
        ):
            for full_id, plugin_id, command in self._sorted_commands(location):
                action = actions.get(full_id)
                if full_id in seen or action is None or not action.isVisible():
                    continue
                seen.add(full_id)
                plugin_name = getattr(self._plugins[plugin_id], "display_name", plugin_id)
                group = command.submenu or plugin_name
                yield full_id, action, f"{menu_name} › {group}", self._menu_usage.score(full_id, today)

    def populate_task_context_menu(self, menu, rows):
        actions = []
        context_rows = tuple(rows or ())
        submenus = {}
        plugin_names = {
            entry["plugin_id"]: entry["name"] for entry in self.plugin_entries()
        }
        for full_id, plugin_id, command in self._sorted_commands(TASK_CONTEXT_MENU):
            if command.visible is not None:
                try:
                    if not bool(command.visible(context_rows)):
                        continue
                except Exception as error:
                    self._report_error(plugin_id, command.title, error)
                    continue
            # The host groups legacy commands too; plugins need no API changes.
            # Never merge equally named submenus belonging to different plugins.
            submenu_title = (
                str(command.submenu or "").strip()
                or str(plugin_names.get(plugin_id) or "").strip()
                or plugin_id
            )
            submenu_key = (plugin_id, submenu_title)
            target_menu = submenus.get(submenu_key)
            if target_menu is None:
                target_menu = menu.addMenu(submenu_title)
                target_menu.setObjectName(
                    "plugin_submenu_" + plugin_id + "_" + "_".join(submenu_title.split())
                )
                target_menu.setProperty("plugin_id", plugin_id)
                submenus[submenu_key] = target_menu
            action = target_menu.addAction(command.title)
            action.setObjectName(full_id.replace(".", "_"))
            action.setProperty("plugin_command_id", full_id)
            action.setToolTip(command.tooltip)
            if command.enabled is not None:
                try:
                    action.setEnabled(bool(command.enabled(context_rows)))
                except Exception as error:
                    action.setEnabled(False)
                    self._report_error(plugin_id, command.title, error)
            action.setCheckable(bool(command.checkable))
            if command.checkable:
                checked = command.checked() if callable(command.checked) else command.checked
                action.setChecked(bool(checked))
            action.triggered.connect(
                lambda checked=False, fid=full_id, selected=context_rows: self.invoke(
                    fid,
                    selected,
                    checked,
                )
            )
            actions.append(action)
        return actions

    def invoke(self, full_id, rows=(), checked=None, *, menu_use=False):
        entry = self._commands.get(full_id)
        if entry is None:
            return None
        plugin_id, command = entry
        if not self.is_enabled(plugin_id):
            self.main_window.appendLog(f"[插件/{plugin_id}] 已禁用，未执行 {command.title}。", end="")
            return None
        try:
            if command.checkable:
                result = command.callback(tuple(rows or ()), bool(checked))
            else:
                result = command.callback(tuple(rows or ()))
        except Exception as error:
            self._report_error(plugin_id, command.title, error)
            QtWidgets.QMessageBox.critical(
                self.main_window,
                "插件执行失败",
                f"{command.title} 执行失败：{error}\n\n详细信息已写入程序日志。",
            )
            return None
        if menu_use and result is not False and MAIN_MENU in command.locations:
            self._record_menu_usage(full_id)
        return result

    def update_command(
        self,
        plugin_id,
        command_id,
        title=None,
        tooltip=None,
        enabled=None,
        checked=None,
    ):
        full_id = f"{plugin_id}.{command_id}"
        for action in (self._main_actions.get(full_id), self._tool_actions.get(full_id)):
            if action is None:
                continue
            if title is not None:
                action.setText(str(title))
            if tooltip is not None:
                action.setToolTip(str(tooltip))
            if enabled is not None:
                action.setEnabled(bool(enabled))
            if checked is not None and action.isCheckable():
                blocker = QtCore.QSignalBlocker(action)
                action.setChecked(bool(checked))
                del blocker

    def create_settings_pages(self, dialog, tab_widget):
        controllers = []
        registered = list(self._settings_pages.items())
        authorizations = {}
        for entry in self.google_authorizations.entries(active_only=True):
            if not entry.definition.select_in_plugin or entry.definition.default_roles:
                authorizations.setdefault(entry.owner, []).append(entry)
        if authorizations:
            from app_plugins.api import PluginSettingsPage
            from model.GoogleAccounts import GoogleAccountManager
            from PYUI.google_plugin_accounts_pyui import GooglePluginAccountsPage
            for owner, declarations in authorizations.items():
                page = PluginSettingsPage('_google_accounts', 'Google 账号',
                    lambda parent, group=tuple(declarations): GooglePluginAccountsPage(parent,
                        manager=GoogleAccountManager(self.data_storage, registry=self.google_authorizations),
                        tasks=self.background_tasks, entries=group), order=900)
                registered.append((owner+'._google_accounts', (owner, page)))
        entries = sorted(
            registered,
            key=lambda item: (item[1][1].order, item[1][1].title, item[0]),
        )
        for full_id, (plugin_id, page) in entries:
            if not self.is_enabled(plugin_id):
                continue
            try:
                controller = page.factory(dialog)
                widget = getattr(controller, "widget", controller)
                if not isinstance(widget, QtWidgets.QWidget):
                    raise TypeError("设置页工厂必须返回 QWidget 或含 widget 的控制器。")
                widget.setProperty("settings_plugin_id", plugin_id)
                widget.setProperty("settings_page_id", full_id)
                plugin = self.plugin(plugin_id)
                widget.setProperty("settings_plugin_name", getattr(plugin, "display_name", plugin_id))
                tab_widget.addTab(widget, page.title)
                controllers.append((plugin_id, full_id, controller))
            except Exception as error:
                self._report_error(plugin_id, page.title, error)
        self._settings_controllers = controllers
        return list(controllers)

    def load_settings_pages(self, config):
        for plugin_id, full_id, controller in self._settings_controllers:
            loader = getattr(controller, "load_config", None)
            if loader is not None:
                try:
                    loader(config)
                except Exception as error:
                    self._report_error(plugin_id, full_id, error)

    def settings_hotkey_fields(self):
        fields = []
        for _plugin_id, _full_id, controller in self._settings_controllers:
            provider = getattr(controller, "hotkey_fields", None)
            if provider is not None:
                fields.extend(provider() or ())
        return fields

    def validate_settings_pages(self):
        for plugin_id, full_id, controller in self._settings_controllers:
            validator = getattr(controller, "validate", None)
            if validator is not None:
                try:
                    validator()
                except Exception as error:
                    widget = getattr(controller, "widget", None)
                    return plugin_id, full_id, widget, str(error)
        return None

    def update_settings_config(self, config):
        for plugin_id, full_id, controller in self._settings_controllers:
            updater = getattr(controller, "update_config", None)
            if updater is not None:
                try:
                    updater(config)
                except Exception as error:
                    self._report_error(plugin_id, full_id, error)
                    raise
        return config

    def start_all(self):
        for plugin_id, plugin in self._plugins.items():
            if not self.is_enabled(plugin_id) or plugin_id in self._started:
                continue
            try:
                starter = getattr(plugin, "start", None)
                if starter is not None:
                    starter()
                self._started.add(plugin_id)
                self._start_errors.pop(plugin_id, None)
            except Exception as error:
                self._start_errors[plugin_id] = str(error)
                self._report_error(plugin_id, "启动", error)

    def apply_settings(self, config):
        results = []
        for plugin_id, plugin in self._plugins.items():
            if not self.is_enabled(plugin_id):
                continue
            try:
                callback = getattr(plugin, "apply_settings", None)
                result = True if callback is None else bool(callback(config))
            except Exception as error:
                self._report_error(plugin_id, "应用设置", error)
                result = False
            results.append((plugin_id, result))
        return results

    def update_runtime_config(self, config):
        config[PLUGIN_MAIN_WIDGET_ORDER_CONFIG_KEY] = self.main_widget_order()
        for plugin_id, plugin in self._plugins.items():
            # A plugin that never started must not replace private settings and
            # histories with its constructor defaults when any other setting saves.
            if not self.is_enabled(plugin_id):
                continue
            try:
                callback = getattr(plugin, "update_config", None)
                if callback is not None:
                    callback(config)
            except Exception as error:
                self._report_error(plugin_id, "保存配置", error)
                raise
        return config

    def can_close_all(self):
        if self._background_tasks is not None and self._background_tasks.is_busy():
            return False, "主程序仍有后台任务，请在后台任务分页中查看或安全取消。"
        for plugin_id, plugin in self._plugins.items():
            if not self.is_enabled(plugin_id):
                continue
            checker = getattr(plugin, "can_close", None)
            if checker is None:
                continue
            try:
                allowed, message = checker()
            except Exception as error:
                self._report_error(plugin_id, "退出检查", error)
                return False, "插件退出检查失败，请查看程序日志。"
            if not allowed:
                return False, str(message or "插件仍有任务正在运行。")
        return True, ""

    def stop_all(self):
        for plugin_id, plugin in reversed(self._plugins.items()):
            if not self.is_enabled(plugin_id):
                continue
            try:
                stopper = getattr(plugin, "stop", None)
                if stopper is not None:
                    if stopper() is False:
                        self.main_window.appendLog(
                            f"[插件/{plugin_id}] 尚未安全停止，保留插件及运行线程，暂缓退出。",
                            end="", level=logging.WARNING,
                        )
                        return False
                self._started.discard(plugin_id)
            except Exception as error:
                self._report_error(plugin_id, "停止", error)
                return False
        self._menu_usage_timer.stop()
        self._flush_menu_usage()
        if self._background_tasks is not None:
            return self._background_tasks.shutdown()
        return True

    def _report_error(self, plugin_id, operation, error):
        self.main_window.appendLog(
            f"[插件/{plugin_id}] {operation}失败：{error}",
            end="",
            level=logging.ERROR,
        )
