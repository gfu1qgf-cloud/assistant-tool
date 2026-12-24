"""Built-in operation registry and host lifecycle for the quick workbench."""
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from app_plugins.api import MAIN_MENU, PluginCommand, PluginSettingsPage, TOOLS_MENU
from model.BackgroundTasks import directory_resource
from model.GlobalHotkey import (
    DEFAULT_QUICK_WORKBENCH_HOTKEY, QUICK_WORKBENCH_HOTKEY_ID,
    GlobalHotkeyManager, hotkey_setting_changed, normalize_hotkey_sequence,
)
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .clipboard import ClipboardCollection, DEFAULT_LIMIT, MAX_LIMIT, copy_clip
from .orbit import DEFAULT_BALL_SIZE, MAX_BALL_SIZE, MIN_BALL_SIZE
from .route_history import HISTORY_FILE, RouteHistory, file_kind


CONFIG_KEY = "quick_workbench"
STATE_FILE = "floating_state.json"
HOTKEY_KEY = "locate_hotkey"
STARTUP_CHOICES = (("记住上次", "remember"), ("总是显示", "show"), ("总是隐藏", "hide"))


@dataclass(frozen=True)
class FileOperation:
    key: str
    title: str
    description: str
    extensions: frozenset | None
    runner: object
    run_label: str
    choices: tuple = ()
    glyph: str = ""
    animate_cut: bool = False
    kind: str = "media"
    min_files: int = 1

    def matches(self, path):
        return self.extensions is None or Path(path).suffix.casefold() in self.extensions

    def matches_files(self, files):
        matched = [path for path in files if self.matches(path)]
        return len(matched) >= self.min_files


def _settings(config):
    value = config.get(CONFIG_KEY, {})
    if not isinstance(value, dict):
        value = {}
    size = value.get("ball_size", DEFAULT_BALL_SIZE)
    size = max(MIN_BALL_SIZE, min(MAX_BALL_SIZE, size)) if type(size) is int else DEFAULT_BALL_SIZE
    mode = value.get("startup_mode")
    if mode not in ("remember", "show", "hide"):
        mode = "remember"
    limit = value.get("clipboard_limit", DEFAULT_LIMIT)
    limit = max(1, min(MAX_LIMIT, limit)) if type(limit) is int else DEFAULT_LIMIT
    legacy_all = value.get("clipboard_persist") is True and value.get("clipboard_locked_only") is not True
    return {"startup_mode": mode, "show_at_start": value.get("show_at_start") is True,
            "animate": value.get("animate") is not False,
            "learn_routes": value.get("learn_routes") is not False,
            "ball_size": size, "clipboard_capture": value.get("clipboard_capture") is not False,
            "clipboard_persist_unlocked": value.get("clipboard_persist_unlocked", legacy_all) is True,
            HOTKEY_KEY: value.get(HOTKEY_KEY, DEFAULT_QUICK_WORKBENCH_HOTKEY),
            "clipboard_limit": limit}


class QuickWorkbenchSettings:
    def __init__(self, parent=None, *, locked_count=lambda: 0):
        self.widget = QtWidgets.QWidget(parent)
        self.locked_count = locked_count
        layout = QtWidgets.QVBoxLayout(self.widget)
        self.startup = QtWidgets.QComboBox(self.widget)
        for label, value in STARTUP_CHOICES:
            self.startup.addItem(label, value)
        self.animation = QtWidgets.QCheckBox("播放图片切割动画", self.widget)
        self.learn_routes = QtWidgets.QCheckBox("拖入光晕时提前展开常用路径", self.widget)
        self.learn_routes.setToolTip("按文件类型统计成功使用的功能；不记录文件或目录，不监听全屏拖动。")
        size_layout = QtWidgets.QFormLayout()
        size_row = QtWidgets.QHBoxLayout()
        self.ball_size = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, self.widget)
        self.ball_size.setRange(MIN_BALL_SIZE, MAX_BALL_SIZE)
        self.ball_size.setPageStep(8)
        self.ball_size.setAccessibleName("悬浮球直径")
        self.ball_size_label = QtWidgets.QLabel(self.widget)
        self.ball_size.valueChanged.connect(lambda size: self.ball_size_label.setText(f"{size} px"))
        size_row.addWidget(self.ball_size, 1)
        size_row.addWidget(self.ball_size_label)
        size_layout.addRow("悬浮球直径：", size_row)
        size_layout.addRow("启动时的悬浮球：", self.startup)
        self.hotkey_edit = QtWidgets.QKeySequenceEdit(self.widget)
        self.hotkey_edit.setMaximumSequenceLength(1)
        size_layout.addRow("全局找回快捷键：", self.hotkey_edit)
        layout.addLayout(size_layout)
        layout.addWidget(self.animation)
        layout.addWidget(self.learn_routes)
        text = WrappedHint("拖动后会记住位置。也可从「工具 → 找回悬浮球」显示并置顶。", self.widget)
        text.setWordWrap(True)
        layout.addWidget(text)
        capture_group = QtWidgets.QGroupBox("剪贴板小球", self.widget)
        capture_form = QtWidgets.QFormLayout(capture_group)
        self.clipboard_capture = QtWidgets.QCheckBox("悬浮球显示时收集新复制的内容", capture_group)
        self.clipboard_persist = QtWidgets.QCheckBox("也跨重启保留未锁定的小球", capture_group)
        self.clipboard_limit = QtWidgets.QSpinBox(capture_group)
        self.clipboard_limit.setRange(1, MAX_LIMIT)
        capture_form.addRow(self.clipboard_capture)
        capture_form.addRow(self.clipboard_persist)
        capture_form.addRow("最多小球：", self.clipboard_limit)
        note = WrappedHint("锁定后自动在本机加密保存，解锁后默认不跨重启保留。数量不能低于锁定项数。", capture_group)
        note.setWordWrap(True)
        capture_form.addRow(note)
        layout.addWidget(capture_group)
        layout.addStretch()
        self.load_config({})

    def load_config(self, config):
        settings = _settings(config)
        self.startup.setCurrentIndex(self.startup.findData(settings["startup_mode"]))
        self._legacy_show = settings["show_at_start"]
        self.animation.setChecked(settings["animate"])
        self.learn_routes.setChecked(settings["learn_routes"])
        self.ball_size.setValue(settings["ball_size"])
        self.clipboard_capture.setChecked(settings["clipboard_capture"])
        self.clipboard_persist.setChecked(settings["clipboard_persist_unlocked"])
        self.clipboard_limit.setMinimum(max(1, self.locked_count()))
        self.clipboard_limit.setValue(settings["clipboard_limit"])
        try:
            shortcut = normalize_hotkey_sequence(settings[HOTKEY_KEY])
        except ValueError:
            shortcut = DEFAULT_QUICK_WORKBENCH_HOTKEY
        self.hotkey_edit.setKeySequence(QtGui.QKeySequence(shortcut))

    def hotkey_fields(self):
        return (("找回悬浮球", self.hotkey_edit, self.widget),)

    def _normalized_hotkey(self):
        return normalize_hotkey_sequence(self.hotkey_edit.keySequence().toString(QtGui.QKeySequence.PortableText))

    def validate(self):
        self._normalized_hotkey()

    def update_config(self, config):
        config[CONFIG_KEY] = {"startup_mode": self.startup.currentData(), "show_at_start": self._legacy_show,
                              "animate": self.animation.isChecked(),
                              "learn_routes": self.learn_routes.isChecked(),
                              "ball_size": self.ball_size.value(),
                              "clipboard_capture": self.clipboard_capture.isChecked(),
                              "clipboard_persist_unlocked": self.clipboard_persist.isChecked(),
                              HOTKEY_KEY: self._normalized_hotkey(),
                              "clipboard_limit": self.clipboard_limit.value()}


class QuickWorkbenchPlugin:
    plugin_id = "quick_workbench"
    display_name = "快捷工作台"
    version = "1.0"
    required_api_version = 1

    def __init__(self):
        from .file_dedupe import run_file_dedupe
        from .file_wrap import run_file_wrap
        from .images import IMAGE_EXTENSIONS, run_image_split
        from .video_frames import VIDEO_EXTENSIONS, run_video_first_frames
        from .video_mov import WEBM_EXTENSIONS, run_webm_to_mov

        self.window = None
        self.handle = None
        self.history = RouteHistory()
        self._job_route = None
        self._image_extensions = IMAGE_EXTENSIONS
        self.clips = None
        self.hotkey_manager = None
        self.locate_hotkey = DEFAULT_QUICK_WORKBENCH_HOTKEY
        self.settings = _settings({})
        self._floating = {}
        self._saved_floating = {}
        self.operations = {}
        self.register_operation(FileOperation(
            "image_split", "图片切割", "从中间切成两张 PNG，另存到原图目录，原图保留。",
            IMAGE_EXTENSIONS, run_image_split, "切成两张",
            (("左右对半", {"axis": "horizontal"}), ("上下对半", {"axis": "vertical"})),
            glyph="image", animate_cut=True,
        ))
        self.register_operation(FileOperation(
            "face_split", "人脸切割", "沿主要人脸的中心切开整张图。未检测到人脸就保留原图，不生成。",
            IMAGE_EXTENSIONS, run_image_split, "沿人脸中心切开",
            (("左右切", {"axis": "horizontal", "at_face": True}),
             ("上下切", {"axis": "vertical", "at_face": True})),
            glyph="face", animate_cut=True,
        ))
        self.register_operation(FileOperation(
            "video_first_frame", "提取首帧", "将视频的第一帧另存为 PNG，原视频不变。",
            VIDEO_EXTENSIONS, run_video_first_frames, "保存首帧", glyph="frame",
        ))
        self.register_operation(FileOperation(
            "webm_to_mov", "转换为 MOV", "为达芬奇另存无损 MOV，保留透明通道和音轨，原 WebM 不变。",
            WEBM_EXTENSIONS, run_webm_to_mov, "转换为 MOV", glyph="video",
        ))
        self.register_operation(FileOperation(
            "wrap_files", "封装文件", "在原位置为每个文件新建同名文件夹并移入；不覆盖已有文件夹。",
            None, run_file_wrap, "封装到同名文件夹", glyph="folder", kind="io",
        ))
        self.register_operation(FileOperation(
            "dedupe_files", "文件去重", "按文件大小与首尾哈希比对，按顺序保留首个文件并直接删除重复文件。",
            None, run_file_dedupe, "删除重复文件", glyph="dedupe", kind="io", min_files=2,
        ))

    def register_operation(self, operation):
        if not operation.key or operation.key in self.operations:
            raise ValueError("快捷工作台操作 ID 为空或重复。")
        self.operations[operation.key] = operation

    def register(self, context):
        self.context = context
        context.register_command(PluginCommand(
            "toggle_ball", "快捷工作台 · 悬浮球", lambda _rows, checked: self.set_visible(checked),
            frozenset({MAIN_MENU, TOOLS_MENU}), submenu="快捷工作台", tooltip="拖入文件，选择对应的快捷功能", order=95,
            checkable=True, checked=lambda: bool(self.window and self.window.isVisible()),
        ))
        context.register_command(PluginCommand(
            "locate_ball", "找回悬浮球", lambda _rows: self.locate_ball(),
            frozenset({MAIN_MENU, TOOLS_MENU}), submenu="快捷工作台",
            tooltip="显示悬浮球并置顶；快捷键可在快捷工作台设置中修改。", order=96,
        ))
        context.register_command(PluginCommand(
            "copy_uuid", "生成 UUID 并复制", lambda _rows: self.copy_uuid(),
            frozenset({MAIN_MENU, TOOLS_MENU}), submenu="快捷工作台",
            tooltip="在本地生成一个新的 UUID v4 并放入系统剪贴板。", order=97,
        ))
        context.register_settings_page(PluginSettingsPage(
            "settings", "快捷工作台",
            lambda parent: QuickWorkbenchSettings(parent, locked_count=lambda: sum(item.locked for item in self.clipboard_items())),
            order=221,
        ))

    def start(self):
        self.apply_settings(self.context.load_config())
        if self.hotkey_manager is None:
            self.hotkey_manager = GlobalHotkeyManager(hotkey_id=QUICK_WORKBENCH_HOTKEY_ID)
            self.hotkey_manager.activated.connect(self.locate_ball)
            try:
                self.locate_hotkey = normalize_hotkey_sequence(self.settings[HOTKEY_KEY])
            except ValueError:
                self.locate_hotkey = DEFAULT_QUICK_WORKBENCH_HOTKEY
            self._register_hotkey(self.locate_hotkey)
        if self.clips is None:
            self.clips = ClipboardCollection(self.context, self._clips_changed)
            self.clips.configure(self.settings["clipboard_limit"], self.settings["clipboard_persist_unlocked"], initial=True)
        self._read_floating_state()
        self._read_route_history()
        mode = self.settings["startup_mode"]
        visible = self._floating.get("visible", self.settings["show_at_start"]) if mode == "remember" else mode == "show"
        self.set_visible(visible, remember=False)

    def _read_floating_state(self):
        state = {}
        try:
            value = self.context.storage.file(STATE_FILE).read_json()
        except FileNotFoundError:
            value = None
        except (OSError, ValueError, RuntimeError) as error:
            value = None
            self.context.log(f"快捷工作台：无法读取悬浮球状态，使用默认位置。{error}")
        if isinstance(value, dict):
            if type(value.get("visible")) is bool:
                state["visible"] = value["visible"]
            anchor = value.get("anchor")
            if isinstance(anchor, list) and len(anchor) == 2 and all(type(n) is int and abs(n) < 2**30 for n in anchor):
                state["anchor"] = anchor
        self._floating = state
        self._saved_floating = dict(state)

    def _save_floating(self):
        if self._floating == self._saved_floating:
            return
        try:
            self.context.storage.file(STATE_FILE).write_json(self._floating)
        except (OSError, ValueError, RuntimeError) as error:
            self.context.log(f"快捷工作台：无法保存悬浮球状态。{error}")
        else:
            self._saved_floating = dict(self._floating)

    def remember_anchor(self, anchor):
        self._floating["anchor"] = [anchor.x(), anchor.y()]
        self._save_floating()

    def _read_route_history(self):
        try:
            self.history = RouteHistory(self.context.storage.file(HISTORY_FILE).read_json())
        except FileNotFoundError:
            self.history = RouteHistory()
        except (OSError, RuntimeError, ValueError):
            self.context.log("快捷工作台：常用路径记录暂不可读。")

    def preferred_route(self, files, actions):
        if not self.settings["learn_routes"]:
            return None
        kind = file_kind(files, self._image_extensions)
        if kind is None:
            return None
        allowed = {(key, index) for key in actions for index in range(max(1, len(self.operations[key].choices)))
                   if self.operations[key].matches_files(files) and all(self.operations[key].matches(path) for path in files)}
        return self.history.preferred(kind, allowed)

    def _learn_route(self, result):
        if (self._job_route is None or not self.settings["learn_routes"] or result.get("failures")
                or not (result.get("completed") or result.get("paths"))):
            return
        self.history.record(self._job_route)
        try:
            self.context.storage.file(HISTORY_FILE).write_json(self.history.rows())
        except (OSError, RuntimeError, ValueError):
            self.context.log("快捷工作台：常用路径暂未保存，本次启动仍可使用。")

    def apply_settings(self, config):
        self.settings = _settings(config)
        if self.window is not None:
            self.window.set_ball_size(self.settings["ball_size"])
        if self.clips is not None:
            self.clips.configure(self.settings["clipboard_limit"], self.settings["clipboard_persist_unlocked"])
            self.clips.listen(bool(self.window and self.window.isVisible() and self.settings["clipboard_capture"]))
        shortcut = self.settings[HOTKEY_KEY]
        if self.hotkey_manager is not None and hotkey_setting_changed(shortcut, self.locate_hotkey):
            return self._register_hotkey(shortcut)
        return True

    def _register_hotkey(self, shortcut):
        try:
            if self.hotkey_manager.register(shortcut):
                self.locate_hotkey = self.hotkey_manager.sequence
                return True
            error = self.hotkey_manager.last_error
        except ValueError as exc:
            error = str(exc)
        self.context.log(f"找回悬浮球：全局快捷键无法启用（{error}）。仍可从工具菜单找回。")
        return False

    def update_config(self, config):
        if self.hotkey_manager is not None:
            value = config.get(CONFIG_KEY)
            config[CONFIG_KEY] = {**(value if isinstance(value, dict) else {}), HOTKEY_KEY: self.locate_hotkey}

    def locate_ball(self):
        self.set_visible(True, locate=True)

    def set_visible(self, visible, *, remember=True, locate=False):
        visible = bool(visible)
        if not visible:
            if self.window is not None:
                self.window.hide()
        else:
            from .ui import WorkbenchWindow
            if self.window is None:
                self.window = WorkbenchWindow(self)
                if "anchor" in self._floating:
                    self.window.anchor = QtCore.QPoint(*self._floating["anchor"])
            self.window.show_ball(locate=locate)
        if remember:
            self._floating["visible"] = visible
            self._save_floating()
        if self.clips is not None:
            self.clips.listen(visible and self.settings["clipboard_capture"])
        self.context.update_command("toggle_ball", checked=visible)

    def _clips_changed(self):
        if self.window is not None and self.window.isVisible():
            self.window.refresh_satellites()

    def clipboard_items(self):
        return self.clips.history.items if self.clips is not None else ()

    def copy_uuid(self):
        clipboard = self.clips.clipboard if self.clips is not None else QtWidgets.QApplication.clipboard()
        mime = QtCore.QMimeData()
        mime.setText(str(uuid4()))
        clipboard.setMimeData(mime)
        message = "已复制新的 UUID v4，可直接粘贴。"
        if self.window is not None and self.window.isVisible():
            self.window.set_status(message, brief="UUID 已复制")
        else:
            self.context.log(message)

    def clipboard_action(self, operation, key=None):
        if self.clips is None:
            return False
        history = self.clips.history
        if operation == "copy":
            item = history.get(key)
            return bool(item and copy_clip(item, self.clips.clipboard))
        if operation == "lock":
            changed = history.toggle_lock(key)
        elif operation == "delete":
            changed = history.delete(key)
        elif operation == "delete_confirmed":
            changed = history.delete(key, confirm_locked=True)
        elif operation == "clear":
            changed = history.clear_unlocked()
        else:
            return False
        if changed and not self.clips.updated(immediate=operation in {"lock", "delete_confirmed"}):
            self.context.notify("快捷工作台", "加密记录未能更新。请检查数据目录是否可写。", critical=True)
        return changed

    def start_operation(self, key, files, choice):
        if self.handle is not None:
            return False
        operation = self.operations[key]
        paths = [path for path in files if operation.matches(path)]
        if len(paths) < operation.min_files:
            return False
        selected = operation.choices[choice][1] if operation.choices else {}
        try:
            self.handle = self.context.submit_background_task(
                title=f"快捷工作台 · {operation.title} · {len(paths)} 个文件",
                runner=operation.runner, payload={"files": paths, **selected}, kind=operation.kind,
                resources={directory_resource(parent) for parent in {Path(path).parent for path in paths}},
            )
        except (OSError, RuntimeError, ValueError) as error:
            self.window.set_status(f"未开始：{error}", brief="未开始")
            return False
        self._result_seen = False
        kind = file_kind(files, self._image_extensions)
        self._job_route = (kind, key, choice) if kind and self.settings["learn_routes"] else None
        self.handle.completed.connect(self._completed)
        self.handle.failed.connect(self._failed)
        self.handle.finished.connect(self._finished)
        self.window.set_busy(True)
        self.window.set_status(f"已交给后台处理 {len(paths)} 个文件…", brief="正在处理…")
        return True

    def _completed(self, result):
        self._result_seen = True
        self._learn_route(result)
        if self.window is not None:
            self.window.show_result(result)
        if self.window is None or not self.window.isVisible():
            self.context.notify("快捷工作台", result["summary"], critical=bool(result["failures"]))

    def _failed(self, message):
        if not self._result_seen and self.window is not None:
            self.window.set_status(f"未完成：{message}；原文件未修改。", brief="未完成")

    def _finished(self):
        self.handle = None
        self._job_route = None
        if self.window is not None:
            self.window.set_busy(False)

    def can_close(self):
        return True, ""

    def stop(self):
        if self.hotkey_manager is not None:
            self.hotkey_manager.activated.disconnect(self.locate_ball)
            self.hotkey_manager.close()
            self.hotkey_manager.deleteLater()
            self.hotkey_manager = None
        if self.window is not None:
            self.window.hide()
            self.window.deleteLater()
            self.window = None
        if self.clips is not None:
            self.clips.stop()
            self.clips.deleteLater()
            self.clips = None
        return True
