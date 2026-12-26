"""Built-in operation registry and host lifecycle for the quick workbench."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from app_paths import APP_ROOT
from app_plugins.api import MAIN_MENU, PluginCommand, PluginSettingsPage, TOOLS_MENU
from model.BackgroundTasks import directory_resource
from model.GlobalHotkey import (
    DEFAULT_QUICK_WORKBENCH_HOTKEY, QUICK_WORKBENCH_HOTKEY_ID,
    GlobalHotkeyManager, hotkey_setting_changed, normalize_hotkey_sequence,
)
from qt_compat import QtCore, QtGui, QtWidgets
from PYUI.wrapped_hint import WrappedHint
from .clipboard import ClipboardCollection, DEFAULT_LIMIT, MAX_LIMIT, copy_clip
from .gesture_config import (
    GESTURE_ACTIONS, default_gesture_settings, format_gesture_arrows,
    normalize_gesture_code, normalize_gesture_settings,
)
from .galaxy_favorites import FAVORITES_FILE, GalaxyFavoritesStore, ORBIT_SPECS
from .gesture_dialog import GestureRuleDialog, TextGestureDialog
from .ipc import (
    WorkbenchHostServer, deserialize_clip, serialize_clip,
    serialize_indicator, serialize_operations, workbench_pipe_name,
)
from .orbit import DEFAULT_BALL_SIZE, MAX_BALL_SIZE, MIN_BALL_SIZE
from .qr_totp import (
    ECC_CHOICES, MODE_CHOICES, TOTP_ALG_CHOICES, TOTP_DIGIT_CHOICES,
    QuickQRPopover, QuickTotpPopover, create_workbench_qr_dialog, create_workbench_totp_dialog,
    normalize_qr_settings, normalize_totp_settings, run_qr_scan, validate_qr_colors,
)
from .route_history import HISTORY_FILE, RouteHistory, file_kind
from .task_progress import task_indicator
from .text_gesture import (
    TRIGGER_MODIFIER_CHOICES, default_text_gesture_settings, normalize_text_gesture_settings,
)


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
        is_url = str(path).lower().startswith(("http://", "https://"))
        if is_url:
            return self.key == "galaxy_favorite"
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
    raw_speed = value.get("satellite_effects_speed", 1.0)
    try:
        vfx_speed = max(0.25, min(2.0, float(raw_speed)))
    except (TypeError, ValueError):
        vfx_speed = 1.0
    return {"startup_mode": mode, "show_at_start": value.get("show_at_start") is True,
            "animate": value.get("animate") is not False,
            "satellite_effects": value.get("satellite_effects") is not False,
            "satellite_effects_speed": vfx_speed,
            "learn_routes": value.get("learn_routes") is not False,
            "dedupe_permanent_delete": value.get("dedupe_permanent_delete") is True,
            "ball_size": size, "clipboard_capture": value.get("clipboard_capture") is not False,
            "clipboard_persist_unlocked": value.get("clipboard_persist_unlocked", legacy_all) is True,
            HOTKEY_KEY: value.get(HOTKEY_KEY, DEFAULT_QUICK_WORKBENCH_HOTKEY),
            "clipboard_limit": limit,
            "qr": normalize_qr_settings(value.get("qr")),
            "totp": normalize_totp_settings(value.get("totp")),
            "mouse_gestures": normalize_gesture_settings(value.get("mouse_gestures"))}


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
        self.dedupe_permanent_delete = QtWidgets.QCheckBox("文件去重直接永久删除（不经回收站，不可恢复）", self.widget)
        self.dedupe_permanent_delete.setToolTip("默认将完整比对一致的重复文件移入回收站；开启后会直接永久删除，无法从回收站恢复。")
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
        layout.addWidget(self.dedupe_permanent_delete)
        text = WrappedHint("拖动后会记住位置。也可从「工具 → 找回悬浮球」显示并置顶。", self.widget)
        text.setWordWrap(True)
        layout.addWidget(text)
        capture_group = QtWidgets.QGroupBox("剪贴板小球", self.widget)
        capture_form = QtWidgets.QFormLayout(capture_group)
        self.clipboard_capture = QtWidgets.QCheckBox("悬浮球显示时收集新复制的内容", capture_group)
        self.clipboard_persist = QtWidgets.QCheckBox("也跨重启保留未锁定的小球", capture_group)
        self.satellite_effects = QtWidgets.QCheckBox("启用小球特效（凝聚生成 / 顶替消散 / 放电入球）", capture_group)
        speed_row = QtWidgets.QHBoxLayout()
        self.satellite_effects_speed = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal, capture_group)
        self.satellite_effects_speed.setRange(25, 200)
        self.satellite_effects_speed.setSingleStep(5)
        self.satellite_effects_speed.setPageStep(25)
        self.satellite_effects_speed_label = QtWidgets.QLabel("1.00x", capture_group)
        self.satellite_effects_speed.valueChanged.connect(
            lambda v: self.satellite_effects_speed_label.setText(f"{v / 100.0:.2f}x")
        )
        self.satellite_effects.toggled.connect(self.satellite_effects_speed.setEnabled)
        speed_row.addWidget(self.satellite_effects_speed, 1)
        speed_row.addWidget(self.satellite_effects_speed_label)
        self.clipboard_limit = QtWidgets.QSpinBox(capture_group)
        self.clipboard_limit.setRange(1, MAX_LIMIT)
        capture_form.addRow(self.clipboard_capture)
        capture_form.addRow(self.clipboard_persist)
        capture_form.addRow(self.satellite_effects)
        capture_form.addRow("特效速度：", speed_row)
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
        self.dedupe_permanent_delete.setChecked(settings["dedupe_permanent_delete"])
        self.ball_size.setValue(settings["ball_size"])
        self.clipboard_capture.setChecked(settings["clipboard_capture"])
        self.clipboard_persist.setChecked(settings["clipboard_persist_unlocked"])
        self.satellite_effects.setChecked(settings["satellite_effects"])
        self.satellite_effects_speed.setValue(int(round(settings["satellite_effects_speed"] * 100)))
        self.satellite_effects_speed.setEnabled(settings["satellite_effects"])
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
        entry = dict(config.get(CONFIG_KEY)) if isinstance(config.get(CONFIG_KEY), dict) else {}
        entry.update({"startup_mode": self.startup.currentData(), "show_at_start": self._legacy_show,
                      "animate": self.animation.isChecked(),
                      "satellite_effects": self.satellite_effects.isChecked(),
                      "satellite_effects_speed": round(self.satellite_effects_speed.value() / 100.0, 2),
                      "learn_routes": self.learn_routes.isChecked(),
                      "dedupe_permanent_delete": self.dedupe_permanent_delete.isChecked(),
                      "ball_size": self.ball_size.value(),
                      "clipboard_capture": self.clipboard_capture.isChecked(),
                      "clipboard_persist_unlocked": self.clipboard_persist.isChecked(),
                      HOTKEY_KEY: self._normalized_hotkey(),
                      "clipboard_limit": self.clipboard_limit.value()})
        config[CONFIG_KEY] = entry


class QuickWorkbenchQRSettings:
    def __init__(self, parent=None):
        self.widget = QtWidgets.QWidget(parent)
        layout = QtWidgets.QVBoxLayout(self.widget)
        form = QtWidgets.QFormLayout()
        self.qr_ecc = QtWidgets.QComboBox(self.widget)
        for label, key in ECC_CHOICES:
            self.qr_ecc.addItem(label, key)
        self.qr_mode = QtWidgets.QComboBox(self.widget)
        for label, key in MODE_CHOICES:
            self.qr_mode.addItem(label, key)
        self.qr_version = QtWidgets.QSpinBox(self.widget)
        self.qr_version.setRange(0, 40)
        self.qr_version.setSpecialValueText("自动")
        self.qr_scale = QtWidgets.QSpinBox(self.widget)
        self.qr_scale.setRange(2, 24)
        self.qr_scale.setSuffix(" px")
        self.qr_border = QtWidgets.QSpinBox(self.widget)
        self.qr_border.setRange(0, 16)
        self.qr_border.setSuffix(" 格")
        self.qr_foreground = QtWidgets.QLineEdit(self.widget)
        self.qr_foreground.setPlaceholderText("#000000")
        self.qr_background = QtWidgets.QLineEdit(self.widget)
        self.qr_background.setPlaceholderText("#FFFFFF")
        form.addRow("纠错等级：", self.qr_ecc)
        form.addRow("编码模式：", self.qr_mode)
        form.addRow("二维码版本：", self.qr_version)
        form.addRow("模块像素：", self.qr_scale)
        form.addRow("留白边框：", self.qr_border)
        form.addRow("前景色（#RRGGBB）：", self.qr_foreground)
        form.addRow("背景色（#RRGGBB）：", self.qr_background)
        layout.addLayout(form)
        note = WrappedHint("这些默认参数会自动应用到悬浮球快捷二维码预览浮层和「二维码生成面板」。", self.widget)
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch()
        self.load_config({})

    def load_config(self, config):
        qr = _settings(config)["qr"]
        self.qr_ecc.setCurrentIndex(self.qr_ecc.findData(qr["ecc"]))
        self.qr_mode.setCurrentIndex(self.qr_mode.findData(qr["mode"]))
        self.qr_version.setValue(qr["version"])
        self.qr_scale.setValue(qr["scale"])
        self.qr_border.setValue(qr["border"])
        self.qr_foreground.setText(qr["foreground"])
        self.qr_background.setText(qr["background"])

    def validate(self):
        validate_qr_colors(self.qr_foreground.text(), self.qr_background.text())

    def update_config(self, config):
        fg, bg = validate_qr_colors(self.qr_foreground.text(), self.qr_background.text())
        entry = dict(config.get(CONFIG_KEY)) if isinstance(config.get(CONFIG_KEY), dict) else {}
        entry["qr"] = {
            "ecc": self.qr_ecc.currentData(),
            "mode": self.qr_mode.currentData(),
            "version": self.qr_version.value(),
            "scale": self.qr_scale.value(),
            "border": self.qr_border.value(),
            "foreground": fg,
            "background": bg,
        }
        config[CONFIG_KEY] = entry


class QuickWorkbenchTotpSettings:
    def __init__(self, parent=None):
        self.widget = QtWidgets.QWidget(parent)
        layout = QtWidgets.QVBoxLayout(self.widget)
        form = QtWidgets.QFormLayout()
        self.totp_algorithm = QtWidgets.QComboBox(self.widget)
        for label, key in TOTP_ALG_CHOICES:
            self.totp_algorithm.addItem(label, key)
        self.totp_digits = QtWidgets.QComboBox(self.widget)
        for count in TOTP_DIGIT_CHOICES:
            self.totp_digits.addItem(f"{count} 位", count)
        self.totp_period = QtWidgets.QSpinBox(self.widget)
        self.totp_period.setRange(1, 3600)
        self.totp_period.setSuffix(" 秒")
        form.addRow("哈希算法：", self.totp_algorithm)
        form.addRow("验证码位数：", self.totp_digits)
        form.addRow("刷新周期：", self.totp_period)
        layout.addLayout(form)
        note = WrappedHint("仅保存算法默认参数；TOTP 密钥始终只在内存中临时计算，不落盘、不写入配置、不进剪贴板小球。", self.widget)
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch()
        self.load_config({})

    def load_config(self, config):
        totp = _settings(config)["totp"]
        self.totp_algorithm.setCurrentIndex(self.totp_algorithm.findData(totp["algorithm"]))
        self.totp_digits.setCurrentIndex(self.totp_digits.findData(totp["digits"]))
        self.totp_period.setValue(totp["period"])

    def validate(self):
        return None

    def update_config(self, config):
        entry = dict(config.get(CONFIG_KEY)) if isinstance(config.get(CONFIG_KEY), dict) else {}
        entry["totp"] = {
            "algorithm": self.totp_algorithm.currentData(),
            "digits": self.totp_digits.currentData(),
            "period": self.totp_period.value(),
        }
        config[CONFIG_KEY] = entry


class QuickWorkbenchGestureSettings:
    def __init__(self, parent=None):
        self.widget = QtWidgets.QWidget(parent)
        layout = QtWidgets.QVBoxLayout(self.widget)

        top_row = QtWidgets.QHBoxLayout()
        self.enabled = QtWidgets.QCheckBox("启用全局鼠标手势（按住右键滑动触发）", self.widget)
        self.allow_diagonals = QtWidgets.QCheckBox("启用斜向手势 (↖ ↗ ↙ ↘)", self.widget)
        self.show_trail = QtWidgets.QCheckBox("显示轨迹线", self.widget)
        self.show_label = QtWidgets.QCheckBox("显示动作浮层提示", self.widget)
        top_row.addWidget(self.enabled)
        top_row.addWidget(self.allow_diagonals)
        top_row.addWidget(self.show_trail)
        top_row.addWidget(self.show_label)
        top_row.addStretch()
        layout.addLayout(top_row)

        form = QtWidgets.QFormLayout()
        self.threshold = QtWidgets.QSpinBox(self.widget)
        self.threshold.setRange(10, 60)
        self.threshold.setSuffix(" px")
        self.threshold.setToolTip("按住右键移动超过该距离后才进入手势模式，小于该距离自动还原普通右键点击。")
        self.excluded_apps = QtWidgets.QLineEdit(self.widget)
        self.excluded_apps.setPlaceholderText("例如：Resolve.exe, Photoshop.exe, Blender.exe（英文逗号分隔）")
        form.addRow("触发灵敏度阈值：", self.threshold)
        form.addRow("忽略的软件进程：", self.excluded_apps)
        layout.addLayout(form)

        self.tabs = QtWidgets.QTabWidget(self.widget)
        layout.addWidget(self.tabs, 1)

        # --- Tab 1: 8-Direction Mouse Gestures ---
        dir_tab = QtWidgets.QWidget(self.tabs)
        dir_layout = QtWidgets.QVBoxLayout(dir_tab)

        self.table = QtWidgets.QTableWidget(0, 4, dir_tab)
        self.table.setHorizontalHeaderLabels(["启用", "手势方向（双击录制）", "执行动作", "自定义快捷键"])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)
        self.table.setMinimumHeight(210)
        dir_layout.addWidget(self.table, 1)

        btn_row = QtWidgets.QHBoxLayout()
        add_btn = QtWidgets.QPushButton("＋ 录制 / 新增手势…", dir_tab)
        edit_btn = QtWidgets.QPushButton("编辑选中…", dir_tab)
        del_btn = QtWidgets.QPushButton("删除选中", dir_tab)
        reset_btn = QtWidgets.QPushButton("恢复默认手势", dir_tab)
        add_btn.clicked.connect(self._add_rule_via_dialog)
        edit_btn.clicked.connect(self._edit_selected_row)
        del_btn.clicked.connect(self._remove_selected_row)
        reset_btn.clicked.connect(self._restore_defaults)
        btn_row.addWidget(add_btn)
        btn_row.addWidget(edit_btn)
        btn_row.addWidget(del_btn)
        btn_row.addStretch()
        btn_row.addWidget(reset_btn)
        dir_layout.addLayout(btn_row)

        note = WrappedHint(
            "点击「＋ 录制 / 新增手势…」或双击表格中的任意手势，即可打开手势画板直接按住左键画出手势或点选 8 方向箭头。"
            "预设已对齐 WGestures 经典默认手势（↗ 最大化、↙ 最小化、↘ 显示桌面、↑→↑ 窗口置顶、↓← 关闭窗口、→↓→ 切换窗口等）。",
            dir_tab,
        )
        note.setWordWrap(True)
        dir_layout.addWidget(note)
        self.tabs.addTab(dir_tab, "方向手势 (8 方向)")

        # --- Tab 2: Multi-stroke Text Gestures ---
        text_tab = QtWidgets.QWidget(self.tabs)
        text_layout = QtWidgets.QVBoxLayout(text_tab)

        self.text_enabled = QtWidgets.QCheckBox("启用文字手势（在窗口上写出文字或符号触发对应动作）", text_tab)
        text_layout.addWidget(self.text_enabled)

        text_form = QtWidgets.QFormLayout()
        self.text_modifier = QtWidgets.QComboBox(text_tab)
        for label, code in TRIGGER_MODIFIER_CHOICES:
            self.text_modifier.addItem(label, code)
        self.text_timeout = QtWidgets.QSpinBox(text_tab)
        self.text_timeout.setRange(250, 2000)
        self.text_timeout.setSingleStep(50)
        self.text_timeout.setSuffix(" ms")
        self.text_timeout.setToolTip(
            "写完一笔后等待下一笔的时间。如果书写节奏偏慢可调大（如 900~1200 ms），超时后自动识别并触发。"
        )
        text_form.addRow("第一笔触发方式：", self.text_modifier)
        text_form.addRow("多笔等待间隔：", self.text_timeout)
        text_layout.addLayout(text_form)

        self.text_table = QtWidgets.QTableWidget(0, 5, text_tab)
        self.text_table.setHorizontalHeaderLabels(["启用", "字符名称（双击录制）", "笔画", "执行动作", "自定义快捷键"])
        t_header = self.text_table.horizontalHeader()
        t_header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        t_header.setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.Stretch)
        t_header.setSectionResizeMode(4, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.text_table.verticalHeader().setVisible(False)
        self.text_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.text_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.text_table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.text_table.cellDoubleClicked.connect(self._on_text_cell_double_clicked)
        self.text_table.setMinimumHeight(180)
        text_layout.addWidget(self.text_table, 1)

        text_btn_row = QtWidgets.QHBoxLayout()
        t_add_btn = QtWidgets.QPushButton("＋ 录制新文字手势…", text_tab)
        t_edit_btn = QtWidgets.QPushButton("编辑选中…", text_tab)
        t_del_btn = QtWidgets.QPushButton("删除选中", text_tab)
        t_reset_btn = QtWidgets.QPushButton("恢复默认文字手势", text_tab)
        t_add_btn.clicked.connect(self._add_text_template_via_dialog)
        t_edit_btn.clicked.connect(self._edit_selected_text_row)
        t_del_btn.clicked.connect(self._remove_selected_text_row)
        t_reset_btn.clicked.connect(self._restore_default_text_templates)
        text_btn_row.addWidget(t_add_btn)
        text_btn_row.addWidget(t_edit_btn)
        text_btn_row.addWidget(t_del_btn)
        text_btn_row.addStretch()
        text_btn_row.addWidget(t_reset_btn)
        text_layout.addLayout(text_btn_row)

        text_note = WrappedHint(
            "使用方法：第一笔按住触发键（默认 Ctrl）+ 鼠标右键写出，松开后在「多笔等待间隔」内直接按住右键续写后续笔画。"
            "停笔超时后，轨迹会缩小飞向悬浮球并触发燃烧消散动效；若识别结果接近，会在悬浮球旁弹出候选操作列表供手动点击或取消。按 Esc 或左键可随时取消。",
            text_tab,
        )
        text_note.setWordWrap(True)
        text_layout.addWidget(text_note)
        self.tabs.addTab(text_tab, "文字手势 (多笔画)")

        self.load_config({})

    def _append_rule_row(self, rule):
        row = self.table.rowCount()
        self.table.insertRow(row)

        chk_box = QtWidgets.QCheckBox(self.table)
        chk_box.setChecked(bool(rule.get("enabled", True)))
        chk_wrap = QtWidgets.QWidget(self.table)
        chk_lay = QtWidgets.QHBoxLayout(chk_wrap)
        chk_lay.setContentsMargins(6, 0, 6, 0)
        chk_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        chk_lay.addWidget(chk_box)
        self.table.setCellWidget(row, 0, chk_wrap)

        code = normalize_gesture_code(rule.get("gesture"))
        arrows = format_gesture_arrows(code)
        code_item = QtWidgets.QTableWidgetItem(arrows if arrows else "")
        code_item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        code_item.setToolTip("双击打开手势录制画板修改方向")
        self.table.setItem(row, 1, code_item)

        combo = QtWidgets.QComboBox(self.table)
        for action_id, label, category in GESTURE_ACTIONS:
            combo.addItem(f"[{category}] {label}", action_id)
        idx = combo.findData(rule.get("action", "window_toggle_topmost"))
        if idx >= 0:
            combo.setCurrentIndex(idx)
        self.table.setCellWidget(row, 2, combo)

        sc_edit = QtWidgets.QLineEdit(self.table)
        sc_edit.setPlaceholderText("如 Ctrl+Shift+S")
        sc_edit.setText(str(rule.get("shortcut") or ""))
        sc_edit.setEnabled(combo.currentData() == "custom_shortcut")
        combo.currentIndexChanged.connect(lambda _i, c=combo, e=sc_edit: e.setEnabled(c.currentData() == "custom_shortcut"))
        self.table.setCellWidget(row, 3, sc_edit)
        return row

    def _row_rule(self, row):
        chk_wrap = self.table.cellWidget(row, 0)
        chk = chk_wrap.findChild(QtWidgets.QCheckBox) if chk_wrap else None
        item = self.table.item(row, 1)
        combo = self.table.cellWidget(row, 2)
        sc_edit = self.table.cellWidget(row, 3)
        return {
            "gesture": normalize_gesture_code(item.text() if item else ""),
            "action": combo.currentData() if combo else "window_toggle_topmost",
            "shortcut": sc_edit.text().strip() if sc_edit else "",
            "enabled": bool(chk.isChecked()) if chk else True,
        }

    def _existing_codes(self, *, exclude_row=-1):
        codes = set()
        for r in range(self.table.rowCount()):
            if r == exclude_row:
                continue
            item = self.table.item(r, 1)
            code = normalize_gesture_code(item.text() if item else "")
            if code:
                codes.add(code)
        return codes

    def _add_rule_via_dialog(self):
        dialog = GestureRuleDialog(
            existing_codes=self._existing_codes(),
            allow_diagonals=self.allow_diagonals.isChecked(),
            threshold=self.threshold.value(),
            parent=self.widget,
        )
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted and dialog.rule():
            row = self._append_rule_row(dialog.rule())
            self.table.selectRow(row)
            self.table.scrollToItem(self.table.item(row, 1))

    def _edit_row(self, row):
        if row < 0 or row >= self.table.rowCount():
            return
        dialog = GestureRuleDialog(
            rule=self._row_rule(row),
            existing_codes=self._existing_codes(exclude_row=row),
            allow_diagonals=self.allow_diagonals.isChecked(),
            threshold=self.threshold.value(),
            parent=self.widget,
        )
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted and dialog.rule():
            updated = dialog.rule()
            chk_wrap = self.table.cellWidget(row, 0)
            chk = chk_wrap.findChild(QtWidgets.QCheckBox) if chk_wrap else None
            if chk is not None:
                chk.setChecked(updated["enabled"])
            item = self.table.item(row, 1)
            if item is not None:
                item.setText(format_gesture_arrows(updated["gesture"]))
            combo = self.table.cellWidget(row, 2)
            if combo is not None:
                idx = combo.findData(updated["action"])
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            sc_edit = self.table.cellWidget(row, 3)
            if sc_edit is not None:
                sc_edit.setText(updated["shortcut"])
                sc_edit.setEnabled(updated["action"] == "custom_shortcut")

    def _edit_selected_row(self):
        self._edit_row(self.table.currentRow())

    def _on_cell_double_clicked(self, row, _column):
        self._edit_row(row)

    def _remove_selected_row(self):
        row = self.table.currentRow()
        if row >= 0:
            self.table.removeRow(row)

    def _restore_defaults(self):
        self._populate(default_gesture_settings())

    # --- Text gesture table helpers ---

    def _append_text_row(self, tpl):
        row = self.text_table.rowCount()
        self.text_table.insertRow(row)

        chk_box = QtWidgets.QCheckBox(self.text_table)
        chk_box.setChecked(bool(tpl.get("enabled", True)))
        chk_wrap = QtWidgets.QWidget(self.text_table)
        chk_lay = QtWidgets.QHBoxLayout(chk_wrap)
        chk_lay.setContentsMargins(6, 0, 6, 0)
        chk_lay.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        chk_lay.addWidget(chk_box)
        self.text_table.setCellWidget(row, 0, chk_wrap)

        strokes = tpl.get("strokes") or []
        name_item = QtWidgets.QTableWidgetItem(str(tpl.get("name") or ""))
        name_item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        name_item.setData(QtCore.Qt.ItemDataRole.UserRole, strokes)
        name_item.setToolTip("双击打开文字手势画板重新录制笔画")
        self.text_table.setItem(row, 1, name_item)

        stroke_item = QtWidgets.QTableWidgetItem(f"{len(strokes)} 笔")
        stroke_item.setTextAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.text_table.setItem(row, 2, stroke_item)

        combo = QtWidgets.QComboBox(self.text_table)
        for action_id, label, category in GESTURE_ACTIONS:
            combo.addItem(f"[{category}] {label}", action_id)
        idx = combo.findData(tpl.get("action", "window_toggle_topmost"))
        if idx >= 0:
            combo.setCurrentIndex(idx)
        self.text_table.setCellWidget(row, 3, combo)

        sc_edit = QtWidgets.QLineEdit(self.text_table)
        sc_edit.setPlaceholderText("如 Ctrl+Shift+S")
        sc_edit.setText(str(tpl.get("shortcut") or ""))
        sc_edit.setEnabled(combo.currentData() == "custom_shortcut")
        combo.currentIndexChanged.connect(lambda _i, c=combo, e=sc_edit: e.setEnabled(c.currentData() == "custom_shortcut"))
        self.text_table.setCellWidget(row, 4, sc_edit)
        return row

    def _text_row_template(self, row):
        chk_wrap = self.text_table.cellWidget(row, 0)
        chk = chk_wrap.findChild(QtWidgets.QCheckBox) if chk_wrap else None
        name_item = self.text_table.item(row, 1)
        combo = self.text_table.cellWidget(row, 3)
        sc_edit = self.text_table.cellWidget(row, 4)
        return {
            "name": name_item.text().strip() if name_item else "",
            "strokes": (name_item.data(QtCore.Qt.ItemDataRole.UserRole) or []) if name_item else [],
            "action": combo.currentData() if combo else "window_toggle_topmost",
            "shortcut": sc_edit.text().strip() if sc_edit else "",
            "enabled": bool(chk.isChecked()) if chk else True,
        }

    def _existing_text_names(self, *, exclude_row=-1):
        names = set()
        for r in range(self.text_table.rowCount()):
            if r == exclude_row:
                continue
            item = self.text_table.item(r, 1)
            name = item.text().strip() if item else ""
            if name:
                names.add(name)
        return names

    def _add_text_template_via_dialog(self):
        dialog = TextGestureDialog(
            existing_names=self._existing_text_names(),
            parent=self.widget,
        )
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted and dialog.template():
            row = self._append_text_row(dialog.template())
            self.text_table.selectRow(row)
            self.text_table.scrollToItem(self.text_table.item(row, 1))

    def _edit_text_row(self, row):
        if row < 0 or row >= self.text_table.rowCount():
            return
        dialog = TextGestureDialog(
            template=self._text_row_template(row),
            existing_names=self._existing_text_names(exclude_row=row),
            parent=self.widget,
        )
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted and dialog.template():
            updated = dialog.template()
            chk_wrap = self.text_table.cellWidget(row, 0)
            chk = chk_wrap.findChild(QtWidgets.QCheckBox) if chk_wrap else None
            if chk is not None:
                chk.setChecked(updated["enabled"])
            name_item = self.text_table.item(row, 1)
            if name_item is not None:
                name_item.setText(updated["name"])
                name_item.setData(QtCore.Qt.ItemDataRole.UserRole, updated["strokes"])
            stroke_item = self.text_table.item(row, 2)
            if stroke_item is not None:
                stroke_item.setText(f"{len(updated['strokes'])} 笔")
            combo = self.text_table.cellWidget(row, 3)
            if combo is not None:
                idx = combo.findData(updated["action"])
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            sc_edit = self.text_table.cellWidget(row, 4)
            if sc_edit is not None:
                sc_edit.setText(updated["shortcut"])
                sc_edit.setEnabled(updated["action"] == "custom_shortcut")

    def _edit_selected_text_row(self):
        self._edit_text_row(self.text_table.currentRow())

    def _on_text_cell_double_clicked(self, row, _column):
        self._edit_text_row(row)

    def _remove_selected_text_row(self):
        row = self.text_table.currentRow()
        if row >= 0:
            self.text_table.removeRow(row)

    def _populate_text_gestures(self, tg):
        tg = normalize_text_gesture_settings(tg)
        self.text_enabled.setChecked(tg["enabled"])
        idx = self.text_modifier.findData(tg["trigger_modifier"])
        if idx >= 0:
            self.text_modifier.setCurrentIndex(idx)
        self.text_timeout.setValue(tg["stroke_timeout_ms"])
        self.text_table.setRowCount(0)
        for tpl in tg["templates"]:
            self._append_text_row(tpl)

    def _restore_default_text_templates(self):
        self._populate_text_gestures(default_text_gesture_settings())

    def _populate(self, mg):
        self.enabled.setChecked(mg["enabled"])
        self.allow_diagonals.setChecked(mg["allow_diagonals"])
        self.show_trail.setChecked(mg["show_trail"])
        self.show_label.setChecked(mg["show_label"])
        self.threshold.setValue(mg["threshold"])
        self.excluded_apps.setText(", ".join(mg["excluded_apps"]))
        self.table.setRowCount(0)
        for rule in mg["rules"]:
            self._append_rule_row(rule)
        self._populate_text_gestures(mg.get("text_gestures"))

    def load_config(self, config):
        self._populate(_settings(config)["mouse_gestures"])

    def _collect_rules(self):
        rules = []
        seen = set()
        for row in range(self.table.rowCount()):
            chk_wrap = self.table.cellWidget(row, 0)
            chk = chk_wrap.findChild(QtWidgets.QCheckBox) if chk_wrap else None
            item = self.table.item(row, 1)
            combo = self.table.cellWidget(row, 2)
            sc_edit = self.table.cellWidget(row, 3)
            raw_code = item.text() if item else ""
            code = normalize_gesture_code(raw_code)
            if not code:
                continue
            if code in seen:
                raise ValueError(f"手势方向 {format_gesture_arrows(code)} 重复配置，请保留一条。")
            seen.add(code)
            action_id = combo.currentData() if combo else "window_toggle_topmost"
            shortcut = sc_edit.text().strip() if sc_edit else ""
            if action_id == "custom_shortcut" and not shortcut:
                raise ValueError(f"手势 {format_gesture_arrows(code)} 选择了自定义快捷键，但未填写按键组合。")
            rules.append({
                "gesture": code,
                "action": action_id,
                "shortcut": shortcut,
                "enabled": bool(chk.isChecked()) if chk else True,
            })
        return rules

    def _collect_text_templates(self):
        templates = []
        seen = set()
        for row in range(self.text_table.rowCount()):
            tpl = self._text_row_template(row)
            name = tpl["name"]
            if not name or not tpl["strokes"]:
                continue
            if name in seen:
                raise ValueError(f"文字手势「{name}」重复配置，请保留一条。")
            seen.add(name)
            if tpl["action"] == "custom_shortcut" and not tpl["shortcut"]:
                raise ValueError(f"文字手势「{name}」选择了自定义快捷键，但未填写按键组合。")
            templates.append(tpl)
        return templates

    def validate(self):
        self._collect_rules()
        self._collect_text_templates()

    def update_config(self, config):
        rules = self._collect_rules()
        text_templates = self._collect_text_templates()
        excluded = [part.strip() for part in self.excluded_apps.text().split(",") if part.strip()]
        entry = dict(config.get(CONFIG_KEY)) if isinstance(config.get(CONFIG_KEY), dict) else {}
        entry["mouse_gestures"] = normalize_gesture_settings({
            "enabled": self.enabled.isChecked(),
            "allow_diagonals": self.allow_diagonals.isChecked(),
            "threshold": self.threshold.value(),
            "show_trail": self.show_trail.isChecked(),
            "show_label": self.show_label.isChecked(),
            "excluded_apps": excluded,
            "rules": rules,
            "text_gestures": {
                "enabled": self.text_enabled.isChecked(),
                "trigger_modifier": self.text_modifier.currentData() or "ctrl",
                "stroke_timeout_ms": self.text_timeout.value(),
                "templates": text_templates,
            },
        })
        config[CONFIG_KEY] = entry


class QuickWorkbenchPlugin:
    plugin_id = "quick_workbench"
    display_name = "快捷工作台"
    version = "1.4"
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
        self._qr_dialog = None
        self._totp_dialog = None
        self._qr_popover = None
        self._totp_popover = None
        self._otp_clipboard = None
        self._companion_mode = self._should_use_companion()
        self._companion_visible = False
        self._ipc_server = None
        self._quit_companion_on_stop = False
        self._progress_sync_timer = None
        self._progress_connected = False
        self._favorites = GalaxyFavoritesStore()
        self._galaxy_overlay = None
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
            "qr_scan", "识别二维码", "在本地识别图片中的二维码并复制原文；TOTP 二维码将直接打开临时验证码。",
            IMAGE_EXTENSIONS, run_qr_scan, "识别二维码", glyph="image", kind="cpu",
        ))
        self.register_operation(FileOperation(
            "video_first_frame", "提取首帧", "将视频的第一帧另存为 PNG，原视频不变。",
            VIDEO_EXTENSIONS, run_video_first_frames, "保存首帧", glyph="image",
        ))
        self.register_operation(FileOperation(
            "webm_to_mov", "转换为 MOV", "为达芬奇另存无损 MOV，保留透明通道和音轨，原 WebM 不变。",
            WEBM_EXTENSIONS, run_webm_to_mov, "转换为 MOV", glyph="image",
        ))
        self.register_operation(FileOperation(
            "wrap_files", "封装文件", "在原位置为每个文件新建同名文件夹并移入；不覆盖已有文件夹。",
            None, run_file_wrap, "封装到同名文件夹", kind="io",
        ))
        self.register_operation(FileOperation(
            "dedupe_files", "文件去重", "按大小与首尾哈希初筛并逐字节完整比对，保留首个文件；重复文件默认移入回收站，可在设置中开启永久删除。",
            None, run_file_dedupe, "删除重复文件", glyph="dedupe", kind="io", min_files=2,
        ))
        self.register_operation(FileOperation(
            "galaxy_favorite", "收藏到银河", "将文件、文件夹、快捷方式或网址收藏到银河系轨道。",
            None, None, "收藏到银河",
            (("内轨 · 核心", {"orbit": 0}), ("中轨 · 工具", {"orbit": 1}), ("外轨 · 灵感", {"orbit": 2})),
            glyph="star", kind="io",
        ))

    def register_operation(self, operation):
        if not operation.key or operation.key in self.operations:
            raise ValueError("快捷工作台操作 ID 为空或重复。")
        self.operations[operation.key] = operation

    @staticmethod
    def _should_use_companion():
        if os.environ.get("QUICK_WORKBENCH_INPROCESS") == "1":
            return False
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return False
        if getattr(sys, "frozen", False):
            return True
        entry = Path(sys.argv[0]).name.lower() if sys.argv and sys.argv[0] else ""
        return entry == "main.py"

    def _is_ball_visible(self):
        if self._companion_mode:
            return self._companion_visible
        return bool(self.window and self.window.isVisible())

    def register(self, context):
        self.context = context
        context.register_command(PluginCommand(
            "toggle_ball", "快捷工作台 · 悬浮球", lambda _rows, checked: self.set_visible(checked),
            frozenset({MAIN_MENU, TOOLS_MENU}), submenu="快捷工作台", tooltip="拖入文件，选择对应的快捷功能", order=95,
            checkable=True, checked=self._is_ball_visible,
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
        context.register_command(PluginCommand(
            "qr_panel", "二维码生成面板…", lambda _rows: self.open_qr_panel(),
            frozenset({MAIN_MENU, TOOLS_MENU}), submenu="快捷工作台",
            tooltip="打开二维码识别与生成面板，默认沿用快捷工作台设置中的生成参数。", order=98,
        ))
        context.register_command(PluginCommand(
            "totp_tool", "临时 TOTP 验证码…", lambda _rows: self.open_totp_dialog(),
            frozenset({MAIN_MENU, TOOLS_MENU}), submenu="快捷工作台",
            tooltip="打开临时 TOTP 验证码窗口（不保存密钥，关闭即清空）。", order=99,
        ))
        context.register_settings_page(PluginSettingsPage(
            "settings", "常规与悬浮球",
            lambda parent: QuickWorkbenchSettings(parent, locked_count=lambda: sum(item.locked for item in self.clipboard_items())),
            order=221,
        ))
        context.register_settings_page(PluginSettingsPage(
            "qr", "二维码生成",
            lambda parent: QuickWorkbenchQRSettings(parent),
            order=222,
        ))
        context.register_settings_page(PluginSettingsPage(
            "totp", "临时 TOTP 验证码",
            lambda parent: QuickWorkbenchTotpSettings(parent),
            order=223,
        ))
        context.register_settings_page(PluginSettingsPage(
            "mouse_gestures", "鼠标手势",
            lambda parent: QuickWorkbenchGestureSettings(parent),
            order=224,
        ))

    def start(self):
        self.apply_settings(self.context.load_config())
        if self.clips is None:
            self.clips = ClipboardCollection(self.context, self._clips_changed)
            self.clips.configure(self.settings["clipboard_limit"], self.settings["clipboard_persist_unlocked"], initial=True)
        self._read_floating_state()
        self._read_route_history()
        self._read_favorites()
        mode = self.settings["startup_mode"]
        visible = self._floating.get("visible", self.settings["show_at_start"]) if mode == "remember" else mode == "show"
        if self._companion_mode:
            try:
                self.locate_hotkey = normalize_hotkey_sequence(self.settings[HOTKEY_KEY])
            except ValueError:
                self.locate_hotkey = DEFAULT_QUICK_WORKBENCH_HOTKEY
            if self._start_companion_host(visible=visible):
                return
            self._companion_mode = False
        if self.hotkey_manager is None:
            self.hotkey_manager = GlobalHotkeyManager(hotkey_id=QUICK_WORKBENCH_HOTKEY_ID)
            self.hotkey_manager.activated.connect(self.locate_ball)
            try:
                self.locate_hotkey = normalize_hotkey_sequence(self.settings[HOTKEY_KEY])
            except ValueError:
                self.locate_hotkey = DEFAULT_QUICK_WORKBENCH_HOTKEY
            self._register_hotkey(self.locate_hotkey)
        self.set_visible(visible, remember=False)

    def _host_launch_cmd(self):
        if getattr(sys, "frozen", False):
            return [sys.executable]
        return [sys.executable, str(Path(APP_ROOT) / "main.py")]

    def _start_companion_host(self, *, visible=True):
        pipe_name = workbench_pipe_name(APP_ROOT)
        server = WorkbenchHostServer(pipe_name)
        if not server.start():
            self.context.log("快捷工作台：本地 IPC 启动失败，将回退到进程内悬浮球。")
            return False
        self._ipc_server = server
        server.client_connected.connect(self._on_companion_connected)
        server.client_disconnected.connect(self._on_companion_disconnected)
        server.message_received.connect(self._on_ipc_message)
        self._setup_progress_sync()
        self._companion_visible = bool(visible)
        self.context.update_command("toggle_ball", checked=self._companion_visible)
        if self.clips is not None:
            self.clips.listen(False)
        self._spawn_companion(visible=self._companion_visible)
        return True

    def _spawn_companion(self, *, visible=True, locate=False):
        pipe_name = workbench_pipe_name(APP_ROOT)
        launch_cmd = self._host_launch_cmd()
        cmd = list(launch_cmd) + [
            "--workbench-companion",
            "--pipe", pipe_name,
            "--host-pid", str(os.getpid()),
            "--launch-cmd", json.dumps(launch_cmd, ensure_ascii=False),
            "--visible", "1" if visible else "0",
        ]
        anchor = self._floating.get("anchor")
        if isinstance(anchor, list) and len(anchor) == 2:
            cmd.extend(["--anchor", f"{anchor[0]},{anchor[1]}"])
        if locate:
            cmd.append("--locate")
        base_kwargs = {
            "cwd": str(APP_ROOT),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            detached = 0x00000200 | 0x00000008  # CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
            breakaway = detached | 0x01000000   # CREATE_BREAKAWAY_FROM_JOB
            try:
                subprocess.Popen(cmd, creationflags=breakaway, **base_kwargs)
                return
            except OSError:
                pass
            try:
                subprocess.Popen(cmd, creationflags=detached, **base_kwargs)
            except Exception as error:
                self.context.log(f"快捷工作台：启动独立悬浮球进程失败：{error}")
        else:
            try:
                subprocess.Popen(cmd, start_new_session=True, **base_kwargs)
            except Exception as error:
                self.context.log(f"快捷工作台：启动独立悬浮球进程失败：{error}")

    def _setup_progress_sync(self):
        bg = getattr(self.context, "background_tasks", None)
        if bg is None:
            return
        if self._progress_sync_timer is None:
            self._progress_sync_timer = QtCore.QTimer()
            self._progress_sync_timer.setSingleShot(True)
            self._progress_sync_timer.setInterval(90)
            self._progress_sync_timer.timeout.connect(self._push_progress_sync)
        if not self._progress_connected:
            bg.changed.connect(self._schedule_progress_sync)
            self._progress_connected = True

    def _schedule_progress_sync(self, _task_id=None):
        if self._progress_sync_timer is not None and not self._progress_sync_timer.isActive():
            self._progress_sync_timer.start()

    def _current_progress_payload(self):
        bg = getattr(self.context, "background_tasks", None)
        if bg is None:
            return serialize_indicator(task_indicator(()))
        return serialize_indicator(task_indicator(bg.active_progress()))

    def _push_progress_sync(self):
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "progress_sync", "progress": self._current_progress_payload()})

    def _on_companion_connected(self):
        self._send_full_state()

    def _on_companion_disconnected(self):
        pass

    def _send_full_state(self):
        if self._ipc_server is None or not self._ipc_server.has_client():
            return
        self._ipc_server.send({
            "type": "state_sync",
            "host_pid": os.getpid(),
            "launch_cmd": self._host_launch_cmd(),
            "settings": self.settings,
            "operations": serialize_operations(self.operations),
            "floating": dict(self._floating),
            "visible": self._companion_visible,
            "clips": [serialize_clip(item) for item in self.clipboard_items()],
            "favorites": self._favorites.to_rows(),
            "route_history": self.history.rows(),
            "progress": self._current_progress_payload(),
        })

    def _raise_main_window(self):
        parent = getattr(self.context, "parent_widget", None)
        if parent is None:
            return
        if parent.isMinimized():
            parent.showNormal()
        else:
            parent.show()
        parent.raise_()
        parent.activateWindow()

    def _close_main_window(self):
        parent = getattr(self.context, "parent_widget", None)
        if parent is not None:
            parent.close()
        else:
            QtWidgets.QApplication.quit()

    def _on_ipc_message(self, msg):
        msg_type = msg.get("type")
        if msg_type == "ping":
            if self._ipc_server is not None:
                self._ipc_server.send({"type": "pong", "ts": msg.get("ts")})
        elif msg_type == "hello":
            self._send_full_state()
        elif msg_type == "save_anchor":
            anchor = msg.get("anchor")
            if isinstance(anchor, list) and len(anchor) == 2:
                self.remember_anchor(QtCore.QPoint(int(anchor[0]), int(anchor[1])))
        elif msg_type == "set_visible":
            visible = bool(msg.get("visible"))
            self._companion_visible = visible
            self._floating["visible"] = visible
            self._save_floating()
            self.context.update_command("toggle_ball", checked=visible)
        elif msg_type == "set_satellite_effects":
            self.set_satellite_effects(bool(msg.get("enabled", True)))
        elif msg_type == "set_satellite_effects_speed":
            self.set_satellite_effects_speed(msg.get("speed", 1.0))
        elif msg_type == "favorite_action":
            self.favorite_action(
                msg.get("action"),
                item_id=msg.get("item_id"),
                target=msg.get("target"),
                orbit=msg.get("orbit", 0),
                slot=msg.get("slot"),
                name=msg.get("name"),
                args=msg.get("args", ""),
                icon_path=msg.get("icon_path", ""),
                app_id=msg.get("app_id", ""),
            )
        elif msg_type == "clipboard_action":
            self.clipboard_action(msg.get("operation"), msg.get("key"))
        elif msg_type == "clip_captured":
            clip = deserialize_clip(msg.get("clip"))
            if clip is not None and self.clips is not None:
                if self.clips.history.add(clip):
                    self.clips.updated()
        elif msg_type == "start_operation":
            self.start_operation(msg.get("key"), msg.get("files") or (), int(msg.get("choice", 0)))
        elif msg_type == "open_qr_panel":
            self._raise_main_window()
            self.open_qr_panel(msg.get("initial_text"), tab=int(msg.get("tab", 1)))
        elif msg_type == "open_totp_dialog":
            self._raise_main_window()
            self.open_totp_dialog()
        elif msg_type == "raise_main":
            self._raise_main_window()
        elif msg_type == "request_restart":
            if self._ipc_server is not None:
                self._ipc_server.send({"type": "host_restarting"})
            QtCore.QTimer.singleShot(60, self._close_main_window)
        elif msg_type == "request_quit_all":
            self._quit_companion_on_stop = True
            QtCore.QTimer.singleShot(30, self._close_main_window)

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

    def _read_favorites(self):
        try:
            rows = self.context.storage.file(FAVORITES_FILE).read_json()
            self._favorites = GalaxyFavoritesStore(rows if isinstance(rows, list) else [])
        except FileNotFoundError:
            self._favorites = GalaxyFavoritesStore()
        except (OSError, RuntimeError, ValueError):
            self._favorites = GalaxyFavoritesStore()
            self.context.log("快捷工作台：银河收藏夹记录暂不可读。")

    def _save_favorites(self):
        rows = self._favorites.to_rows()
        try:
            if getattr(self, "context", None) is not None and hasattr(self.context, "storage"):
                self.context.storage.file(FAVORITES_FILE).write_json(rows)
        except (OSError, RuntimeError, ValueError) as error:
            if getattr(self, "context", None) is not None:
                self.context.log(f"快捷工作台：无法保存银河收藏夹。{error}")
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "favorites_sync", "favorites": rows})
        if self._galaxy_overlay is not None and self._galaxy_overlay.isVisible():
            self._galaxy_overlay.refresh_favorites()

    def favorites_store(self):
        return self._favorites

    def favorite_action(self, action, *, item_id=None, target=None, orbit=0, slot=None, name=None, args="", icon_path="", app_id=""):
        changed = False
        if action == "add" and target:
            item, changed = self._favorites.add_target(
                target, orbit=orbit, slot=slot, name=name, args=args, icon_path=icon_path, app_id=app_id
            )
            changed = changed or (item is not None)
        elif action == "move" and item_id:
            changed = self._favorites.move_item(item_id, orbit, slot=slot)
        elif action == "rename" and item_id:
            changed = self._favorites.rename_item(item_id, name)
        elif action == "remove" and item_id:
            changed = self._favorites.remove_item(item_id)
        if changed:
            self._save_favorites()
        return changed

    def toggle_galaxy_overlay(self, anchor=None):
        from .galaxy_ui import GalaxyOverlay
        if self._galaxy_overlay is None:
            self._galaxy_overlay = GalaxyOverlay(self)
        if self._galaxy_overlay.isVisible():
            self._galaxy_overlay.close_galaxy()
            return
        origin = anchor if anchor is not None else (self.window.anchor if self.window is not None else None)
        self._galaxy_overlay.open_from_anchor(origin)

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
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "route_history_sync", "rows": self.history.rows()})

    def set_satellite_effects(self, enabled):
        enabled = bool(enabled)
        self.settings["satellite_effects"] = enabled
        if self.window is not None and hasattr(self.window, "set_satellite_effects"):
            self.window.set_satellite_effects(enabled)
        try:
            if self.context is not None and hasattr(self.context, "config"):
                cfg = self.context.config.get(CONFIG_KEY)
                entry = dict(cfg) if isinstance(cfg, dict) else {}
                entry["satellite_effects"] = enabled
                self.context.config[CONFIG_KEY] = entry
                if hasattr(self.context, "save_config"):
                    self.context.save_config()
        except Exception:
            pass
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "settings_sync", "settings": self.settings})

    def set_satellite_effects_speed(self, speed):
        try:
            val = max(0.25, min(2.0, float(speed)))
        except (TypeError, ValueError):
            val = 1.0
        self.settings["satellite_effects_speed"] = val
        if self.window is not None and hasattr(self.window, "set_satellite_effects_speed"):
            self.window.set_satellite_effects_speed(val)
        try:
            if self.context is not None and hasattr(self.context, "config"):
                cfg = self.context.config.get(CONFIG_KEY)
                entry = dict(cfg) if isinstance(cfg, dict) else {}
                entry["satellite_effects_speed"] = val
                self.context.config[CONFIG_KEY] = entry
                if hasattr(self.context, "save_config"):
                    self.context.save_config()
        except Exception:
            pass
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "settings_sync", "settings": self.settings})

    def apply_settings(self, config):
        self.settings = _settings(config)
        if self.window is not None:
            self.window.set_ball_size(self.settings["ball_size"])
            if hasattr(self.window, "set_satellite_effects"):
                self.window.set_satellite_effects(self.settings["satellite_effects"])
            if hasattr(self.window, "set_satellite_effects_speed"):
                self.window.set_satellite_effects_speed(self.settings["satellite_effects_speed"])
        if self.clips is not None:
            self.clips.configure(self.settings["clipboard_limit"], self.settings["clipboard_persist_unlocked"])
            if not self._companion_mode:
                self.clips.listen(bool(self.window and self.window.isVisible() and self.settings["clipboard_capture"]))
        shortcut = self.settings[HOTKEY_KEY]
        if self._companion_mode:
            try:
                self.locate_hotkey = normalize_hotkey_sequence(shortcut)
            except ValueError:
                pass
            if self._ipc_server is not None and self._ipc_server.has_client():
                self._ipc_server.send({"type": "settings_sync", "settings": self.settings})
            return True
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
        if self.hotkey_manager is not None or self._companion_mode:
            value = config.get(CONFIG_KEY)
            config[CONFIG_KEY] = {**(value if isinstance(value, dict) else {}), HOTKEY_KEY: self.locate_hotkey}

    def locate_ball(self):
        self.set_visible(True, locate=True)

    def set_visible(self, visible, *, remember=True, locate=False):
        visible = bool(visible)
        if self._companion_mode and self._ipc_server is not None:
            self._companion_visible = visible
            if self._ipc_server.has_client():
                self._ipc_server.send({"type": "set_visible", "visible": visible, "locate": locate})
            elif visible:
                self._spawn_companion(visible=True, locate=locate)
            if remember:
                self._floating["visible"] = visible
                self._save_floating()
            self.context.update_command("toggle_ball", checked=visible)
            return
        if not visible:
            if self._qr_popover is not None:
                self._qr_popover.hide()
            if self._totp_popover is not None:
                self._totp_popover.close_and_clear()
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
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({
                "type": "clips_sync",
                "clips": [serialize_clip(item) for item in self.clipboard_items()],
            })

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

    def _ensure_otp_clipboard(self):
        if self._otp_clipboard is None:
            from app_plugins.builtin.temporary_totp.clipboard import OtpClipboard
            self._otp_clipboard = OtpClipboard()
        return self._otp_clipboard

    def _apply_qr_defaults_to_dialog(self, dialog):
        qr = self.settings["qr"]
        dialog.ecc.setCurrentIndex(dialog.ecc.findData(qr["ecc"]))
        dialog.mode.setCurrentIndex(dialog.mode.findData(qr["mode"]))
        dialog.version.setValue(qr["version"])
        dialog.scale.setValue(qr["scale"])
        dialog.border.setValue(qr["border"])
        dialog.foreground.setText(qr["foreground"])
        dialog.background.setText(qr["background"])

    def open_qr_panel(self, initial_text=None, *, tab=1):
        if self._qr_dialog is None:
            self._qr_dialog = create_workbench_qr_dialog(self.context, self.context.parent_widget)
        self._apply_qr_defaults_to_dialog(self._qr_dialog)
        self._qr_dialog.tabs.setCurrentIndex(tab)
        if initial_text is not None:
            self._qr_dialog.text.setPlainText(initial_text)
            if initial_text.strip():
                self._qr_dialog.make_code()
        self._qr_dialog.show()
        self._qr_dialog.raise_()
        self._qr_dialog.activateWindow()
        return self._qr_dialog

    def open_totp_dialog(self):
        if self._totp_dialog is None:
            self._totp_dialog = create_workbench_totp_dialog(self._ensure_otp_clipboard(), self.context.parent_widget)
        totp = self.settings["totp"]
        if self._totp_dialog.settings is None:
            self._totp_dialog.algorithm.setCurrentIndex(self._totp_dialog.algorithm.findData(totp["algorithm"]))
            self._totp_dialog.digits.setCurrentIndex(self._totp_dialog.digits.findData(totp["digits"]))
            self._totp_dialog.period.setValue(totp["period"])
        self._totp_dialog.show()
        self._totp_dialog.raise_()
        self._totp_dialog.activateWindow()
        return self._totp_dialog

    def _anchor_rect_and_area(self, anchor_rect=None):
        if anchor_rect is not None:
            rect = anchor_rect
        elif self.window is not None and self.window.orbit is not None:
            rect = self.window.orbit.ball
        else:
            center = QtGui.QCursor.pos()
            rect = QtCore.QRectF(center.x() - 36, center.y() - 36, 72, 72)
        screen = QtGui.QGuiApplication.screenAt(rect.center().toPoint()) or QtGui.QGuiApplication.primaryScreen()
        area = screen.availableGeometry() if screen else QtCore.QRect(0, 0, 1280, 720)
        return rect, area

    def show_qr_popover(self, text, anchor_rect=None):
        if not text or not text.strip():
            if self.window is not None:
                self.window.set_status("没有可用于生成二维码的文字。", brief="无文字可编码")
            return None
        if self._qr_popover is None:
            self._qr_popover = QuickQRPopover(lambda initial_text=None: self.open_qr_panel(initial_text, tab=1))
        rect, area = self._anchor_rect_and_area(anchor_rect)
        try:
            self._qr_popover.show_for_text(text, self.settings["qr"], rect, area)
        except ValueError as error:
            if self.window is not None:
                self.window.set_status(f"无法生成二维码：{error}", brief="生成失败")
            return None
        return self._qr_popover

    def show_clipboard_qr(self):
        clipboard = self.clips.clipboard if self.clips is not None else QtWidgets.QApplication.clipboard()
        return self.show_qr_popover(clipboard.text())

    def show_totp_popover(self, *, secret_text=None, auto_paste=True):
        if self._totp_popover is None:
            self._totp_popover = QuickTotpPopover(self._ensure_otp_clipboard(), self.open_totp_dialog)
        rect, area = self._anchor_rect_and_area()
        self._totp_popover.open_near(rect, area, self.settings["totp"], secret_text=secret_text, auto_paste=auto_paste)
        return self._totp_popover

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

    def _notify_ipc_rejected(self, message, brief="未开始"):
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "status", "message": message, "brief": brief})
            self._ipc_server.send({"type": "busy", "busy": self.handle is not None})

    def start_operation(self, key, files, choice):
        if key == "galaxy_favorite":
            operation = self.operations.get(key)
            paths = [path for path in files if path]
            if not operation or not paths:
                return False
            selected = operation.choices[choice][1] if (operation.choices and 0 <= choice < len(operation.choices)) else {}
            orbit = int(selected.get("orbit", 0))
            for p in paths:
                self._favorites.add_target(p, orbit=orbit)
            self._save_favorites()
            short = ORBIT_SPECS[max(0, min(len(ORBIT_SPECS) - 1, orbit))]["short"]
            msg = f"已将 {len(paths)} 项收藏到银河{short}，双击主球即可打开。"
            if self.window is not None:
                self.window.set_status(msg, brief=f"已收藏·{short}")
            if self._ipc_server is not None and self._ipc_server.has_client():
                self._ipc_server.send({"type": "status", "message": msg, "brief": f"已收藏·{short}"})
                self._ipc_server.send({"type": "busy", "busy": False})
            return True
        if self.handle is not None:
            self._notify_ipc_rejected("当前已有快捷工作台任务正在处理中，请稍候。", brief="正在处理中")
            return False
        if key not in self.operations:
            self._notify_ipc_rejected("未找到对应的操作项，请刷新快捷工作台。", brief="操作无效")
            return False
        operation = self.operations[key]
        paths = [path for path in files if operation.matches(path)]
        if len(paths) < operation.min_files:
            self._notify_ipc_rejected(f"符合条件的文件不足 {operation.min_files} 个，未开始。", brief="文件不足")
            return False
        selected = operation.choices[choice][1] if operation.choices else {}
        payload = {"files": paths, **selected}
        if key == "dedupe_files":
            payload["permanent_delete"] = bool(self.settings.get("dedupe_permanent_delete", False))
        try:
            self.handle = self.context.submit_background_task(
                title=f"快捷工作台 · {operation.title} · {len(paths)} 个文件",
                runner=operation.runner, payload=payload, kind=operation.kind,
                resources={directory_resource(parent) for parent in {Path(path).parent for path in paths}},
            )
        except (OSError, RuntimeError, ValueError) as error:
            if self.window is not None:
                self.window.set_status(f"未开始：{error}", brief="未开始")
            if self._ipc_server is not None and self._ipc_server.has_client():
                self._ipc_server.send({"type": "status", "message": f"未开始：{error}", "brief": "未开始"})
                self._ipc_server.send({"type": "busy", "busy": False})
            return False
        self._result_seen = False
        kind = file_kind(files, self._image_extensions)
        self._job_route = (kind, key, choice) if kind and self.settings["learn_routes"] else None
        self.handle.completed.connect(self._completed)
        self.handle.failed.connect(self._failed)
        self.handle.finished.connect(self._finished)
        if self.window is not None:
            self.window.set_busy(True)
            self.window.set_status(f"已交给后台处理 {len(paths)} 个文件…", brief="正在处理…")
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "busy", "busy": True})
            self._ipc_server.send({"type": "status", "message": f"已交给后台处理 {len(paths)} 个文件…", "brief": "正在处理…"})
        return True

    def _completed(self, result):
        self._result_seen = True
        self._learn_route(result)
        if result.get("totp_uri"):
            if not (self._ipc_server is not None and self._ipc_server.has_client()):
                self.show_totp_popover(secret_text=result["totp_uri"], auto_paste=False)
        elif result.get("values"):
            clipboard = self.clips.clipboard if self.clips is not None else QtWidgets.QApplication.clipboard()
            clipboard.setText("\n".join(result["values"]))
        if self.window is not None:
            self.window.show_result(result)
        companion_active = self._ipc_server is not None and self._ipc_server.has_client() and self._companion_visible
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "operation_result", "result": result})
        if not companion_active and (self.window is None or not self.window.isVisible()):
            self.context.notify("快捷工作台", result["summary"], critical=bool(result["failures"]))

    def _failed(self, message):
        if not self._result_seen:
            if self.window is not None:
                self.window.set_status(f"未完成：{message}；原文件未修改。", brief="未完成")
            if self._ipc_server is not None and self._ipc_server.has_client():
                self._ipc_server.send({"type": "status", "message": f"未完成：{message}；原文件未修改。", "brief": "未完成"})

    def _finished(self):
        self.handle = None
        self._job_route = None
        if self.window is not None:
            self.window.set_busy(False)
        if self._ipc_server is not None and self._ipc_server.has_client():
            self._ipc_server.send({"type": "busy", "busy": False})

    def can_close(self):
        return True, ""

    def stop(self):
        if self._progress_connected:
            bg = getattr(self.context, "background_tasks", None)
            if bg is not None:
                try:
                    bg.changed.disconnect(self._schedule_progress_sync)
                except Exception:
                    pass
            self._progress_connected = False
        if self._progress_sync_timer is not None:
            self._progress_sync_timer.stop()
            self._progress_sync_timer.deleteLater()
            self._progress_sync_timer = None
        if self._ipc_server is not None:
            if self._ipc_server.has_client():
                if self._quit_companion_on_stop:
                    self._ipc_server.send({"type": "shutdown_all"})
                else:
                    self._ipc_server.send({"type": "host_closing"})
            self._ipc_server.flush_and_stop(180)
            self._ipc_server.deleteLater()
            self._ipc_server = None
        if self.hotkey_manager is not None:
            self.hotkey_manager.activated.disconnect(self.locate_ball)
            self.hotkey_manager.close()
            self.hotkey_manager.deleteLater()
            self.hotkey_manager = None
        for widget_attr in ("_qr_popover", "_qr_dialog"):
            widget = getattr(self, widget_attr, None)
            if widget is not None:
                widget.close()
                widget.deleteLater()
                setattr(self, widget_attr, None)
        if self._totp_popover is not None:
            self._totp_popover.close_and_clear()
            self._totp_popover.deleteLater()
            self._totp_popover = None
        if self._totp_dialog is not None:
            self._totp_dialog.clear_session()
            self._totp_dialog.close()
            self._totp_dialog.deleteLater()
            self._totp_dialog = None
        if self._otp_clipboard is not None:
            self._otp_clipboard.clear_owned()
            self._otp_clipboard.deleteLater()
            self._otp_clipboard = None
        if self._galaxy_overlay is not None:
            self._galaxy_overlay.hide()
            self._galaxy_overlay.deleteLater()
            self._galaxy_overlay = None
        if self.window is not None:
            self.window.hide()
            self.window.deleteLater()
            self.window = None
        if self.clips is not None:
            self.clips.stop()
            self.clips.deleteLater()
            self.clips = None
        return True
