"""Built-in operation registry and host lifecycle for the quick workbench."""
from dataclasses import dataclass
from pathlib import Path

from app_plugins.api import PluginCommand, PluginSettingsPage, TOOLS_MENU
from model.BackgroundTasks import directory_resource
from qt_compat import QtWidgets


CONFIG_KEY = "quick_workbench"


@dataclass(frozen=True)
class FileOperation:
    key: str
    title: str
    description: str
    extensions: frozenset
    runner: object
    run_label: str
    choices: tuple = ()

    def matches(self, path):
        return Path(path).suffix.casefold() in self.extensions


def _settings(config):
    value = config.get(CONFIG_KEY, {})
    if not isinstance(value, dict):
        value = {}
    return {"show_at_start": value.get("show_at_start") is True, "animate": value.get("animate") is not False}


class QuickWorkbenchSettings:
    def __init__(self, parent=None):
        self.widget = QtWidgets.QWidget(parent)
        layout = QtWidgets.QVBoxLayout(self.widget)
        self.startup = QtWidgets.QCheckBox("启动时显示悬浮球", self.widget)
        self.animation = QtWidgets.QCheckBox("播放图片切割动画", self.widget)
        layout.addWidget(self.startup)
        layout.addWidget(self.animation)
        text = QtWidgets.QLabel("也可以随时在「工具 → 快捷工作台 · 悬浮球」显示或隐藏。", self.widget)
        text.setWordWrap(True)
        layout.addWidget(text)
        layout.addStretch()
        self.load_config({})

    def load_config(self, config):
        settings = _settings(config)
        self.startup.setChecked(settings["show_at_start"])
        self.animation.setChecked(settings["animate"])

    def update_config(self, config):
        config[CONFIG_KEY] = {"show_at_start": self.startup.isChecked(), "animate": self.animation.isChecked()}


class QuickWorkbenchPlugin:
    plugin_id = "quick_workbench"
    display_name = "快捷工作台"
    version = "1.0"
    required_api_version = 1

    def __init__(self):
        from .images import IMAGE_EXTENSIONS, run_image_split

        self.window = None
        self.handle = None
        self.settings = _settings({})
        self.operations = {}
        self.register_operation(FileOperation(
            "image_split", "图片切割", "从中间切成两张 PNG，另存到原图目录，原图保留。",
            IMAGE_EXTENSIONS, run_image_split, "切成两张",
            (("左右对半", {"axis": "horizontal"}), ("上下对半", {"axis": "vertical"})),
        ))

    def register_operation(self, operation):
        if not operation.key or operation.key in self.operations:
            raise ValueError("快捷工作台操作 ID 为空或重复。")
        self.operations[operation.key] = operation

    def register(self, context):
        self.context = context
        context.register_command(PluginCommand(
            "toggle_ball", "快捷工作台 · 悬浮球", lambda _rows, checked: self.set_visible(checked),
            frozenset({TOOLS_MENU}), tooltip="拖入文件，选择对应的快捷功能", order=95,
            checkable=True, checked=lambda: bool(self.window and self.window.isVisible()),
        ))
        context.register_settings_page(PluginSettingsPage("settings", "快捷工作台", QuickWorkbenchSettings, order=221))

    def start(self):
        self.apply_settings(self.context.load_config())
        if self.settings["show_at_start"]:
            self.set_visible(True)

    def apply_settings(self, config):
        self.settings = _settings(config)
        return True

    def set_visible(self, visible):
        if not visible:
            if self.window is not None:
                self.window.hide()
        else:
            from .ui import WorkbenchWindow
            if self.window is None:
                self.window = WorkbenchWindow(self)
            self.window.show_ball()
        self.context.update_command("toggle_ball", checked=visible)

    def start_operation(self, key, files, choice):
        if self.handle is not None:
            return False
        operation = self.operations[key]
        paths = [path for path in files if operation.matches(path)]
        if not paths:
            return False
        selected = operation.choices[choice][1] if operation.choices else {}
        try:
            self.handle = self.context.submit_background_task(
                title=f"快捷工作台 · {operation.title} · {len(paths)} 个文件",
                runner=operation.runner, payload={"files": paths, **selected}, kind="media",
                resources={directory_resource(parent) for parent in {Path(path).parent for path in paths}},
            )
        except (OSError, RuntimeError, ValueError) as error:
            self.window.set_status(f"未开始：{error}", brief="未开始")
            return False
        self._result_seen = False
        self.handle.completed.connect(self._completed)
        self.handle.failed.connect(self._failed)
        self.handle.finished.connect(self._finished)
        self.window.set_busy(True)
        self.window.set_status(f"已交给后台处理 {len(paths)} 个文件…", brief="正在处理…")
        return True

    def _completed(self, result):
        self._result_seen = True
        if self.window is not None:
            self.window.show_result(result)
        if self.window is None or not self.window.isVisible():
            self.context.notify("快捷工作台", result["summary"], critical=bool(result["failures"]))

    def _failed(self, message):
        if not self._result_seen and self.window is not None:
            self.window.set_status(f"未完成：{message}；原文件未修改。", brief="未完成")

    def _finished(self):
        self.handle = None
        if self.window is not None:
            self.window.set_busy(False)

    def can_close(self):
        return True, ""

    def stop(self):
        if self.window is not None:
            self.window.hide()
            self.window.deleteLater()
            self.window = None
        return True
